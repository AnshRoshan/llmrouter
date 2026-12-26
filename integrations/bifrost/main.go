package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"
	"sync/atomic"

	"github.com/maximhq/bifrost/core/schemas"
)

var current atomic.Pointer[selector]

type stateKey struct{}
type routeState struct{ permitted map[target]bool }

func GetName() string { return "llmrouter" }
func Init(config any) error {
	data, err := json.Marshal(config)
	if err != nil {
		return errors.New("invalid llmrouter plugin config")
	}
	var cfg settings
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err = dec.Decode(&cfg); err != nil {
		return errors.New("invalid llmrouter plugin config fields")
	}
	s, err := newSelector(cfg)
	if err != nil {
		return err
	}
	if previous := current.Swap(s); previous != nil {
		previous.client.CloseIdleConnections()
	}
	return nil
}
func Cleanup() error {
	if s := current.Swap(nil); s != nil {
		s.client.CloseIdleConnections()
	}
	return nil
}

// The normalized HTTP path uses map[string]any. A Go SDK caller may supply a
// typed format object; accept an equivalent explicit plain-text declaration.
func plainResponseFormat(format any) bool {
	if fields, ok := format.(map[string]any); ok {
		return len(fields) == 1 && fields["type"] == "text"
	}
	encoded, err := json.Marshal(format)
	return err == nil && bytes.Equal(encoded, []byte(`{"type":"text"}`))
}

// Translate only the initial supported subset: normalized text chat messages.
// Never strip tool history, images, audio or other content and quietly route
// it as text. Bifrost remains responsible for original request execution.
func textMessages(chat *schemas.BifrostChatRequest) ([]message, error) {
	if chat == nil || len(chat.Input) == 0 {
		return nil, errors.New("llmrouter-auto supports chat messages only")
	}
	if p := chat.Params; p != nil {
		// The decision contains messages, not model capability or residency
		// requirements. Do not turn these requests into ordinary text decisions.
		switch {
		case len(p.Tools) > 0 || p.ToolChoice != nil || p.WebSearchOptions != nil || len(p.MCPServers) > 0 || p.Container != nil || (p.IncludeServerSideToolInvocations != nil && *p.IncludeServerSideToolInvocations):
			return nil, errors.New("llmrouter-auto does not select models for tools or containers; use an explicit provider/model")
		case len(p.Modalities) > 0 || p.Audio != nil:
			return nil, errors.New("llmrouter-auto supports text-only chat")
		case p.ResponseFormat != nil && !plainResponseFormat(*p.ResponseFormat):
			return nil, errors.New("llmrouter-auto does not select models for this response format; use an explicit provider/model")
		case p.Reasoning != nil || p.TaskBudget != nil:
			return nil, errors.New("llmrouter-auto does not select models for reasoning controls; use an explicit provider/model")
		case p.InferenceGeo != nil:
			return nil, errors.New("llmrouter-auto does not select models by inference region; use an explicit provider/model")
		}
	}
	msgs := make([]message, 0, len(chat.Input))
	size := 0
	for _, m := range chat.Input {
		role := string(m.Role)
		if (role != "system" && role != "developer" && role != "user" && role != "assistant") || m.ChatToolMessage != nil || m.ChatAssistantMessage != nil || m.Content == nil {
			return nil, errors.New("unsupported role or tool history for llmrouter-auto")
		}
		var content string
		if m.Content.ContentStr != nil {
			content = *m.Content.ContentStr
		} else {
			var blocks []string
			for _, b := range m.Content.ContentBlocks {
				if b.Type != schemas.ChatContentBlockTypeText || b.Text == nil {
					return nil, errors.New("non-text content cannot be routed by llmrouter-auto")
				}
				blocks = append(blocks, *b.Text)
			}
			content = strings.Join(blocks, "\n")
		}
		size += len(content)
		if size > maxRequest || len(msgs) >= 4096 {
			return nil, errors.New("llmrouter decision input too large")
		}
		// The router's workload fingerprint recognizes system, not developer.
		if role == "developer" {
			role = "system"
		}
		msgs = append(msgs, message{role, content})
	}
	return msgs, nil
}

// Only gateway-resolved authorization grants are trusted; never infer tenant
// or model scope from client headers. Unresolved grants are denied by default.
func tenantScope(ctx *schemas.BifrostContext, cfg settings) (string, func(deployment) bool, error) {
	g := ctx.Grant()
	// A project scope presented by the caller but not admitted by governance
	// may not fall through to the base tenant or unscoped path.
	headers, _ := ctx.Value(schemas.BifrostContextKeyRequestHeaders).(map[string]string)
	for _, header := range []string{schemas.HeaderGovernanceProjectID, schemas.HeaderGovernanceProjectName} {
		if _, present := headers[header]; present && (g == nil || g.Identity() == nil || g.Identity().Project() == nil) {
			return "", nil, errors.New("requested project scope has not been resolved")
		}
	}
	if g != nil && g.Access() != nil && g.Identity() != nil {
		identity := g.Identity()
		var tenant string
		if k := identity.VirtualKey(); k != nil && k.ID != "" {
			tenant = "vk:" + k.ID
		} else if u := identity.User(); u != nil && u.ID != "" {
			tenant = "user:" + u.ID
		}
		if tenant != "" {
			if project := identity.Project(); project != nil {
				tenant += "\x00project:" + project.ID
			}
			access := g.Access()
			return tenant, func(d deployment) bool {
				return access.IsProviderAllowed(d.Provider) && access.IsModelAllowed(d.Provider, d.Model)
			}, nil
		}
	}
	// opt-in local demonstration path; a presented, unresolved credential may
	// never fall back to the single-tenant path.
	if cfg.AllowUnscoped && (g == nil || (g.Access() == nil && (g.Identity() == nil || !g.Identity().Presented()))) {
		if raw, _ := ctx.Value(schemas.BifrostContextKeyVirtualKey).(string); raw == "" {
			return "single-tenant", func(deployment) bool { return true }, nil
		}
	}
	return "", nil, errors.New("llmrouter requires a resolved Bifrost tenant grant")
}

// A present allowlist is a restriction, including an empty list or an
// unexpected type (which must fail closed). Re-evaluate during each attempt:
// later routing engines can narrow the allowed providers.
func providerAllowed(ctx *schemas.BifrostContext, provider string) bool {
	raw := ctx.Value(schemas.BifrostContextKeyRoutingAllowedProviders)
	if raw == nil {
		return true
	}
	providers, ok := raw.([]schemas.ModelProvider)
	if !ok {
		return false
	}
	for _, p := range providers {
		if string(p) == provider {
			return true
		}
	}
	return false
}

func requestedAlias(ctx *schemas.BifrostContext, req *schemas.BifrostRequest, alias string) bool {
	if req == nil {
		return false
	}
	provider, model, _ := req.GetRequestFields()
	// Core stamps the caller's original route before PreRequestHook. Respect
	// explicit provider/model requests even if another plugin rewrote them.
	if original, ok := ctx.Value(schemas.BifrostContextKeyRequestedModel).(string); ok {
		originalProvider, _ := ctx.Value(schemas.BifrostContextKeyRequestedProvider).(schemas.ModelProvider)
		return original == alias && originalProvider == ""
	}
	return provider == "" && model == alias
}

func PreRequestHook(ctx *schemas.BifrostContext, req *schemas.BifrostRequest) error {
	s := current.Load()
	if s == nil {
		return nil
	}
	if !requestedAlias(ctx, req, s.cfg.VirtualModel) {
		ctx.SetValue(stateKey{}, (*routeState)(nil))
		return nil
	}
	// Mark before doing anything else. Returning an error from this hook alone
	// DOES NOT stop Bifrost; the per-attempt hook below blocks denied requests.
	ctx.SetValue(stateKey{}, &routeState{})
	// A caller-supplied direct provider credential applies to whichever
	// provider becomes first. Never auto-route it to another provider.
	if ctx.Value(schemas.BifrostContextKeyDirectKey) != nil {
		return errors.New("llmrouter alias does not accept direct provider credentials")
	}
	provider, model, fallbacks := req.GetRequestFields()
	if provider != "" || model != s.cfg.VirtualModel || len(fallbacks) > 0 {
		return errors.New("llmrouter alias cannot be combined with other routing rules or explicit fallbacks")
	}
	if req.SafeguardStage() != 0 {
		return errors.New("llmrouter alias does not route safeguard calls")
	}
	if raw, _ := ctx.Value(schemas.BifrostContextKeyUseRawRequestBody).(bool); raw {
		return errors.New("llmrouter alias requires a normalized chat request")
	}
	if large, _ := ctx.Value(schemas.BifrostContextKeyLargePayloadMode).(bool); large {
		return errors.New("llmrouter alias does not route large-payload passthrough")
	}
	if req.RequestType != schemas.ChatCompletionRequest && req.RequestType != schemas.ChatCompletionStreamRequest {
		return errors.New("llmrouter alias only supports chat completion requests")
	}
	messages, err := textMessages(req.ChatRequest)
	if err != nil {
		return err
	}
	tenant, allowed, err := tenantScope(ctx, s.cfg)
	if err != nil {
		return err
	}
	// Honor an upstream plugin's provider restriction if one exists. Install
	// immediately after governance (and before routing rules) so the normal
	// provider allowlist is calculated on the selected concrete model, not on
	// the artificial alias.
	originalAllowed := allowed
	allowed = func(d deployment) bool { return providerAllowed(ctx, d.Provider) && originalAllowed(d) }

	session := ""
	// Respect Bifrost's native session-affinity opt-out; no prompt-based
	// llmrouter session inference when the gateway declines stickiness.
	if schemas.IsSessionAffinityActive(ctx) {
		session, _ = ctx.Value(schemas.BifrostContextKeySessionID).(string)
	}
	requestID, _ := ctx.Value(schemas.BifrostContextKeyRequestID).(string)
	chosen, permitted, err := s.selectRoute(ctx, messages, tenant, session, requestID, allowed)
	if err != nil {
		return err
	}
	// Only model/provider change; never replace messages/params or synthesize
	// fallback chains. The gateway handles all upstream execution.
	req.SetProvider(schemas.ModelProvider(chosen.Provider))
	req.SetModel(chosen.Model)
	ctx.SetValue(stateKey{}, &routeState{permitted: permitted})
	ctx.AppendRoutingEngineLog("llmrouter", schemas.LogLevelInfo, "Selected a configured permitted model/backend pair")
	return nil
}

func PreLLMHook(ctx *schemas.BifrostContext, req *schemas.BifrostRequest) (*schemas.BifrostRequest, *schemas.LLMPluginShortCircuit, error) {
	state, _ := ctx.Value(stateKey{}).(*routeState)
	s := current.Load()
	if state == nil {
		// Some gateway paths may skip PreRequestHook; do not execute the virtual
		// model if this hook sees it without a decision. Explicit routes pass.
		if s == nil || !requestedAlias(ctx, req, s.cfg.VirtualModel) {
			return req, nil, nil
		}
	} else if req != nil {
		provider, model, _ := req.GetRequestFields()
		if state.permitted[target{string(provider), model}] && providerAllowed(ctx, string(provider)) && ctx.Value(schemas.BifrostContextKeyDirectKey) == nil {
			// Do not let a late route override or fallback escape the gateway's
			// current grant, even when it was admissible at decision time.
			if g := ctx.Grant(); g != nil && g.Access() != nil {
				if g.Access().IsProviderAllowed(string(provider)) && g.Access().IsModelAllowed(string(provider), model) {
					return req, nil, nil
				}
			} else if s != nil && s.cfg.AllowUnscoped {
				if _, _, err := tenantScope(ctx, s.cfg); err == nil {
					return req, nil, nil
				}
			}
		}
	}
	status := 503
	no := false
	code := "llmrouter_route_unavailable"
	return req, &schemas.LLMPluginShortCircuit{Error: &schemas.BifrostError{
		IsBifrostError: true, StatusCode: &status, AllowFallbacks: &no,
		Error: &schemas.ErrorField{Code: &code, Message: "No permitted llmrouter route is available"},
	}}, nil
}

// No outcome feedback in v1: this plugin does not know the committed actual
// attempt reliably across a gateway's fallback/stream lifecycle.
func PostLLMHook(_ *schemas.BifrostContext, resp *schemas.BifrostResponse, bifrostErr *schemas.BifrostError) (*schemas.BifrostResponse, *schemas.BifrostError, error) {
	return resp, bifrostErr, nil
}

func main() {}
