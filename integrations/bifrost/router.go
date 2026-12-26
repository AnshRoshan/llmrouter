// Package main builds an optional Bifrost Go plugin. The HTTP client is kept
// independent of Bifrost's schema types so the decision contract can be tested
// without starting the gateway.
package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"sort"
	"strings"
	"time"
)

const (
	defaultAlias = "llmrouter-auto"
	maxRequest   = 1 << 20
	maxResponse  = 1 << 20
)

type deployment struct {
	BackendID string `json:"backend_id"`
	ModelID   string `json:"model_id"`
	Provider  string `json:"provider"`
	Model     string `json:"model"`
}
type settings struct {
	Endpoint     string `json:"endpoint"`
	TokenEnv     string `json:"token_env"`
	VirtualModel string `json:"virtual_model"`
	TimeoutMS    int    `json:"timeout_ms"`
	// Unsafe to enable on a multi-tenant gateway. It admits only requests
	// that present no credential or unresolved identity/grant.
	AllowUnscoped bool         `json:"allow_unscoped"`
	Deployments   []deployment `json:"deployments"`
}

type pair struct{ Backend, Model string }
type target struct{ Provider, Model string }

type selector struct {
	cfg    settings
	token  string
	client *http.Client
}

func cleanID(s string) bool {
	return s != "" && len(s) <= 256 && !strings.ContainsAny(s, "\r\n\t ") && strings.IndexByte(s, 0) < 0
}

func newSelector(cfg settings) (*selector, error) {
	if cfg.VirtualModel == "" {
		cfg.VirtualModel = defaultAlias
	}
	if !cleanID(cfg.VirtualModel) || strings.Contains(cfg.VirtualModel, "/") {
		return nil, errors.New("invalid virtual_model (unprefixed alias required)")
	}
	if cfg.TimeoutMS == 0 {
		cfg.TimeoutMS = 300
	}
	if cfg.TimeoutMS < 1 || cfg.TimeoutMS > 5000 {
		return nil, errors.New("timeout_ms must be 1..5000")
	}
	if cfg.Endpoint == "" {
		cfg.Endpoint = "http://127.0.0.1:8787/decide"
	}
	endpoint, err := url.Parse(cfg.Endpoint)
	if err != nil || endpoint.User != nil || endpoint.RawQuery != "" || endpoint.Fragment != "" || endpoint.Host == "" || endpoint.Path != "/decide" || endpoint.RawPath != "" {
		return nil, errors.New("endpoint must be an explicit /decide URL without credentials, query or fragment")
	}
	// Plaintext bearer tokens and prompts never leave a loopback interface.
	ip := net.ParseIP(endpoint.Hostname())
	if endpoint.Scheme != "https" && (endpoint.Scheme != "http" || ip == nil || !ip.IsLoopback()) {
		return nil, errors.New("endpoint requires HTTPS or a literal loopback HTTP address")
	}
	if cfg.TokenEnv == "" {
		cfg.TokenEnv = "LLMROUTER_TOKEN"
	}
	token := os.Getenv(cfg.TokenEnv)
	if strings.TrimSpace(token) == "" || strings.ContainsAny(token, "\r\n") {
		return nil, errors.New("sidecar bearer token is required in the configured environment variable")
	}
	if len(cfg.Deployments) == 0 || len(cfg.Deployments) > 256 {
		return nil, errors.New("deployments must contain 1..256 mappings")
	}
	seen := map[pair]bool{}
	for _, d := range cfg.Deployments {
		if !cleanID(d.BackendID) || !cleanID(d.ModelID) || !cleanID(d.Provider) || !cleanID(d.Model) || strings.Contains(d.Provider, "/") || d.Model == cfg.VirtualModel {
			return nil, errors.New("invalid deployment mapping")
		}
		p := pair{d.BackendID, d.ModelID}
		if seen[p] {
			return nil, errors.New("duplicate symbolic deployment mapping")
		}
		seen[p] = true
	}
	transport := &http.Transport{
		// Deliberately do not read proxy environment: prompt and bearer key
		// must reach the configured sidecar, never an ambient forward proxy.
		DialContext:  (&net.Dialer{Timeout: time.Duration(cfg.TimeoutMS) * time.Millisecond, KeepAlive: 30 * time.Second}).DialContext,
		MaxIdleConns: 16, MaxIdleConnsPerHost: 16, IdleConnTimeout: 30 * time.Second,
		MaxResponseHeaderBytes: 16 << 10,
		TLSHandshakeTimeout:    time.Duration(cfg.TimeoutMS) * time.Millisecond,
		DisableCompression:     true,
	}
	return &selector{cfg, token, &http.Client{Transport: transport, Timeout: time.Duration(cfg.TimeoutMS) * time.Millisecond, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}, nil
}

type message struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}
type request struct {
	Messages    []message `json:"messages"`
	SessionID   string    `json:"session_id"`
	RequestID   string    `json:"request_id,omitempty"`
	Constraints struct {
		AllowedModels []string `json:"allowed_models"`
	} `json:"constraints"`
}
type decision struct {
	ModelID   string `json:"model_id"`
	BackendID string `json:"backend_id"`
}

// namespaceSession avoids cross-tenant affinity collisions and never sends raw
// credentials or user/session IDs. No session inference is shared by tenants.
func namespaceSession(tenant, session string, messages []message) string {
	if session == "" {
		for _, m := range messages {
			if m.Role == "user" {
				session = m.Content
				break
			}
		}
	}
	b, _ := json.Marshal([]string{tenant, session})
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

// selectRoute filters *pairs* locally using the gateway's resolved grant.
// Router v1 can constrain symbolic model IDs, but cannot constrain an
// individual backend/model pair in the request. An inadmissible response is
// therefore rejected, not remapped or executed.
func (s *selector) selectRoute(ctx context.Context, messages []message, tenant, session, requestID string, allowed func(deployment) bool) (target, map[target]bool, error) {
	candidates := map[pair]target{}
	permitted := map[target]bool{}
	models := map[string]bool{}
	for _, d := range s.cfg.Deployments {
		if !allowed(d) {
			continue
		}
		t := target{d.Provider, d.Model}
		candidates[pair{d.BackendID, d.ModelID}] = t
		permitted[t] = true
		models[d.ModelID] = true
	}
	if len(candidates) == 0 {
		return target{}, nil, errors.New("no permitted llmrouter deployments")
	}
	if len(messages) == 0 {
		return target{}, nil, errors.New("no text messages to route")
	}
	r := request{Messages: messages, SessionID: namespaceSession(tenant, session, messages)}
	if requestID != "" {
		// The legacy sidecar echoes request_id into a header. Use a fixed-length
		// safe opaque ID, rather than raw user-controlled header text.
		material, _ := json.Marshal([]string{tenant, requestID})
		sum := sha256.Sum256(material)
		r.RequestID = hex.EncodeToString(sum[:])
	}
	for m := range models {
		r.Constraints.AllowedModels = append(r.Constraints.AllowedModels, m)
	}
	sort.Strings(r.Constraints.AllowedModels)
	payload, err := json.Marshal(r)
	if err != nil || len(payload) > maxRequest {
		return target{}, nil, errors.New("llmrouter decision request exceeds size limit")
	}
	ctx, cancel := context.WithTimeout(ctx, time.Duration(s.cfg.TimeoutMS)*time.Millisecond)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, s.cfg.Endpoint, bytes.NewReader(payload))
	if err != nil {
		return target{}, nil, errors.New("could not construct llmrouter decision request")
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+s.token)
	resp, err := s.client.Do(req)
	// Do not log sidecar URLs, error bodies, request material or credentials.
	if err != nil {
		return target{}, nil, errors.New("llmrouter sidecar unavailable")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return target{}, nil, fmt.Errorf("llmrouter returned HTTP %d", resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
	if err != nil || len(body) > maxResponse {
		return target{}, nil, errors.New("llmrouter response too large or unreadable")
	}
	var d decision
	if err = json.Unmarshal(body, &d); err != nil || !cleanID(d.ModelID) || !cleanID(d.BackendID) {
		return target{}, nil, errors.New("invalid llmrouter decision response")
	}
	t, ok := candidates[pair{d.BackendID, d.ModelID}]
	if !ok {
		return target{}, nil, errors.New("llmrouter selected an unmapped or unauthorized pair")
	}
	return t, permitted, nil
}
