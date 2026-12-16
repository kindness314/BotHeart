// Package tunnel maintains the Reverse WS connection to BotHeart Hub with
// Starting -> Connecting -> Ready -> Draining -> Stopped lifecycle,
// exponential backoff + jitter, request cancellation, and serialized writes.
package tunnel

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"log"
	"math/rand"
	"net/http"
	"os"
	"sync"
	"time"

	"github.com/gorilla/websocket"
	"github.com/kindness314/BotHeart/node/internal/config"
	"github.com/kindness314/BotHeart/node/internal/executor"
	"github.com/kindness314/BotHeart/node/internal/protocol"
)

const AgentVersion = "1.0.0"

type Client struct {
	cfg        *config.NodeConfig
	exec       *executor.HttpExecutor
	instanceID string
	startedAt  time.Time
}

func New(cfg *config.NodeConfig, exec *executor.HttpExecutor) *Client {
	return &Client{
		cfg:        cfg,
		exec:       exec,
		instanceID: fmt.Sprintf("%s-%d", cfg.NodeID, time.Now().UnixNano()%1_000_000),
		startedAt:  time.Now(),
	}
}

func (c *Client) buildDialer() (*websocket.Dialer, error) {
	tlsCfg := &tls.Config{
		MinVersion: tls.VersionTLS12,
	}
	if c.cfg.TLSCaFile != "" {
		pemBytes, err := os.ReadFile(c.cfg.TLSCaFile)
		if err != nil {
			return nil, fmt.Errorf("read tls_ca_file: %w", err)
		}
		pool, err := x509.SystemCertPool()
		if err != nil || pool == nil {
			pool = x509.NewCertPool()
		}
		if !pool.AppendCertsFromPEM(pemBytes) {
			return nil, fmt.Errorf("failed to parse PEM certs from %s", c.cfg.TLSCaFile)
		}
		tlsCfg.RootCAs = pool
	}
	dialer := &websocket.Dialer{
		HandshakeTimeout: 12 * time.Second,
		TLSClientConfig:  tlsCfg,
	}
	return dialer, nil
}

// Run blocks until ctx is cancelled, maintaining a resilient Reverse WS session.
func (c *Client) Run(ctx context.Context) error {
	dialer, err := c.buildDialer()
	if err != nil {
		return err
	}
	rng := rand.New(rand.NewSource(time.Now().UnixNano()))
	backoff := time.Second
	for {
		if ctx.Err() != nil {
			log.Printf("[node:%s] state=Stopped", c.cfg.NodeID)
			return nil
		}
		log.Printf("[node:%s] state=Connecting target=%s", c.cfg.NodeID, c.cfg.HubWSURL)
		sessStart := time.Now()
		err := c.runOnce(ctx, dialer)
		if ctx.Err() != nil {
			log.Printf("[node:%s] state=Stopped", c.cfg.NodeID)
			return nil
		}
		if err != nil {
			log.Printf("[node:%s] session ended: %v", c.cfg.NodeID, err)
		}
		if time.Since(sessStart) >= 30*time.Second {
			backoff = time.Second
		}
		jitter := time.Duration(rng.Int63n(int64(backoff/2 + 1)))
		wait := backoff + jitter
		if backoff < 30*time.Second {
			backoff *= 2
			if backoff > 30*time.Second {
				backoff = 30 * time.Second
			}
		}
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(wait):
		}
	}
}

func (c *Client) runOnce(ctx context.Context, dialer *websocket.Dialer) error {
	tok, err := c.cfg.ResolveNodeToken()
	if err != nil {
		return err
	}
	hdr := http.Header{}
	hdr.Set("Authorization", "Bearer "+tok)

	conn, resp, err := dialer.DialContext(ctx, c.cfg.HubWSURL, hdr)
	if resp != nil && resp.Body != nil {
		resp.Body.Close()
	}
	if err != nil {
		return fmt.Errorf("dial hub: %w", err)
	}
	defer conn.Close()
	conn.SetReadLimit(int64(executor.MaxRequestBytes)*2 + 65536)

	var writeMu sync.Mutex
	sendJSON := func(v any) error {
		raw, err := json.Marshal(v)
		if err != nil {
			return err
		}
		writeMu.Lock()
		defer writeMu.Unlock()
		_ = conn.SetWriteDeadline(time.Now().Add(10 * time.Second))
		return conn.WriteMessage(websocket.TextMessage, raw)
	}
	sendPing := func() error {
		writeMu.Lock()
		defer writeMu.Unlock()
		_ = conn.SetWriteDeadline(time.Now().Add(10 * time.Second))
		return conn.WriteMessage(websocket.PingMessage, nil)
	}

	sessCtx, sessCancel := context.WithCancel(ctx)
	var wg sync.WaitGroup
	defer func() {
		sessCancel()
		done := make(chan struct{})
		go func() {
			wg.Wait()
			close(done)
		}()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
		}
	}()

	// Wake blocked ReadMessage on either session failure (e.g. heartbeat write error) or parent ctx cancel (R6-04)
	wg.Add(1)
	go func() {
		defer wg.Done()
		<-sessCtx.Done()
		if ctx.Err() != nil {
			log.Printf("[node:%s] state=Draining", c.cfg.NodeID)
			_ = conn.SetReadDeadline(time.Now().Add(200 * time.Millisecond))
		} else {
			_ = conn.Close()
		}
	}()

	// 1. Handshake: hello -> welcome
	hello := protocol.HelloMessage{
		V:            protocol.Version,
		Type:         "hello",
		NodeID:       c.cfg.NodeID,
		InstanceID:   c.instanceID,
		AgentVersion: AgentVersion,
		Services:     c.cfg.DescribeServices(),
	}
	if err := sendJSON(hello); err != nil {
		return fmt.Errorf("send hello: %w", err)
	}

	_ = conn.SetReadDeadline(time.Now().Add(15 * time.Second))
	_, rawWelcome, err := conn.ReadMessage()
	if err != nil {
		return fmt.Errorf("read welcome: %w", err)
	}
	if sessCtx.Err() != nil {
		return nil
	}
	_ = conn.SetReadDeadline(time.Time{})

	var welcome protocol.WelcomeMessage
	if err := json.Unmarshal(rawWelcome, &welcome); err != nil || welcome.Type != "welcome" {
		return fmt.Errorf("unexpected handshake reply")
	}
	log.Printf("[node:%s] state=Ready session=%s generation=%d", c.cfg.NodeID, welcome.SessionID, welcome.Generation)

	hbInterval := time.Duration(welcome.Limits.HeartbeatIntervalMs) * time.Millisecond
	if hbInterval < 5*time.Second || hbInterval > 60*time.Second {
		hbInterval = 20 * time.Second
	}
	readTimeout := hbInterval * 3
	if readTimeout < 30*time.Second {
		readTimeout = 30 * time.Second
	}
	if sessCtx.Err() != nil {
		return nil
	}
	_ = conn.SetReadDeadline(time.Now().Add(readTimeout))
	conn.SetPongHandler(func(string) error {
		if sessCtx.Err() == nil {
			_ = conn.SetReadDeadline(time.Now().Add(readTimeout))
		}
		return nil
	})
	maxWorkers := c.cfg.MaxConcurrency
	if welcome.Limits.MaxConcurrency > 0 && welcome.Limits.MaxConcurrency < maxWorkers {
		maxWorkers = welcome.Limits.MaxConcurrency
	}
	if maxWorkers <= 0 {
		maxWorkers = protocol.DefaultConcur
	}
	workerSem := make(chan struct{}, maxWorkers)

	type inflightEntry struct {
		cancel context.CancelFunc
	}
	var inflightMu sync.Mutex
	inflight := make(map[string]*inflightEntry)

	// Application heartbeat + WS Ping loop
	wg.Add(1)
	go func() {
		defer wg.Done()
		ticker := time.NewTicker(hbInterval)
		defer ticker.Stop()
		for {
			select {
			case <-sessCtx.Done():
				return
			case <-ticker.C:
				if err := sendPing(); err != nil {
					sessCancel()
					return
				}
				hb := protocol.HeartbeatMessage{
					V:               protocol.Version,
					Type:            "heartbeat",
					SessionID:       welcome.SessionID,
					UptimeS:         int64(time.Since(c.startedAt).Seconds()),
					ServiceStatuses: c.exec.ProbeServices(sessCtx),
				}
				if err := sendJSON(hb); err != nil {
					sessCancel()
					return
				}
			}
		}
	}()

	for {
		if sessCtx.Err() != nil {
			break
		}
		_, msgBytes, err := conn.ReadMessage()
		if err != nil {
			sessCancel()
			break
		}
		if sessCtx.Err() == nil {
			_ = conn.SetReadDeadline(time.Now().Add(readTimeout))
		}
		var env protocol.Envelope
		if err := json.Unmarshal(msgBytes, &env); err != nil || env.V != protocol.Version {
			continue
		}
		switch env.Type {
		case "cancel":
			inflightMu.Lock()
			if entry, ok := inflight[env.RequestID]; ok {
				entry.cancel()
			}
			inflightMu.Unlock()
		case "http_request":
			var req protocol.HttpRequestMessage
			if err := json.Unmarshal(msgBytes, &req); err != nil || req.RequestID == "" {
				continue
			}
			select {
			case workerSem <- struct{}{}:
			default:
				if err := sendJSON(&protocol.ErrorMessage{
					V:         protocol.Version,
					Type:      "error",
					RequestID: req.RequestID,
					Code:      "OVERLOADED",
					Message:   "node worker pool saturated",
				}); err != nil {
					sessCancel()
					return err
				}
				continue
			}
			reqCtx, reqCancel := context.WithCancel(sessCtx)
			entry := &inflightEntry{cancel: reqCancel}
			inflightMu.Lock()
			if prev, exists := inflight[req.RequestID]; exists {
				prev.cancel()
			}
			inflight[req.RequestID] = entry
			inflightMu.Unlock()

			wg.Add(1)
			go func(r protocol.HttpRequestMessage, ent *inflightEntry, maxRespBytes int) {
				defer wg.Done()
				defer func() { <-workerSem }()
				defer func() {
					ent.cancel()
					inflightMu.Lock()
					if inflight[r.RequestID] == ent {
						delete(inflight, r.RequestID)
					}
					inflightMu.Unlock()
				}()
				respMsg, errMsg := c.exec.Execute(reqCtx, r, maxRespBytes)
				if errMsg != nil {
					if err := sendJSON(errMsg); err != nil {
						sessCancel()
					}
				} else if respMsg != nil {
					if err := sendJSON(respMsg); err != nil {
						sessCancel()
					}
				}
			}(req, entry, welcome.Limits.MaxResponseBytes)
		}
	}

	return nil
}
