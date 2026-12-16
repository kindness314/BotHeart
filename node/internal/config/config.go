// Package config loads and validates local node.json configuration.
// Secrets are referenced via environment variables (never hardcoded in config).
package config

import (
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"regexp"
	"strings"

	"github.com/kindness314/BotHeart/node/internal/protocol"
)

var hostHeaderRe = regexp.MustCompile(`^[A-Za-z0-9._-]+(?::[0-9]{1,5})?$`)

type AuthConfig struct {
	Type      string `json:"type"`       // "bearer" | "none"
	SecretEnv string `json:"secret_env"` // env var holding local upstream secret
}

type RouteConfig struct {
	ID               string `json:"id"`
	Method           string `json:"method"`
	Path             string `json:"path"`
	Semantics        string `json:"semantics"` // "read_only" | "idempotent" | "non_idempotent"
	TimeoutMs        int    `json:"timeout_ms"`
	MaxResponseBytes int    `json:"max_response_bytes"`
}

type ServiceConfig struct {
	Type        string        `json:"type"` // "http_service"
	Upstream    string        `json:"upstream"`
	HostHeader  string        `json:"host_header,omitempty"`
	HealthPath  string        `json:"health_path,omitempty"`
	Auth        AuthConfig    `json:"auth"`
	Routes      []RouteConfig `json:"routes"`
}

type NodeConfig struct {
	HubWSURL       string                   `json:"hub_ws_url"`
	NodeID         string                   `json:"node_id"`
	TokenEnv       string                   `json:"token_env"`
	TLSCaFile      string                   `json:"tls_ca_file,omitempty"`
	MaxConcurrency int                      `json:"max_concurrency,omitempty"`
	Services       map[string]ServiceConfig `json:"services"`
}

func Load(path string) (*NodeConfig, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read config %s: %w", path, err)
	}
	var cfg NodeConfig
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return nil, fmt.Errorf("parse config JSON: %w", err)
	}
	if err := cfg.Validate(); err != nil {
		return nil, err
	}
	return &cfg, nil
}

func (c *NodeConfig) Validate() error {
	c.NodeID = strings.ToLower(strings.TrimSpace(c.NodeID))
	if c.NodeID == "" {
		return fmt.Errorf("node_id is required")
	}
	c.HubWSURL = strings.TrimSpace(c.HubWSURL)
	u, err := url.Parse(c.HubWSURL)
	if err != nil || u.Host == "" {
		return fmt.Errorf("invalid hub_ws_url: %q", c.HubWSURL)
	}
	if u.Scheme != "wss" {
		host := strings.ToLower(u.Hostname())
		if !(u.Scheme == "ws" && (host == "127.0.0.1" || host == "localhost")) {
			return fmt.Errorf("hub_ws_url must use wss:// (ws:// allowed only for loopback)")
		}
	}
	if strings.TrimSpace(c.TokenEnv) == "" {
		return fmt.Errorf("token_env is required (node token must come from env var)")
	}
	if c.MaxConcurrency <= 0 || c.MaxConcurrency > 32 {
		c.MaxConcurrency = protocol.DefaultConcur
	}
	normalizedServices := make(map[string]ServiceConfig, len(c.Services))
	for rawSid, svc := range c.Services {
		sid := strings.ToLower(strings.TrimSpace(rawSid))
		if sid == "" {
			return fmt.Errorf("empty service id")
		}
		if _, dup := normalizedServices[sid]; dup {
			return fmt.Errorf("duplicate normalized service id %q", sid)
		}
		if svc.Type == "" {
			svc.Type = "http_service"
		}
		if svc.Type != "http_service" {
			return fmt.Errorf("service %q: unsupported type %q (Phase 3B/3C supports http_service)", sid, svc.Type)
		}
		up, err := url.Parse(strings.TrimSpace(svc.Upstream))
		if err != nil || (up.Scheme != "http" && up.Scheme != "https") || up.Host == "" || up.User != nil || up.RawQuery != "" || up.Fragment != "" {
			return fmt.Errorf("service %q: invalid upstream %q", sid, svc.Upstream)
		}
		svc.Upstream = strings.TrimRight(strings.TrimSpace(svc.Upstream), "/")
		svc.HostHeader = strings.TrimSpace(svc.HostHeader)
		if svc.HostHeader != "" && !hostHeaderRe.MatchString(svc.HostHeader) {
			return fmt.Errorf("service %q: invalid host_header %q", sid, svc.HostHeader)
		}
		svc.HealthPath = strings.TrimSpace(svc.HealthPath)
		if svc.HealthPath != "" {
			if err := protocol.ValidateServicePath(svc.HealthPath); err != nil {
				return fmt.Errorf("service %q: invalid health_path %q: %w", sid, svc.HealthPath, err)
			}
		}
		authType := strings.ToLower(strings.TrimSpace(svc.Auth.Type))
		if authType != "" && authType != "none" && authType != "bearer" {
			return fmt.Errorf("service %q: unsupported auth.type %q", sid, svc.Auth.Type)
		}
		if authType == "bearer" && strings.TrimSpace(svc.Auth.SecretEnv) == "" {
			return fmt.Errorf("service %q: auth.secret_env is required when auth.type=bearer", sid)
		}
		svc.Auth.Type = authType
		for i := range svc.Routes {
			r := &svc.Routes[i]
			r.ID = strings.TrimSpace(r.ID)
			if r.ID == "" {
				return fmt.Errorf("service %q route[%d]: id is required", sid, i)
			}
			r.Method = strings.ToUpper(strings.TrimSpace(r.Method))
			switch r.Method {
			case "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD":
			default:
				return fmt.Errorf("service %q route %q: invalid method %q", sid, r.ID, r.Method)
			}
			r.Path = strings.TrimSpace(r.Path)
			if r.Path == "" {
				return fmt.Errorf("service %q route %q: invalid path %q", sid, r.ID, r.Path)
			}
			checkPath := r.Path
			if strings.HasSuffix(checkPath, "/*") {
				checkPath = strings.TrimSuffix(checkPath, "/*")
				if checkPath == "" {
					checkPath = "/"
				}
			}
			if strings.Contains(checkPath, "*") {
				return fmt.Errorf("service %q route %q: wildcard only allowed as trailing /* in %q", sid, r.ID, r.Path)
			}
			if err := protocol.ValidateServicePath(checkPath); err != nil {
				return fmt.Errorf("service %q route %q: invalid path %q: %w", sid, r.ID, r.Path, err)
			}
			if r.Semantics == "" {
				if r.Method == "GET" || r.Method == "HEAD" {
					r.Semantics = "read_only"
				} else {
					r.Semantics = "non_idempotent"
				}
			}
			if r.Semantics != "read_only" && r.Semantics != "idempotent" && r.Semantics != "non_idempotent" {
				return fmt.Errorf("service %q route %q: invalid semantics %q", sid, r.ID, r.Semantics)
			}
			if r.TimeoutMs <= 0 {
				r.TimeoutMs = 5000
			} else if r.TimeoutMs > 30000 {
				r.TimeoutMs = 30000
			}
			if r.MaxResponseBytes <= 0 || r.MaxResponseBytes > protocol.MaxResponseBytes {
				r.MaxResponseBytes = protocol.MaxResponseBytes
			}
		}
		normalizedServices[sid] = svc
	}
	c.Services = normalizedServices
	return nil
}

func (c *NodeConfig) ResolveNodeToken() (string, error) {
	tok := strings.TrimSpace(os.Getenv(c.TokenEnv))
	if tok == "" {
		return "", fmt.Errorf("environment variable %s is empty", c.TokenEnv)
	}
	if strings.ContainsAny(tok, "\r\n") {
		return "", fmt.Errorf("environment variable %s contains invalid control characters", c.TokenEnv)
	}
	return tok, nil
}

func (c *NodeConfig) DescribeServices() []protocol.ServiceDescriptor {
	out := make([]protocol.ServiceDescriptor, 0, len(c.Services))
	for sid, svc := range c.Services {
		routes := make([]protocol.RouteDescriptor, 0, len(svc.Routes))
		for _, r := range svc.Routes {
			routes = append(routes, protocol.RouteDescriptor{
				ID:        r.ID,
				Method:    r.Method,
				Path:      r.Path,
				Semantics: r.Semantics,
			})
		}
		out = append(out, protocol.ServiceDescriptor{
			ID:     sid,
			Type:   svc.Type,
			Routes: routes,
		})
	}
	return out
}
