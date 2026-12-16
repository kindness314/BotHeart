// Package protocol implements BotHeart Node Protocol v1 wire types and strict
// path/route validation shared identically with the Python Hub.
package protocol

import (
	"errors"
	"regexp"
	"strings"
)

const (
	Version          = 1
	MaxPathLen       = 1024
	MaxControlBytes  = 64 * 1024
	MaxResponseBytes = 8 * 1024 * 1024
	DefaultConcur    = 8
)

var (
	ambiguousEncodedRe = regexp.MustCompile(`(?i)%(?:2e|2f|5c|00|25)`)
	ErrInvalidPath     = errors.New("INVALID_PATH")
)

type RouteDescriptor struct {
	ID        string `json:"id"`
	Method    string `json:"method"`
	Path      string `json:"path"`
	Semantics string `json:"semantics"`
}

type ServiceDescriptor struct {
	ID     string            `json:"id"`
	Type   string            `json:"type"`
	Routes []RouteDescriptor `json:"routes"`
}

type HelloMessage struct {
	V            int                 `json:"v"`
	Type         string              `json:"type"`
	NodeID       string              `json:"node_id"`
	InstanceID   string              `json:"instance_id"`
	AgentVersion string              `json:"agent_version"`
	Services     []ServiceDescriptor `json:"services"`
}

type WelcomeLimits struct {
	MaxConcurrency      int `json:"max_concurrency"`
	MaxControlBytes     int `json:"max_control_bytes"`
	MaxResponseBytes    int `json:"max_response_bytes"`
	HeartbeatIntervalMs int `json:"heartbeat_interval_ms"`
}

type WelcomeMessage struct {
	V          int           `json:"v"`
	Type       string        `json:"type"`
	SessionID  string        `json:"session_id"`
	Generation int           `json:"generation"`
	Limits     WelcomeLimits `json:"limits"`
}

type HeartbeatMessage struct {
	V               int               `json:"v"`
	Type            string            `json:"type"`
	SessionID       string            `json:"session_id"`
	UptimeS         int64             `json:"uptime_s"`
	ServiceStatuses map[string]string `json:"service_statuses"`
}

type HttpRequestMessage struct {
	V         int               `json:"v"`
	Type      string            `json:"type"`
	RequestID string            `json:"request_id"`
	Service   string            `json:"service"`
	RouteID   string            `json:"route_id"`
	Method    string            `json:"method"`
	Path      string            `json:"path"`
	Query     map[string]string `json:"query"`
	Headers   map[string]string `json:"headers"`
	BodyB64   string            `json:"body_b64"`
	TimeoutMs int               `json:"timeout_ms"`
}

type HttpResponseMessage struct {
	V         int               `json:"v"`
	Type      string            `json:"type"`
	RequestID string            `json:"request_id"`
	Status    int               `json:"status"`
	Headers   map[string]string `json:"headers"`
	BodyB64   string            `json:"body_b64"`
	Truncated bool              `json:"truncated"`
}

type ErrorMessage struct {
	V         int    `json:"v"`
	Type      string `json:"type"`
	RequestID string `json:"request_id,omitempty"`
	Code      string `json:"code"`
	Message   string `json:"message"`
}

type Envelope struct {
	V         int    `json:"v"`
	Type      string `json:"type"`
	RequestID string `json:"request_id,omitempty"`
}

// ValidateServicePath enforces the exact protocol/v1 path normalization rules
// matching Python botheart.core.nodes.validate_service_path.
func ValidateServicePath(p string) error {
	if p == "" || len(p) > MaxPathLen {
		return ErrInvalidPath
	}
	if !strings.HasPrefix(p, "/") {
		return ErrInvalidPath
	}
	if strings.Contains(p, "://") ||
		strings.Contains(p, "\\") ||
		strings.Contains(p, ";") ||
		strings.Contains(p, "?") ||
		strings.Contains(p, "#") ||
		strings.Contains(p, "//") {
		return ErrInvalidPath
	}
	for i := 0; i < len(p); i++ {
		if p[i] <= 0x20 || p[i] >= 0x7f {
			return ErrInvalidPath
		}
	}
	if ambiguousEncodedRe.MatchString(p) {
		return ErrInvalidPath
	}
	parts := strings.Split(p[1:], "/")
	for _, seg := range parts {
		if seg == "." || seg == ".." {
			return ErrInvalidPath
		}
	}
	return nil
}

// MatchRoute matches exact paths or segment-bounded "/*" prefixes (never raw prefix startswith).
func MatchRoute(pattern, routeMethod, method, p string) bool {
	if strings.ToUpper(strings.TrimSpace(routeMethod)) != strings.ToUpper(strings.TrimSpace(method)) {
		return false
	}
	if err := ValidateServicePath(p); err != nil {
		return false
	}
	pat := strings.TrimSpace(pattern)
	if !strings.HasPrefix(pat, "/") {
		return false
	}
	if strings.HasSuffix(pat, "/*") {
		prefix := pat[:len(pat)-2]
		if prefix == "" {
			return p != "/"
		}
		return strings.HasPrefix(p, prefix+"/") && len(p) > len(prefix)+1
	}
	return p == pat
}
