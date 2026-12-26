// Package main builds an optional Bifrost Go plugin. The HTTP client is kept
// independent of Bifrost's schema types so the decision contract can be tested
// without starting the gateway.
package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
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
	"unicode"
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
	Endpoint          string `json:"endpoint"`
	TokenEnv          string `json:"token_env"`
	IdentityKeyEnv    string `json:"identity_key_env"`
	VirtualModel      string `json:"virtual_model"`
	TimeoutMS         int    `json:"timeout_ms"`
	RequireExactPairs bool   `json:"require_exact_pairs"`
	// Unsafe to enable on a multi-tenant gateway. It admits only requests
	// that present no credential or unresolved identity/grant.
	AllowUnscoped bool         `json:"allow_unscoped"`
	Deployments   []deployment `json:"deployments"`
}

type pair struct{ Backend, Model string }
type target struct{ Provider, Model string }

type selector struct {
	cfg         settings
	token       string
	identityKey []byte
	client      *http.Client
}

func cleanID(s string) bool {
	if s == "" || len(s) > 256 || strings.ContainsAny(s, "*?") {
		return false
	}
	for _, r := range s {
		if unicode.IsControl(r) || unicode.IsSpace(r) {
			return false
		}
	}
	return true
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
	if cfg.IdentityKeyEnv == "" {
		cfg.IdentityKeyEnv = "LLMROUTER_ID_KEY"
	}
	if cfg.IdentityKeyEnv == cfg.TokenEnv {
		return nil, errors.New("identity_key_env must be separate from the bearer token environment variable")
	}
	encodedKey := os.Getenv(cfg.IdentityKeyEnv)
	identityKey, err := base64.StdEncoding.DecodeString(encodedKey)
	if err != nil || len(identityKey) != 32 || encodedKey == token || string(identityKey) == token {
		return nil, errors.New("identity_key_env requires a separate base64-encoded 32-byte secret")
	}
	if len(cfg.Deployments) == 0 || len(cfg.Deployments) > 256 {
		return nil, errors.New("deployments must contain 1..256 mappings")
	}
	seen := map[pair]bool{}
	concrete := map[target]bool{}
	for _, d := range cfg.Deployments {
		if !cleanID(d.BackendID) || !cleanID(d.ModelID) || !cleanID(d.Provider) || !cleanID(d.Model) || strings.Contains(d.Provider, "/") || strings.EqualFold(d.Model, cfg.VirtualModel) {
			return nil, errors.New("invalid deployment mapping")
		}
		p := pair{d.BackendID, d.ModelID}
		if seen[p] {
			return nil, errors.New("duplicate symbolic deployment mapping")
		}
		seen[p] = true
		// Two symbolic pairs mapping to one gateway target falsely imply two
		// independent deployment/cache identities. Reject ambiguity even if
		// spelling differs only by case.
		t := target{strings.ToLower(d.Provider), strings.ToLower(d.Model)}
		if concrete[t] {
			return nil, errors.New("duplicate concrete provider/model deployment mapping")
		}
		concrete[t] = true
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
	return &selector{
		cfg: cfg, token: token, identityKey: identityKey,
		client: &http.Client{Transport: transport, Timeout: time.Duration(cfg.TimeoutMS) * time.Millisecond, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
	}, nil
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
		AllowedModels []string   `json:"allowed_models"`
		AllowedPairs  []decision `json:"allowed_pairs,omitempty"`
	} `json:"constraints"`
}
type decision struct {
	ModelID   string `json:"model_id"`
	BackendID string `json:"backend_id"`
}

// opaqueID uses domain-separated HMACs so low-entropy identity/session IDs
// cannot be recovered by dictionary attacks on sidecar traces. The separate
// operator-managed identity key is never transmitted to the sidecar.
func (s *selector) opaqueID(purpose, tenant, id string) string {
	material, _ := json.Marshal([]string{"llmrouter-bifrost-v1", purpose, tenant, id})
	h := hmac.New(sha256.New, s.identityKey)
	_, _ = h.Write(material)
	return hex.EncodeToString(h.Sum(nil))
}

// namespaceSession never infers conversation identity from prompt text. If
// Bifrost has no enabled explicit/harness session, use an independent opaque
// random ID; omitting session_id would cause v1 to infer a shared prompt key.
func (s *selector) namespaceSession(tenant, session string) (string, error) {
	if session != "" {
		return s.opaqueID("session", tenant, session), nil
	}
	var randomID [32]byte
	if _, err := rand.Read(randomID[:]); err != nil {
		return "", errors.New("could not generate isolated session ID")
	}
	return hex.EncodeToString(randomID[:]), nil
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
	sessionID, err := s.namespaceSession(tenant, session)
	if err != nil {
		return target{}, nil, err
	}
	r := request{Messages: messages, SessionID: sessionID}
	if requestID != "" {
		// The legacy sidecar echoes request_id into a header. Use a fixed-length
		// safe opaque ID, rather than raw user-controlled header text.
		r.RequestID = s.opaqueID("request", tenant, requestID)
	}
	for m := range models {
		r.Constraints.AllowedModels = append(r.Constraints.AllowedModels, m)
	}
	sort.Strings(r.Constraints.AllowedModels)
	if s.cfg.RequireExactPairs {
		for p := range candidates {
			r.Constraints.AllowedPairs = append(r.Constraints.AllowedPairs, decision{ModelID: p.Model, BackendID: p.Backend})
		}
		sort.Slice(r.Constraints.AllowedPairs, func(i, j int) bool {
			a, b := r.Constraints.AllowedPairs[i], r.Constraints.AllowedPairs[j]
			if a.ModelID == b.ModelID {
				return a.BackendID < b.BackendID
			}
			return a.ModelID < b.ModelID
		})
	}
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
	// The successful decision itself must attest exact-pair support. A
	// separate health request could hit a different replica or add latency.
	// Old servers may ignore the new field, so never dispatch without proof.
	if s.cfg.RequireExactPairs && !hasExactPairProof(resp.Header) {
		return target{}, nil, errors.New("llmrouter exact-pair routing capability unavailable")
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse+1))
	if err != nil || len(body) > maxResponse {
		return target{}, nil, errors.New("llmrouter response too large or unreadable")
	}
	d, err := parseDecision(body)
	if err != nil {
		return target{}, nil, err
	}
	t, ok := candidates[pair{d.BackendID, d.ModelID}]
	if !ok {
		return target{}, nil, errors.New("llmrouter selected an unmapped or unauthorized pair")
	}
	return t, permitted, nil
}

// parseDecision rejects ambiguous top-level keys and any non-null error even
// if the response also contains plausible model/backend IDs. Other decision
// metadata is intentionally ignored, never treated as an execution directive.
func parseDecision(body []byte) (decision, error) {
	invalid := errors.New("invalid llmrouter decision response")
	fields, err := parseResponseFields(body)
	if err != nil {
		return decision{}, invalid
	}
	var d decision
	if json.Unmarshal(fields["model_id"], &d.ModelID) != nil || json.Unmarshal(fields["backend_id"], &d.BackendID) != nil || !cleanID(d.ModelID) || !cleanID(d.BackendID) {
		return decision{}, invalid
	}
	return d, nil
}

// parseResponseFields validates a flat response envelope and rejects an
// ambiguous or unsuccessful response before inspecting its selected fields.
func parseResponseFields(body []byte) (map[string]json.RawMessage, error) {
	invalid := errors.New("invalid llmrouter response envelope")
	dec := json.NewDecoder(bytes.NewReader(body))
	start, err := dec.Token()
	if err != nil || start != json.Delim('{') {
		return nil, invalid
	}
	fields := map[string]json.RawMessage{}
	seen := map[string]bool{}
	for dec.More() {
		token, err := dec.Token()
		k, ok := token.(string)
		if err != nil || !ok || seen[strings.ToLower(k)] {
			return nil, invalid
		}
		seen[strings.ToLower(k)] = true
		var v json.RawMessage
		if err := dec.Decode(&v); err != nil {
			return nil, invalid
		}
		fields[k] = v
	}
	end, err := dec.Token()
	if err != nil || end != json.Delim('}') {
		return nil, invalid
	}
	var discard json.RawMessage
	if err := dec.Decode(&discard); err != io.EOF {
		return nil, invalid
	}
	for k, v := range fields {
		if strings.EqualFold(k, "error") && (k != "error" || !bytes.Equal(bytes.TrimSpace(v), []byte("null"))) {
			return nil, invalid
		}
	}
	return fields, nil
}

const capabilitiesHeader = "X-LLMRouter-Capabilities"

// Match a complete comma-delimited capability token, never a substring.
func hasExactPairProof(headers http.Header) bool {
	for _, value := range headers.Values(capabilitiesHeader) {
		for _, capability := range strings.Split(value, ",") {
			if strings.TrimSpace(capability) == "allowed_pairs_v1" {
				return true
			}
		}
	}
	return false
}
