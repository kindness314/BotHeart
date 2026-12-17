// Package executor executes strictly authorized local HTTP service requests
// without allowing arbitrary URLs, redirects, credential leaks, or unbounded memory.
package executor

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/base64"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/kindness314/BotHeart/node/internal/config"
	"github.com/kindness314/BotHeart/node/internal/protocol"
)

const MaxRequestBytes = 4 * 1024 * 1024
const MaxJSONResponseBytes = 1 * 1024 * 1024

var allowedReqHeaders = map[string]bool{
	"accept":       true,
	"content-type": true,
}

var allowedRespHeaders = map[string]bool{
	"content-type":  true,
	"cache-control": true,
	"etag":          true,
}

type HttpExecutor struct {
	cfg    *config.NodeConfig
	client *http.Client
	sem    chan struct{}
}

func New(cfg *config.NodeConfig) *HttpExecutor {
	tr := &http.Transport{
		// Explicitly disable environment HTTP_PROXY/HTTPS_PROXY so local service secrets never leak to proxies.
		Proxy: nil,
		TLSClientConfig: &tls.Config{
			MinVersion: tls.VersionTLS12,
		},
		MaxIdleConns:        16,
		IdleConnTimeout:     60 * time.Second,
		TLSHandshakeTimeout: 5 * time.Second,
	}
	return &HttpExecutor{
		cfg: cfg,
		client: &http.Client{
			Transport: tr,
			// Strictly forbid automatic 3xx redirects to prevent SSRF/credential leak.
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		sem: make(chan struct{}, cfg.MaxConcurrency),
	}
}

func (e *HttpExecutor) Execute(ctx context.Context, req protocol.HttpRequestMessage, hubMaxRespBytes int) (*protocol.HttpResponseMessage, *protocol.ErrorMessage) {
	select {
	case e.sem <- struct{}{}:
		defer func() { <-e.sem }()
	default:
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      "OVERLOADED",
			Message:   "node concurrency budget exceeded",
		}
	}

	if err := protocol.ValidateServicePath(req.Path); err != nil {
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      "INVALID_PATH",
			Message:   "request path rejected by protocol v1 rules",
		}
	}

	sid := strings.ToLower(strings.TrimSpace(req.Service))
	svc, ok := e.cfg.Services[sid]
	if !ok {
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      "FORBIDDEN_ROUTE",
			Message:   fmt.Sprintf("service %q not enabled locally", req.Service),
		}
	}

	var matched *config.RouteConfig
	for i := range svc.Routes {
		if req.RouteID != "" && svc.Routes[i].ID != req.RouteID {
			continue
		}
		if protocol.MatchRoute(svc.Routes[i].Path, svc.Routes[i].Method, req.Method, req.Path) {
			matched = &svc.Routes[i]
			break
		}
	}
	if matched == nil {
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      "FORBIDDEN_ROUTE",
			Message:   fmt.Sprintf("route %s %s rejected by local allowlist", req.Method, req.Path),
		}
	}

	var bodyBytes []byte
	if req.BodyB64 != "" {
		if len(req.BodyB64) > base64.StdEncoding.EncodedLen(MaxRequestBytes) {
			return nil, &protocol.ErrorMessage{
				V:         protocol.Version,
				Type:      "error",
				RequestID: req.RequestID,
				Code:      "REQUEST_TOO_LARGE",
				Message:   "request body exceeds 4 MiB limit",
			}
		}
		dec, err := base64.StdEncoding.DecodeString(req.BodyB64)
		if err != nil {
			return nil, &protocol.ErrorMessage{
				V:         protocol.Version,
				Type:      "error",
				RequestID: req.RequestID,
				Code:      "BAD_PROTOCOL",
				Message:   "invalid base64 request body",
			}
		}
		if len(dec) > MaxRequestBytes {
			return nil, &protocol.ErrorMessage{
				V:         protocol.Version,
				Type:      "error",
				RequestID: req.RequestID,
				Code:      "REQUEST_TOO_LARGE",
				Message:   "request body exceeds 4 MiB limit",
			}
		}
		bodyBytes = dec
	}

	timeoutMs := matched.TimeoutMs
	if req.TimeoutMs > 0 && req.TimeoutMs < timeoutMs {
		timeoutMs = req.TimeoutMs
	}
	if timeoutMs <= 0 {
		timeoutMs = 10000
	} else if timeoutMs > 30000 {
		timeoutMs = 30000
	}
	reqCtx, cancel := context.WithTimeout(ctx, time.Duration(timeoutMs)*time.Millisecond)
	defer cancel()

	targetURL := svc.Upstream + req.Path
	if len(req.Query) > 64 {
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      "BAD_PROTOCOL",
			Message:   "query parameter count exceeds limit (64)",
		}
	}
	if len(req.Query) > 0 {
		qv := url.Values{}
		for k, v := range req.Query {
			qv.Set(k, v)
		}
		encodedQuery := qv.Encode()
		if len(encodedQuery) > 4096 {
			return nil, &protocol.ErrorMessage{
				V:         protocol.Version,
				Type:      "error",
				RequestID: req.RequestID,
				Code:      "BAD_PROTOCOL",
				Message:   "encoded query string exceeds 4096 bytes",
			}
		}
		targetURL += "?" + encodedQuery
	}

	var reader io.Reader
	if len(bodyBytes) > 0 {
		reader = bytes.NewReader(bodyBytes)
	}
	httpReq, err := http.NewRequestWithContext(reqCtx, matched.Method, targetURL, reader)
	if err != nil {
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      "UPSTREAM_ERROR",
			Message:   "failed to construct local upstream request",
		}
	}
	for k, v := range req.Headers {
		lk := strings.ToLower(strings.TrimSpace(k))
		if allowedReqHeaders[lk] && !strings.ContainsAny(v, "\r\n") {
			httpReq.Header.Set(lk, v)
		}
	}
	if svc.HostHeader != "" {
		httpReq.Host = svc.HostHeader
	}
	if strings.EqualFold(svc.Auth.Type, "bearer") {
		sec := strings.TrimSpace(os.Getenv(svc.Auth.SecretEnv))
		if svc.Auth.SecretEnv == "" || sec == "" || strings.ContainsAny(sec, "\r\n") {
			return nil, &protocol.ErrorMessage{
				V:         protocol.Version,
				Type:      "error",
				RequestID: req.RequestID,
				Code:      "UPSTREAM_ERROR",
				Message:   "upstream bearer secret missing or invalid",
			}
		}
		httpReq.Header.Set("Authorization", "Bearer "+sec)
	}

	resp, err := e.client.Do(httpReq)
	if err != nil {
		code := "UPSTREAM_ERROR"
		if reqCtx.Err() == context.DeadlineExceeded {
			code = "UPSTREAM_TIMEOUT"
		}
		if matched.Semantics == "non_idempotent" {
			code = "OUTCOME_UNKNOWN"
		}
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      code,
			Message:   "local upstream request failed",
		}
	}
	defer resp.Body.Close()

	limit := int64(matched.MaxResponseBytes)
	if hubMaxRespBytes > 0 && int64(hubMaxRespBytes) < limit {
		limit = int64(hubMaxRespBytes)
	}
	ctype := strings.ToLower(strings.TrimSpace(strings.Split(resp.Header.Get("Content-Type"), ";")[0]))
	if (ctype == "application/json" || strings.HasSuffix(ctype, "+json")) && limit > MaxJSONResponseBytes {
		limit = MaxJSONResponseBytes
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		code := "UPSTREAM_ERROR"
		if matched.Semantics == "non_idempotent" {
			code = "OUTCOME_UNKNOWN"
		}
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      code,
			Message:   "failed reading upstream response",
		}
	}
	if int64(len(data)) > limit {
		return nil, &protocol.ErrorMessage{
			V:         protocol.Version,
			Type:      "error",
			RequestID: req.RequestID,
			Code:      "RESPONSE_TOO_LARGE",
			Message:   fmt.Sprintf("upstream response exceeded %d bytes", limit),
		}
	}

	outHeaders := make(map[string]string)
	for k, vals := range resp.Header {
		lk := strings.ToLower(k)
		if allowedRespHeaders[lk] && len(vals) > 0 {
			outHeaders[lk] = vals[0]
		}
	}

	return &protocol.HttpResponseMessage{
		V:         protocol.Version,
		Type:      "http_response",
		RequestID: req.RequestID,
		Status:    resp.StatusCode,
		Headers:   outHeaders,
		BodyB64:   base64.StdEncoding.EncodeToString(data),
		Truncated: false,
	}, nil
}

// ProbeServices runs fast local health probes reported in application heartbeats.
func (e *HttpExecutor) ProbeServices(ctx context.Context) map[string]string {
	statuses := make(map[string]string, len(e.cfg.Services))
	var mu sync.Mutex
	var wg sync.WaitGroup
	for sid, svc := range e.cfg.Services {
		wg.Add(1)
		go func(id string, sc config.ServiceConfig) {
			defer wg.Done()
			setStatus := func(st string) {
				mu.Lock()
				statuses[id] = st
				mu.Unlock()
			}
			hp := sc.HealthPath
			if hp == "" && len(sc.Routes) > 0 && sc.Routes[0].Method == "GET" && !strings.Contains(sc.Routes[0].Path, "*") {
				hp = sc.Routes[0].Path
			}
			if hp == "" {
				setStatus("unknown")
				return
			}
			pCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
			defer cancel()
			req, err := http.NewRequestWithContext(pCtx, http.MethodGet, sc.Upstream+hp, nil)
			if err != nil {
				setStatus("unavailable")
				return
			}
			if sc.HostHeader != "" {
				req.Host = sc.HostHeader
			}
			if strings.EqualFold(sc.Auth.Type, "bearer") {
				sec := strings.TrimSpace(os.Getenv(sc.Auth.SecretEnv))
				if sc.Auth.SecretEnv == "" || sec == "" || strings.ContainsAny(sec, "\r\n") {
					setStatus("unavailable")
					return
				}
				req.Header.Set("Authorization", "Bearer "+sec)
			}
			resp, err := e.client.Do(req)
			if err != nil {
				setStatus("unavailable")
				return
			}
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
			_ = resp.Body.Close()
			if resp.StatusCode >= 200 && resp.StatusCode < 500 {
				setStatus("healthy")
			} else {
				setStatus("unavailable")
			}
		}(sid, svc)
	}
	wg.Wait()
	return statuses
}
