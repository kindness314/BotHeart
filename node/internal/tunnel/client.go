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
	dialer := &websocket.Dialer{
		HandshakeTimeout: 12 * time.Second,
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
		dialer.TLSClientConfig = &tls.Config{
			MinVersion: tls.VersionTLS12,
			RootCAs:    pool,
		}
	}
	return dialer, nil
}

// Run blocks until ctx is cancelled, maintaining a resilient Reverse WS session.
func (c *Client) Run(ctx context.Context) error {
	dialer, err := c.buildDialer()
	if err != nil {
		return err
	}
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
		jitter := time.Duration(rand.Int63n(int64(backoff/2 + 1)))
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
	conn.SetReadLimit(int64(protocol.MaxResponseBytes) * 2)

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

	sessCtx, sessCancel := context.WithCancel(ctx)
	defer sessCancel()

	var inflightMu sync.Mutex
	inflight := make(map[string]context.CancelFunc)
	var wg sync.WaitGroup

	// Application heartbeat loop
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

	// Wake blocked ReadMessage on either session failure (e.g. heartbeat write error) or parent ctx cancel (R6-04)
	go func() {
		<-sessCtx.Done()
		if ctx.Err() != nil {
			log.Printf("[node:%s] state=Draining", c.cfg.NodeID)
			_ = conn.SetReadDeadline(time.Now().Add(200 * time.Millisecond))
		} else {
			_ = conn.Close()
		}
	}()

	for {
		_, msgBytes, err := conn.ReadMessage()
		if err != nil {
			sessCancel()
			break
		}
		var env protocol.Envelope
		if err := json.Unmarshal(msgBytes, &env); err != nil || env.V != protocol.Version {
			continue
		}
		switch env.Type {
		case "cancel":
			inflightMu.Lock()
			if cancelFn, ok := inflight[env.RequestID]; ok {
				cancelFn()
			}
			inflightMu.Unlock()
		case "http_request":
			var req protocol.HttpRequestMessage
			if err := json.Unmarshal(msgBytes, &req); err != nil {
				continue
			}
			reqCtx, reqCancel := context.WithCancel(sessCtx)
			inflightMu.Lock()
			inflight[req.RequestID] = reqCancel
			inflightMu.Unlock()

			wg.Add(1)
			go func(r protocol.HttpRequestMessage) {
				defer wg.Done()
				defer func() {
					reqCancel()
					inflightMu.Lock()
					delete(inflight, r.RequestID)
					inflightMu.Unlock()
				}()
				respMsg, errMsg := c.exec.Execute(reqCtx, r)
				if errMsg != nil {
					_ = sendJSON(errMsg)
				} else if respMsg != nil {
					_ = sendJSON(respMsg)
				}
			}(req)
		}
	}

	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
	}
	return nil
}
