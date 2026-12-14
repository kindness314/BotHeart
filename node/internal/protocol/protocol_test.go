package protocol

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

type goldenFixture struct {
	PathValidation struct {
		Valid   []string `json:"valid"`
		Invalid []string `json:"invalid"`
	} `json:"path_validation"`
	RouteMatching []struct {
		Pattern string `json:"pattern"`
		Method  string `json:"method"`
		Cases   []struct {
			Method string `json:"method"`
			Path   string `json:"path"`
			Match  bool   `json:"match"`
		} `json:"cases"`
	} `json:"route_matching"`
}

func TestProtocolGoldenFixtures(t *testing.T) {
	fixturePath := filepath.Join("..", "..", "..", "protocol", "v1", "fixtures", "valid_and_invalid.json")
	raw, err := os.ReadFile(fixturePath)
	if err != nil {
		t.Fatalf("read shared golden fixtures: %v", err)
	}
	var fx goldenFixture
	if err := json.Unmarshal(raw, &fx); err != nil {
		t.Fatalf("parse golden fixtures: %v", err)
	}
	for _, p := range fx.PathValidation.Valid {
		if err := ValidateServicePath(p); err != nil {
			t.Errorf("expected valid path %q, got error %v", p, err)
		}
	}
	for _, p := range fx.PathValidation.Invalid {
		if err := ValidateServicePath(p); err == nil {
			t.Errorf("expected invalid path %q to be rejected", p)
		}
	}
	for _, rm := range fx.RouteMatching {
		for _, tc := range rm.Cases {
			got := MatchRoute(rm.Pattern, rm.Method, tc.Method, tc.Path)
			if got != tc.Match {
				t.Errorf("MatchRoute(%q,%q,%q,%q) = %v, want %v", rm.Pattern, rm.Method, tc.Method, tc.Path, got, tc.Match)
			}
		}
	}
}
