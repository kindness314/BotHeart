// Package executor executes strictly authorized local HTTP service requests
// without allowing arbitrary URLs, redirects, credential leaks, or unbounded memory.
package executor

import (
	"bytes"
	"context"
	"encoding/base64"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"github.com/kindness314/BotHeart/node/internal/config"
	"github.com/kindness314/BotHeart/node/internal/protocol"
)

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
	return &HttpExecutor{
		cfg: cfg,
		client: &http.Client{
			// Strictly forbid automatic 3xx redirects to prevent SSRF/credential leak.
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		sem: make(chan struct{}, cfg.MaxConcurrency),
	}
}

func (e *HttpExecutor) Execute(ctx context.Context, req protocol.HttpRequestMessage) (*protocol.HttpResponseMessage, *protocol.ErrorMessage) {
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

	svc, ok := e.cfg.Services[req.Service]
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
		bodyBytes = dec
	}

	timeoutMs := matched.TimeoutMs
	if req.TimeoutMs > 0 && req.TimeoutMs < timeoutMs {
		timeoutMs = req.TimeoutMs
	}
	if timeoutMs <= 0 || timeoutMs > 30000 {
		timeoutMs = 10000
	}
	reqCtx, cancel := context.WithTimeout(ctx, time.Duration(timeoutMs)*time.Millisecond)
	defer cancel()

	targetURL := svc.Upstream + req.Path
	if len(req.Query) > 0 {
		qv := url.Values{}
		for k, v := range req.Query {
			qv.Set(k, v)
		}
		targetURL += "?" + qv.Encode()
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
		if allowedReqHeaders[lk] {
			httpReq.Header.Set(k, v)
		}
	}
	if svc.HostHeader != "" {
		httpReq.Host = svc.HostHeader
	}
	if strings.EqualFold(svc.Auth.Type, "bearer") && svc.Auth.SecretEnv != "" {
		if sec := strings.TrimSpace(os.Getenv(svc.Auth.SecretEnv)); sec != "" {
			httpReq.Header.Set("Authorization", "Bearer "+sec)
		}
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
			Message:   err.Error(),
		}
	}
	defer resp.Body.Close()

	limit := int64(matched.MaxResponseBytes)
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
	for sid, svc := range e.cfg.Services {
		hp := svc.HealthPath
		if hp == "" && len(svc.Routes) > 0 && svc.Routes[0].Method == "GET" {
			hp = svc.Routes[0].Path
		}
		if hp == "" {
			statuses[sid] = "unknown"
			continue
		}
		pCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
		req, err := http.NewRequestWithContext(pCtx, http.MethodGet, svc.Upstream+hp, nil)
		if err != nil {
			cancel()
			statuses[sid] = "unavailable"
			continue
		}
		if svc.HostHeader != "" {
			req.Host = svc.HostHeader
		}
		if strings.EqualFold(svc.Auth.Type, "bearer") && svc.Auth.SecretEnv != "" {
			if sec := strings.TrimSpace(os.Getenv(svc.Auth.SecretEnv)); sec != "" {
				req.Header.Set("Authorization", "Bearer "+sec)
			}
		}
		resp, err := e.client.Do(req)
		cancel()
		if err != nil {
			statuses[sid] = "unavailable"
			continue
		}
		resp.Body.Close()
		if resp.StatusCode >= 200 && resp.StatusCode < 500 {
			statuses[sid] = "healthy"
		} else {
			statuses[sid] = "unavailable"
		}
	}
	return statuses
}
