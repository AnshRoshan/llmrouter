package main

import (
	"bufio"
	"os"
	"os/exec"
	"path/filepath"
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
	src, err := filepath.Abs("../../llmrouter/src")
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(python, "-u", "-c", `
from llmrouter.serve import build_router, create_server
s = create_server(build_router(), port=0, token="dummy-test-secret")
print(s.server_port, flush=True)
s.serve_forever()
`)
	cmd.Env = append(os.Environ(), "PYTHONPATH="+src, "PYTHONDONTWRITEBYTECODE=1")
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err = cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cmd.Process.Kill(); _ = cmd.Wait() })
	port := make(chan string, 1)
	go func() { line, _ := bufio.NewReader(stdout).ReadString('\n'); port <- strings.TrimSpace(line) }()
	var p string
	select {
	case p = <-port:
	case <-time.After(5 * time.Second):
		t.Fatal("sidecar did not become ready")
	}
	if p == "" {
		t.Fatal("sidecar failed to bind an ephemeral port")
	}
	t.Setenv("TEST_ROUTER_ID_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
	t.Setenv("TEST_ROUTER_TOKEN", "dummy-test-secret")
	if err := Init(settings{Endpoint: "http://127.0.0.1:" + p + "/decide", TokenEnv: "TEST_ROUTER_TOKEN", IdentityKeyEnv: "TEST_ROUTER_ID_KEY", TimeoutMS: 1000, Deployments: []deployment{{"openai", "gpt-frontier-class", "openai", "configured-model"}}}); err != nil {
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
}
