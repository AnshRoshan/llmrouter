package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/maximhq/bifrost/core/schemas"
)

type grant struct {
	schemas.Grant
	access   schemas.Access
	identity schemas.Identity
}

func (g grant) Access() schemas.Access     { return g.access }
func (g grant) Identity() schemas.Identity { return g.identity }

type identity struct {
	schemas.Identity
	id string
}

func (i identity) VirtualKey() *schemas.EntityRef { return &schemas.EntityRef{ID: i.id} }
func (i identity) User() *schemas.UserRef         { return nil }
func (i identity) Project() *schemas.EntityRef    { return nil }
func (i identity) Presented() bool                { return true }

type access struct {
	schemas.Access
	allowed map[target]bool
}

func (a access) IsProviderAllowed(p string) bool {
	for t := range a.allowed {
		if t.Provider == p {
			return true
		}
	}
	return false
}
func (a access) IsModelAllowed(p, m string) bool { return a.allowed[target{p, m}] }

func setup(t *testing.T, handler http.HandlerFunc, timeout int) settings {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	t.Setenv("TEST_ROUTER_ID_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
	t.Setenv("TEST_ROUTER_TOKEN", "dummy-test-secret")
	cfg := settings{Endpoint: srv.URL + "/decide", TokenEnv: "TEST_ROUTER_TOKEN", IdentityKeyEnv: "TEST_ROUTER_ID_KEY", TimeoutMS: timeout, Deployments: []deployment{
		{BackendID: "openai", ModelID: "gpt-frontier-class", Provider: "openai", Model: "model-a"},
		{BackendID: "azure", ModelID: "gpt-frontier-class", Provider: "azure", Model: "model-a-azure"},
		{BackendID: "anthropic", ModelID: "claude-sonnet-class", Provider: "anthropic", Model: "model-b"},
	}}
	if err := Init(cfg); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = Cleanup() })
	return cfg
}
func chat(provider schemas.ModelProvider, model string) *schemas.BifrostRequest {
	question := "test prompt"
	return &schemas.BifrostRequest{RequestType: schemas.ChatCompletionRequest, ChatRequest: &schemas.BifrostChatRequest{
		Provider: provider, Model: model, Input: []schemas.ChatMessage{{Role: schemas.ChatMessageRoleUser, Content: &schemas.ChatMessageContent{ContentStr: &question}}},
	}}
}
func ctxFor(id string, allowed map[target]bool) *schemas.BifrostContext {
	ctx := schemas.NewBifrostContext(nil, time.Time{})
	ctx.SetGrant(grant{access: access{allowed: allowed}, identity: identity{id: id}})
	ctx.SetValue(schemas.BifrostContextKeySessionID, "same-session")
	ctx.SetValue(schemas.BifrostContextKeyRequestID, "bad\r\nheader")
	return ctx
}
func TestRouteAndGuard(t *testing.T) {
	var mu sync.Mutex
	var captured []request
	var calls atomic.Int32
	setup(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Path != "/decide" || r.Method != http.MethodPost || r.Header.Get("Authorization") != "Bearer dummy-test-secret" {
			t.Error("invalid sidecar call")
		}
		var req request
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Error(err)
			w.WriteHeader(400)
			return
		}
		mu.Lock()
		captured = append(captured, req)
		mu.Unlock()
		_, _ = w.Write([]byte(`{"model_id":"gpt-frontier-class","backend_id":"openai","reasons":["ignored"]}`))
	}, 300)
	allow := map[target]bool{{"openai", "model-a"}: true}
	for _, tenant := range []string{"tenant-a", "tenant-b"} {
		ctx := ctxFor(tenant, allow)
		req := chat("", defaultAlias)
		if err := PreRequestHook(ctx, req); err != nil {
			t.Fatal(err)
		}
		p, m, _ := req.GetRequestFields()
		if p != "openai" || m != "model-a" {
			t.Fatalf("bad route %s/%s", p, m)
		}
		if *req.ChatRequest.Input[0].Content.ContentStr != "test prompt" {
			t.Fatal("input mutated")
		}
		if _, short, err := PreLLMHook(ctx, req); err != nil || short != nil {
			t.Fatalf("permitted request rejected: %v %v", short, err)
		}
		// Downstream changes must not escape the preapproved pair list.
		req.SetProvider("azure")
		req.SetModel("model-a-azure")
		if _, short, _ := PreLLMHook(ctx, req); short == nil || short.Error == nil || *short.Error.AllowFallbacks {
			t.Fatal("unmapped fallback escaped guard")
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if calls.Load() != 2 || len(captured) != 2 {
		t.Fatalf("expected one decision per request, got %d", calls.Load())
	}
	if captured[0].SessionID == captured[1].SessionID {
		t.Fatal("tenant session collisions")
	}
	for _, r := range captured {
		if !reflect.DeepEqual(r.Constraints.AllowedModels, []string{"gpt-frontier-class"}) {
			t.Fatalf("bad constraints %v", r.Constraints.AllowedModels)
		}
		if r.Constraints.AllowedPairs != nil {
			t.Fatal("legacy mode sent an exact-pair constraint")
		}
		if len(r.SessionID) != 64 || len(r.RequestID) != 64 || strings.Contains(r.RequestID, "header") {
			t.Fatal("unsafe correlation IDs")
		}
	}
}
func TestExplicitModelsAreUntouched(t *testing.T) {
	var calls atomic.Int32
	setup(t, func(w http.ResponseWriter, r *http.Request) { calls.Add(1); w.WriteHeader(500) }, 300)
	for _, req := range []*schemas.BifrostRequest{chat("openai", "model-a"), chat("", "model-b"), chat("openai", defaultAlias)} {
		beforeP, beforeM, _ := req.GetRequestFields()
		ctx := ctxFor("tenant", nil)
		if err := PreRequestHook(ctx, req); err != nil {
			t.Fatal(err)
		}
		if _, short, _ := PreLLMHook(ctx, req); short != nil {
			t.Fatal("explicit route blocked")
		}
		p, m, _ := req.GetRequestFields()
		if p != beforeP || m != beforeM {
			t.Fatal("explicit route mutated")
		}
	}
	if calls.Load() != 0 {
		t.Fatal("explicit model contacted sidecar")
	}
}

// Use the pinned host's normalizer, including its reasoning_effort shorthand.
// These are ordinary requests for a specific capability, not malformed inputs.
func TestModelSpecificChatRequirements(t *testing.T) {
	var calls atomic.Int32
	setup(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		_, _ = w.Write([]byte(`{"model_id":"gpt-frontier-class","backend_id":"openai"}`))
	}, 300)
	both := map[target]bool{{"openai", "model-a"}: true, {"anthropic", "model-b"}: true}
	for _, tc := range []struct {
		name, params, reason string
	}{
		{"mcp", `{"mcp_servers":[{"type":"url","name":"catalog","url":"https://example.invalid/catalog"}]}`, "tools"},
		{"container", `{"container":{"skills":[{"type":"anthropic","skill_id":"pptx"}]}}`, "tools"},
		{"server-tools", `{"include_server_side_tool_invocations":true}`, "tools"},
		{"json-object", `{"response_format":{"type":"json_object"}}`, "response format"},
		{"json-schema", `{"response_format":{"type":"json_schema","json_schema":{"name":"result","schema":{"type":"object"}}}}`, "response format"},
		{"reasoning", `{"reasoning_effort":"high"}`, "reasoning"},
		{"task-budget", `{"task_budget":{"type":"tokens","total":2048}}`, "reasoning"},
		{"inference-region", `{"inference_geo":"us"}`, "inference region"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var params schemas.ChatParameters
			if err := json.Unmarshal([]byte(tc.params), &params); err != nil {
				t.Fatal(err)
			}
			for _, kind := range []schemas.RequestType{schemas.ChatCompletionRequest, schemas.ChatCompletionStreamRequest} {
				ctx := ctxFor("tenant", both)
				req := chat("", defaultAlias)
				req.RequestType, req.ChatRequest.Params = kind, &params
				if err := PreRequestHook(ctx, req); err == nil || !strings.Contains(err.Error(), tc.reason) {
					t.Fatalf("alias: expected %s diagnostic, got %v", tc.reason, err)
				}
				if _, short, _ := PreLLMHook(ctx, req); short == nil || short.Error == nil {
					t.Fatal("unsupported alias proceeded to execution")
				}
			}
			// The gateway, not this plugin, validates explicitly addressed requests.
			for _, pair := range []target{{"openai", "model-a"}, {"anthropic", "model-b"}} {
				ctx := ctxFor("tenant", both)
				req := chat(schemas.ModelProvider(pair.Provider), pair.Model)
				req.ChatRequest.Params = &params
				if err := PreRequestHook(ctx, req); err != nil {
					t.Fatal(err)
				}
				if _, short, _ := PreLLMHook(ctx, req); short != nil {
					t.Fatal("explicit model blocked")
				}
				provider, model, _ := req.GetRequestFields()
				if string(provider) != pair.Provider || model != pair.Model || req.ChatRequest.Params != &params {
					t.Fatal("explicit request changed")
				}
			}
		})
	}
	if n := calls.Load(); n != 0 {
		t.Fatalf("unexpected decisions: %d", n)
	}
}

func TestPlainChatControlsStillRoute(t *testing.T) {
	for _, tc := range []struct{ provider, model, class string }{
		{"openai", "model-a", "gpt-frontier-class"}, {"anthropic", "model-b", "claude-sonnet-class"},
	} {
		t.Run(tc.provider, func(t *testing.T) {
			setup(t, func(w http.ResponseWriter, r *http.Request) {
				_ = json.NewEncoder(w).Encode(map[string]string{"model_id": tc.class, "backend_id": tc.provider})
			}, 300)
			ctx := ctxFor("tenant", map[target]bool{{tc.provider, tc.model}: true})
			req := chat("", defaultAlias)
			const ordinary = `{"temperature":0.3,"top_p":0.9,"max_completion_tokens":128,"stop":["END"],"response_format":{"type":"text"},"stream_options":{"include_usage":true},"include_server_side_tool_invocations":false}`
			var params schemas.ChatParameters
			if err := json.Unmarshal([]byte(ordinary), &params); err != nil {
				t.Fatal(err)
			}
			req.RequestType, req.ChatRequest.Params = schemas.ChatCompletionStreamRequest, &params
			if err := PreRequestHook(ctx, req); err != nil {
				t.Fatal(err)
			}
			provider, model, _ := req.GetRequestFields()
			if string(provider) != tc.provider || model != tc.model || req.ChatRequest.Params != &params {
				t.Fatal("plain chat did not retain requested controls on selected model")
			}
		})
	}
}

func TestSameSymbolicModelUnauthorizedBackend(t *testing.T) {
	setup(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"model_id":"gpt-frontier-class","backend_id":"azure"}`))
	}, 300)
	ctx := ctxFor("only-openai", map[target]bool{{"openai", "model-a"}: true})
	req := chat("", defaultAlias)
	if err := PreRequestHook(ctx, req); err == nil {
		t.Fatal("unauthorized sidecar result accepted")
	}
	if _, short, _ := PreLLMHook(ctx, req); short == nil || short.Error == nil || *short.Error.StatusCode != 503 {
		t.Fatal("failed open")
	}
}
func TestUnresolvedGrantAndUnsupportedContentNeverSend(t *testing.T) {
	var calls atomic.Int32
	setup(t, func(w http.ResponseWriter, r *http.Request) { calls.Add(1); w.WriteHeader(500) }, 300)
	req := chat("", defaultAlias)
	ctx := schemas.NewBifrostContext(nil, time.Time{})
	if err := PreRequestHook(ctx, req); err == nil {
		t.Fatal("unresolved tenant accepted")
	}
	if _, short, _ := PreLLMHook(ctx, req); short == nil {
		t.Fatal("unresolved tenant not blocked")
	}
	ctx = ctxFor("tenant", map[target]bool{{"openai", "model-a"}: true})
	req = chat("", defaultAlias)
	req.ChatRequest.Input[0].Content = &schemas.ChatMessageContent{ContentBlocks: []schemas.ChatContentBlock{{Type: schemas.ChatContentBlockTypeImage}}}
	if err := PreRequestHook(ctx, req); err == nil {
		t.Fatal("image silently routed as text")
	}
	if calls.Load() != 0 {
		t.Fatal("invalid request reached sidecar")
	}
}
func TestTimeoutRedirectAndOversize(t *testing.T) {
	for _, tc := range []struct {
		name    string
		handler http.HandlerFunc
	}{
		{"timeout", func(w http.ResponseWriter, r *http.Request) {
			select {
			case <-r.Context().Done():
			case <-time.After(500 * time.Millisecond):
			}
		}},
		{"redirect", func(w http.ResponseWriter, r *http.Request) { http.Redirect(w, r, "/never-follow", 302) }},
		{"too-large", func(w http.ResponseWriter, r *http.Request) {
			_, _ = w.Write([]byte(strings.Repeat("a", maxResponse+1)))
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			timeout := 300
			if tc.name == "timeout" {
				timeout = 40
			}
			setup(t, tc.handler, timeout)
			req := chat("", defaultAlias)
			ctx := ctxFor("tenant", map[target]bool{{"openai", "model-a"}: true})
			start := time.Now()
			if err := PreRequestHook(ctx, req); err == nil {
				t.Fatal("failed response accepted")
			}
			if tc.name == "timeout" && time.Since(start) > 450*time.Millisecond {
				t.Fatal("decision timeout not enforced")
			}
			if _, short, _ := PreLLMHook(ctx, req); short == nil {
				t.Fatal("failed response leaked past guard")
			}
		})
	}
}
func TestConfigValidation(t *testing.T) {
	t.Setenv("TEST_ROUTER_ID_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
	t.Setenv("TEST_ROUTER_TOKEN", "dummy")
	valid := settings{TokenEnv: "TEST_ROUTER_TOKEN", IdentityKeyEnv: "TEST_ROUTER_ID_KEY", Deployments: []deployment{{"b", "m", "openai", "real-model"}}}
	for _, endpoint := range []string{"http://example.com/decide", "https://user:pass@example.com/decide", "https://example.com/decide?foo=x", "http://127.0.0.1:9/no"} {
		cfg := valid
		cfg.Endpoint = endpoint
		if _, err := newSelector(cfg); err == nil {
			t.Errorf("unsafe endpoint accepted: %s", endpoint)
		}
	}
	if _, err := newSelector(valid); err != nil {
		t.Fatal(err)
	}
	bad := valid
	bad.Deployments = append(append([]deployment{}, valid.Deployments...), valid.Deployments[0])
	if _, err := newSelector(bad); err == nil {
		t.Fatal("duplicate pair mapping accepted")
	}
	bad = valid
	bad.Deployments = append(append([]deployment{}, valid.Deployments...), deployment{"other-backend", "other-class", "OPENAI", "Real-Model"})
	if _, err := newSelector(bad); err == nil {
		t.Fatal("ambiguous case-folded concrete target mapping accepted")
	}
	bad = valid
	bad.IdentityKeyEnv = bad.TokenEnv
	if _, err := newSelector(bad); err == nil {
		t.Fatal("identity-key/token environment reuse accepted")
	}
	bad = valid
	bad.IdentityKeyEnv = "MISSING_ID_KEY_FOR_TEST"
	t.Setenv(bad.IdentityKeyEnv, "")
	if _, err := newSelector(bad); err == nil {
		t.Fatal("missing independent identity key accepted")
	}
}

// Exercise the hooks as a gateway-facing boundary with two local HTTP
// services. The fake provider is called only after a permitted route; this is
// a hook-level harness, not the Bifrost HTTP binary or its retry engine.
func TestMockProviderBoundary(t *testing.T) {
	var providerCalls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		providerCalls.Add(1)
		var payload map[string]any
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil || payload["model"] != "model-a" {
			t.Error("wrong concrete model reached mock provider")
		}
		_, _ = w.Write([]byte(`{"id":"test","choices":[{"message":{"role":"assistant","content":"mock"}}]}`))
	}))
	defer upstream.Close()
	setup(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"model_id":"gpt-frontier-class","backend_id":"openai"}`))
	}, 300)
	attempt := func(ctx *schemas.BifrostContext, req *schemas.BifrostRequest) {
		_ = PreRequestHook(ctx, req)
		if _, short, _ := PreLLMHook(ctx, req); short != nil {
			return
		}
		p, m, _ := req.GetRequestFields()
		if p != "openai" {
			t.Fatalf("wrong provider: %s", p)
		}
		body, _ := json.Marshal(map[string]string{"model": m})
		resp, err := upstream.Client().Post(upstream.URL+"/v1/chat/completions", "application/json", bytes.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
	}
	attempt(ctxFor("allowed", map[target]bool{{"openai", "model-a"}: true}), chat("", defaultAlias))
	attempt(ctxFor("denied", map[target]bool{{"anthropic", "model-b"}: true}), chat("", defaultAlias))
	if providerCalls.Load() != 1 {
		t.Fatalf("expected one mock provider call, got %d", providerCalls.Load())
	}
}

func TestOpaqueSessionIdentityAndOptOut(t *testing.T) {
	var mu sync.Mutex
	var recorded []request
	setup(t, func(w http.ResponseWriter, r *http.Request) {
		var req request
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Error(err)
			w.WriteHeader(400)
			return
		}
		mu.Lock()
		recorded = append(recorded, req)
		mu.Unlock()
		_, _ = w.Write([]byte(`{"model_id":"gpt-frontier-class","backend_id":"openai"}`))
	}, 300)
	allowed := map[target]bool{{"openai", "model-a"}: true}
	// Two turns with the same explicit gateway session, two identical
	// independent requests, and two requests that opt out of affinity.
	for i := 0; i < 6; i++ {
		ctx := ctxFor("tenant", allowed)
		ctx.SetValue(schemas.BifrostContextKeyRequestID, "same-session")
		if i == 2 || i == 3 {
			ctx.SetValue(schemas.BifrostContextKeySessionID, "")
		}
		if i == 4 || i == 5 {
			ctx.SetValue(schemas.BifrostContextKeySessionAffinity, false)
		}
		if err := PreRequestHook(ctx, chat("", defaultAlias)); err != nil {
			t.Fatal(err)
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if len(recorded) != 6 {
		t.Fatal("expected 6 decisions")
	}
	if recorded[0].SessionID != recorded[1].SessionID {
		t.Fatal("explicit session ID changed across turns")
	}
	if recorded[0].SessionID == recorded[0].RequestID {
		t.Fatal("request/session HMAC domain separation failed")
	}
	// No content-derived identity, even though prompts/request IDs match.
	unique := map[string]bool{recorded[0].SessionID: true}
	for _, r := range recorded[2:] {
		if unique[r.SessionID] {
			t.Fatal("independent or opt-out request shared a sticky session")
		}
		unique[r.SessionID] = true
	}
	for _, r := range recorded {
		if len(r.SessionID) != 64 || len(r.RequestID) != 64 || strings.Contains(r.SessionID, "same-session") {
			t.Fatal("raw identifier leaked")
		}
	}
}

func TestLateProviderRestrictionFailsClosed(t *testing.T) {
	setup(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"model_id":"gpt-frontier-class","backend_id":"openai"}`))
	}, 300)
	for _, restriction := range []any{[]schemas.ModelProvider{"anthropic"}, []schemas.ModelProvider{}, "unexpected type"} {
		ctx := ctxFor("tenant", map[target]bool{{"openai", "model-a"}: true})
		req := chat("", defaultAlias)
		if err := PreRequestHook(ctx, req); err != nil {
			t.Fatal(err)
		}
		ctx.SetValue(schemas.BifrostContextKeyRoutingAllowedProviders, restriction)
		if _, short, _ := PreLLMHook(ctx, req); short == nil {
			t.Fatal("late provider restriction bypassed")
		}
	}
}

func TestMalformedDecisionsRejected(t *testing.T) {
	for _, body := range []string{
		`{"model_id":"gpt-frontier-class","backend_id":"openai","error":"failure"}`,
		`{"model_id":"bad","model_id":"gpt-frontier-class","backend_id":"openai"}`,
		`{"model_id":"gpt-frontier-class","backend_id":"openai","Backend_ID":"bad"}`,
		`{"model_id":"gpt-frontier-class","backend_id":"openai","Error":null}`,
		`{"model_id":"gpt-frontier-class","backend_id":"openai"}null`,
		`{"model_id":"*","backend_id":"openai"}`,
	} {
		if _, err := parseDecision([]byte(body)); err == nil {
			t.Errorf("malformed decision accepted: %s", body)
		}
	}
	if _, err := parseDecision([]byte(`{"model_id":"gpt-frontier-class","backend_id":"openai","error":null,"candidates":[]}`)); err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"*", "model-*", "any?", "model\u0001prefix", "a\u2003b"} {
		if cleanID(id) {
			t.Errorf("not an explicit clean deployment id: %q", id)
		}
	}
}

func TestDirectProviderCredentialRequiresExplicitRoute(t *testing.T) {
	var calls atomic.Int32
	setup(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		_, _ = w.Write([]byte(`{"model_id":"gpt-frontier-class","backend_id":"openai"}`))
	}, 300)
	ctx := ctxFor("tenant", map[target]bool{{"openai", "model-a"}: true})
	ctx.SetValue(schemas.BifrostContextKeyDirectKey, schemas.Key{})
	req := chat("", defaultAlias)
	if err := PreRequestHook(ctx, req); err == nil {
		t.Fatal("automatic routing accepted direct key")
	}
	if _, short, _ := PreLLMHook(ctx, req); short == nil {
		t.Fatal("direct key not blocked")
	}
	if calls.Load() != 0 {
		t.Fatal("sidecar contacted for direct-key alias")
	}
	req = chat("openai", "model-a")
	if err := PreRequestHook(ctx, req); err != nil {
		t.Fatal("explicit route was mutated")
	}
	if _, short, _ := PreLLMHook(ctx, req); short != nil {
		t.Fatal("explicit direct-key route blocked by plugin")
	}
	// Even a late direct credential injected downstream must not be sent
	// to a provider chosen by automatic routing.
	ctx = ctxFor("tenant", map[target]bool{{"openai", "model-a"}: true})
	req = chat("", defaultAlias)
	if err := PreRequestHook(ctx, req); err != nil {
		t.Fatal(err)
	}
	ctx.SetValue(schemas.BifrostContextKeyDirectKey, schemas.Key{})
	if _, short, _ := PreLLMHook(ctx, req); short == nil {
		t.Fatal("late direct key escaped guard")
	}
}

func TestNegotiatedExactPairMode(t *testing.T) {
	for _, tc := range []struct {
		name, header, backend string
		wantRoute             bool
	}{
		{"advertised", "future_cap, allowed_pairs_v1", "openai", true},
		{"legacy-no-proof", "", "openai", false},
		{"substring-not-proof", "fake_allowed_pairs_v1", "openai", false},
		{"proof-but-outside-pair", "allowed_pairs_v1", "azure", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var posts atomic.Int32
			cfg := setup(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/decide" {
					t.Error("expected one decision POST, no health probe")
				}
				if r.Header.Get("Authorization") != "Bearer dummy-test-secret" {
					t.Error("missing bearer auth")
				}
				posts.Add(1)
				var payload request
				if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
					t.Error(err)
				}
				expected := []decision{{ModelID: "gpt-frontier-class", BackendID: "openai"}}
				if !reflect.DeepEqual(payload.Constraints.AllowedPairs, expected) {
					t.Errorf("wrong exact allowed pairs: %v", payload.Constraints.AllowedPairs)
				}
				if tc.header != "" {
					w.Header().Set(capabilitiesHeader, tc.header)
				}
				_, _ = w.Write([]byte(`{"model_id":"gpt-frontier-class","backend_id":"` + tc.backend + `"}`))
			}, 300)
			cfg.RequireExactPairs = true
			if err := Init(cfg); err != nil {
				t.Fatal(err)
			}
			ctx := ctxFor("tenant", map[target]bool{{"openai", "model-a"}: true})
			req := chat("", defaultAlias)
			err := PreRequestHook(ctx, req)
			if (err == nil) != tc.wantRoute {
				t.Fatalf("route result: %v", err)
			}
			_, short, _ := PreLLMHook(ctx, req)
			if (short == nil) != tc.wantRoute {
				t.Fatalf("guard result: %v", short)
			}
			if posts.Load() != 1 {
				t.Fatalf("strict mode must make one decision round trip, got %d", posts.Load())
			}
		})
	}
}
