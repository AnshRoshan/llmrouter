package main

import (
	"bufio"
	"encoding/json"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/maximhq/bifrost/core/schemas"
)

// Opt-in integration smoke: use the actual repo's Python decision sidecar;
// never contact a real LLM provider. This is not a Bifrost HTTP server test.
func TestLivePythonSidecar(t *testing.T) {
	if os.Getenv("LLMROUTER_TEST_PYTHON") != "1" {
		t.Skip("set LLMROUTER_TEST_PYTHON=1 to exercise the real decision sidecar")
	}
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Fatal(err)
	}
	sourcePath := os.Getenv("LLMROUTER_PYTHON_SRC")
	if sourcePath == "" {
		sourcePath = "../../llmrouter/src"
	}
	src, err := filepath.Abs(sourcePath)
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(python, "-u", "-c", `
from llmrouter.serve import build_router, create_server
s = create_server(build_router(), port=0, token="dummy-test-secret")
print("LLMROUTER_TEST_PORT="+str(s.server_port), flush=True)
s.serve_forever()
`)
	cmd.Env = append(os.Environ(), "PYTHONPATH="+src, "PYTHONDONTWRITEBYTECODE=1")
	testLiveSidecar(t, cmd)
}

// Optional second-runtime smoke after the Node package has been built locally.
func TestLiveNodeSidecar(t *testing.T) {
	serveJS := os.Getenv("LLMROUTER_NODE_SERVE_JS")
	if serveJS == "" {
		t.Skip("set LLMROUTER_NODE_SERVE_JS to the built npm/llmrouter/dist/serve.js")
	}
	node, err := exec.LookPath("node")
	if err != nil {
		t.Fatal(err)
	}
	serveJS, err = filepath.Abs(serveJS)
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(node, "--input-type=module", "-e", `
import { pathToFileURL } from "node:url";
const { createDecideServer } = await import(pathToFileURL(process.argv[2]).href);
const { server } = createDecideServer({ token: "dummy-test-secret" });
server.listen(0, "127.0.0.1", () => console.log("LLMROUTER_TEST_PORT="+server.address().port));
`, "sidecar-test", serveJS)
	testLiveSidecar(t, cmd)
}

func testLiveSidecar(t *testing.T, cmd *exec.Cmd) {
	t.Helper()
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err = cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cmd.Process.Kill(); _ = cmd.Wait() })
	port := make(chan string, 1)
	go func() {
		scan := bufio.NewScanner(stdout)
		for scan.Scan() {
			if candidate, ok := strings.CutPrefix(strings.TrimSpace(scan.Text()), "LLMROUTER_TEST_PORT="); ok {
				n, err := strconv.Atoi(candidate)
				if err == nil && n > 0 && n <= 65535 {
					port <- candidate
					return
				}
			}
		}
		port <- ""
	}()
	var p string
	select {
	case p = <-port:
	case <-time.After(20 * time.Second):
		t.Fatal("sidecar did not become ready")
	}
	if p == "" {
		t.Fatal("sidecar failed to bind an ephemeral port")
	}
	t.Setenv("TEST_ROUTER_ID_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
	t.Setenv("TEST_ROUTER_TOKEN", "dummy-test-secret")
	cfg := settings{Endpoint: "http://127.0.0.1:" + p + "/decide", TokenEnv: "TEST_ROUTER_TOKEN", IdentityKeyEnv: "TEST_ROUTER_ID_KEY", TimeoutMS: 3000, Deployments: []deployment{{"openai", "gpt-frontier-class", "openai", "configured-model"}}}
	if err := Init(cfg); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = Cleanup() })
	ctx := ctxFor("tenant", map[target]bool{{"openai", "configured-model"}: true})
	req := chat("", defaultAlias)
	req.RequestType = schemas.ChatCompletionStreamRequest
	if err := PreRequestHook(ctx, req); err != nil {
		t.Fatal(err)
	}
	provider, model, _ := req.GetRequestFields()
	if provider != "openai" || model != "configured-model" {
		t.Fatalf("unexpected route %s/%s", provider, model)
	}
	if _, short, _ := PreLLMHook(ctx, req); short != nil {
		t.Fatal("live sidecar decision rejected")
	}

	// The health request is test-only feature detection, not the adapter's
	// negotiation mechanism: its strict path requires same-response proof.
	health, err := http.NewRequest(http.MethodGet, "http://127.0.0.1:"+p+"/healthz", nil)
	if err != nil {
		t.Fatal(err)
	}
	health.Header.Set("Authorization", "Bearer dummy-test-secret")
	resp, err := (&http.Client{Timeout: 3 * time.Second}).Do(health)
	if err != nil {
		t.Fatal(err)
	}
	var h struct {
		Capabilities []string `json:"capabilities"`
	}
	err = json.NewDecoder(resp.Body).Decode(&h)
	_ = resp.Body.Close()
	if err != nil || resp.StatusCode != 200 {
		t.Fatal("sidecar health check failed")
	}
	supported := false
	for _, capability := range h.Capabilities {
		if capability == "allowed_pairs_v1" {
			supported = true
		}
	}
	if os.Getenv("LLMROUTER_REQUIRE_LIVE_EXACT_PAIRS") == "1" && !supported {
		t.Fatal("expected a sidecar advertising allowed_pairs_v1")
	}
	t.Run("same-response-exact-pair-proof", func(t *testing.T) {
		cfg.RequireExactPairs = true
		if err := Init(cfg); err != nil {
			t.Fatal(err)
		}
		ctx := ctxFor("tenant", map[target]bool{{"openai", "configured-model"}: true})
		req := chat("", defaultAlias)
		err := PreRequestHook(ctx, req)
		if (err == nil) != supported {
			t.Fatalf("exact mode must match capability support: capability=%v, error=%v", supported, err)
		}
		if _, short, _ := PreLLMHook(ctx, req); (short == nil) != supported {
			t.Fatal("exact-pair guard failed")
		}
		t.Logf("live sidecar exact-pair proof support: %v", supported)
	})
}
