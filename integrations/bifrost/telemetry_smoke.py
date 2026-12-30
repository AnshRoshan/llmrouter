"""Optional pinned native Bifrost telemetry witness over synthetic loopback only.

This is a bounded reader of a fixed test metric subset, not a Prometheus
exporter/parser for arbitrary deployments or an authoritative outcome ledger.
"""
import argparse
import base64
import contextlib
from decimal import Decimal, InvalidOperation
from email.message import Message
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import smoke_bifrost as smoke

MARKER = "synthetic-bifrost-telemetry-content-marker"
SESSION = "synthetic-bifrost-telemetry-session-marker"
SETUP = "synthetic-bifrost-telemetry-disposable-setup-token"
MARKERS = (MARKER, SESSION, SETUP, smoke.TOKEN, smoke.VK_FULL, *smoke.PROVIDER_KEYS.values())
MAX_BYTES = 1 << 20
MAX_LINE = 8192
METRICS = {
    "bifrost_upstream_requests_total": "hooks",
    "bifrost_success_requests_total": "success",
    "bifrost_error_requests_total": "error",
    "bifrost_input_tokens_total": "input",
    "bifrost_output_tokens_total": "output",
    "bifrost_request_retries_count": "retry_observations",
    "bifrost_request_retries_sum": "retry_sum",
    "bifrost_upstream_latency_seconds_count": "upstream_duration_observations",
}
LABEL = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\\r\n]|\\["\\n])*)"(?:,|$)')
NAME = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
ROW = re.compile(r"([A-Za-z_:][A-Za-z0-9_:]*)\{(.*)\} ([0-9.eE+-]{1,64})(?: [0-9]+)?")


def require(ok):
    # Never attach untrusted exposition, labels, raw response bodies or keys to errors.
    if not ok:
        raise ValueError("synthetic telemetry evidence mismatch")


def decode_labels(text):
    labels = {}
    pos = 0
    while pos < len(text):
        label = LABEL.match(text, pos)
        require(label is not None and label[1] not in labels)
        # Prometheus text escapes only backslash, quote and newline in labels.
        labels[label[1]] = re.sub(r"\\([\\\"n])", lambda m: "\n" if m[1] == "n" else m[1], label[2])
        pos = label.end()
    return labels


def aggregate(raw):
    """Only fixed synthetic chat metrics; absence is distinct from a zero sample."""
    require(len(raw) <= MAX_BYTES and all(marker.encode() not in raw for marker in MARKERS))
    stats, samples = {}, set()
    privacy = {"virtual_key_identifier_present": False, "successful_selected_key_identifier_present": False,
               "failed_selected_key_identifier_empty": False}
    for line in raw.decode("utf-8", errors="strict").splitlines():
        require(len(line) <= MAX_LINE)
        name = NAME.match(line.lstrip())
        if name is None or name[0] not in METRICS:
            continue
        match = ROW.fullmatch(line)
        require(match is not None)
        labels = decode_labels(match[2])
        require("method" in labels and labels["method"])
        if labels["method"] != "chat_completion":
            continue  # startup/listing and unrelated methods are not this cohort
        provider = labels.get("provider")
        require(provider in ("mock-a", "mock-b") and labels.get("model") == smoke.MODEL)
        index = "0" if provider == "mock-a" else "1"
        require(labels.get("fallback_index") == index)
        require(labels.get("virtual_key_id") == labels.get("virtual_key_name") == "smoke-full")
        # This pin emits no selected-key attribution on the failed A hook,
        # but identifies B on success. The actual A mock auth is separate evidence.
        if provider == "mock-a":
            require(labels.get("selected_key_id") == labels.get("selected_key_name") == "")
            privacy["failed_selected_key_identifier_empty"] = True
        else:
            require(labels.get("selected_key_id") == "mock-b-key" and labels.get("selected_key_name") == "mock-b-test-key")
            privacy["successful_selected_key_identifier_present"] = True
        require(not {"request_id", "session_id", "user_id", "user_name"}.intersection(labels))
        privacy["virtual_key_identifier_present"] = True
        sample = (name[0], tuple(sorted(labels.items())))
        require(sample not in samples)
        samples.add(sample)
        kind = METRICS[name[0]]
        if kind == "error":
            require(provider == "mock-a" and labels.get("status_code") == "503")
        if kind == "success":
            require(provider == "mock-b")
        if kind == "upstream_duration_observations":
            require(labels.get("is_success") == ("true" if provider == "mock-b" else "false"))
        try:
            value = Decimal(match[3])
        except InvalidOperation:
            raise ValueError("invalid synthetic metric numeric value") from None
        require(value.is_finite() and 0 <= value <= 100 and value == value.to_integral_value())
        # Never return raw metadata; keys below derive only from fixture constants.
        group = f"{provider[-1]}:{index}:{kind}"
        # One known synthetic request per provider/fallback group. Different
        # labelsets for the same metric would be extra cohort evidence too.
        require(group not in stats)
        stats[group] = int(value)
    return stats, privacy


def parser_checks():
    """Offline adversarial anchors for the actual bounded reader."""
    def row(metric, *, provider="mock-a", value="1", **overrides):
        labels = {"provider": provider, "model": smoke.MODEL, "method": "chat_completion",
                  "fallback_index": "0" if provider == "mock-a" else "1",
                  "virtual_key_id": "smoke-full", "virtual_key_name": "smoke-full",
                  "selected_key_id": "" if provider == "mock-a" else provider + "-key",
                  "selected_key_name": "" if provider == "mock-a" else provider + "-test-key",
                  **overrides}
        return (metric + "{" + ",".join(k + "=" + json.dumps(v) for k, v in labels.items())
                + "} " + value + "\n").encode()
    retry = row("bifrost_request_retries_sum", value="0")
    duration = row("bifrost_upstream_latency_seconds_count", is_success="false")
    known_zero = row("bifrost_input_tokens_total", provider="mock-b", value="0")
    require(aggregate(b"")[0] == {})
    require(aggregate(known_zero)[0] == {"b:1:input": 0})
    require(aggregate(retry + duration + known_zero)[0]
            == {"a:0:retry_sum": 0, "a:0:upstream_duration_observations": 1, "b:1:input": 0})
    require(aggregate(row("bifrost_request_retries_sum", method="list_models"))[0] == {})
    bad = [retry + retry, retry.replace(b'provider="mock-a",', b'provider="mock-a",provider="mock-a",'),
           b"bifrost_request_retries_sum 99\n", b"  " + retry, retry + row("bifrost_request_retries_sum", value="0", extra="other"),
           row("bifrost_upstream_latency_seconds_count", is_success="true"),
           row("bifrost_upstream_latency_seconds_count", provider="mock-b", is_success="false"),
           row("bifrost_input_tokens_total", provider="mock-b", selected_key_id="mock-a-key"),
           row("bifrost_input_tokens_total", provider="mock-b", selected_key_name="mock-a-test-key"),
           row("bifrost_error_requests_total", status_code="503", selected_key_id="mock-a-key"),
           row("bifrost_error_requests_total", status_code="503", selected_key_name="mock-a-test-key"),
           row("bifrost_error_requests_total", status_code="502"),
           row("bifrost_input_tokens_total", provider="mock-c"), row("bifrost_input_tokens_total", model="other"),
           row("bifrost_input_tokens_total", fallback_index="2"), row("bifrost_input_tokens_total", user_id="synthetic"),
           row("bifrost_input_tokens_total", virtual_key_id="other"), row("bifrost_input_tokens_total", value="-1"),
           row("bifrost_input_tokens_total", value="NaN"), row("bifrost_input_tokens_total", value="++"),
           row("bifrost_input_tokens_total", value="0.5"),
           row("bifrost_input_tokens_total", value="101"), b"# " + MARKER.encode(), b"x" * (MAX_BYTES + 1),
           b"x" * (MAX_LINE + 1)]
    for raw in bad:
        try:
            aggregate(raw)
        except ValueError:
            continue
        raise ValueError("an invalid synthetic metrics control was accepted")
    return len(bad)



# The optional causal counterexample is not a timing benchmark. Hold A's
# failure before any bytes are written, then bound the entire remaining request
# (including B) by the same local monotonic clock. Header precision is 1 us.
HOLD_A_SECONDS = 1.0
HEADER_NAMES = ("x-bifrost-upstream-latency-ms", "x-bifrost-routing-info-provider",
                "x-bifrost-routing-info-model", "x-bifrost-routing-info-is-fallback",
                "x-bifrost-fallback-index")


class LatencyAttributionInconclusive(ValueError):
    """The measured interval separated neither possible interpretation."""


def unique_response_headers(headers):
    result = {}
    for name in HEADER_NAMES:
        values = headers.get_all(name, [])
        require(len(values) == 1)
        result[name] = values[0]
    return result


def causal_latency_evidence(headers, start, entered, released, b_arrival, end):
    require(headers["x-bifrost-routing-info-provider"] == "mock-b"
            and headers["x-bifrost-routing-info-model"] == smoke.MODEL
            and headers["x-bifrost-routing-info-is-fallback"].lower() == "true"
            and headers["x-bifrost-fallback-index"] == "1")
    value = headers["x-bifrost-upstream-latency-ms"]
    require(re.fullmatch(r"(?:0|[1-9][0-9]{0,7})\.[0-9]{3}", value) is not None)
    whole, fraction = value.split(".")
    reported_ns = int(whole) * 1_000_000 + int(fraction) * 1000
    require(all(type(point) is int for point in (start, entered, released, b_arrival, end))
            and 0 <= start <= entered < released <= b_arrival <= end)
    held_ns, tail_ns = released - entered, end - released
    require(held_ns >= int(HOLD_A_SECONDS * 1_000_000_000))
    require(reported_ns + 1000 >= held_ns and reported_ns <= end - start + 1000)
    # B cannot have begun before A's failed response was sent in this pinned
    # sequential fallback. Even the full post-release client-side interval is
    # shorter than the header. No B elapsed-time estimate is inferred.
    if reported_ns - 1000 <= tail_ns:
        raise LatencyAttributionInconclusive()
    return {"failed_a_gate_us_lower_bound": held_ns // 1000,
            "post_release_interval_us_upper_bound": (tail_ns + 999) // 1000,
            "request_wide_upstream_header_us": reported_ns // 1000}


def latency_boundary_checks():
    headers = Message()
    for name, value in zip(HEADER_NAMES, ("1005.000", "mock-b", smoke.MODEL, "true", "1")):
        headers[name] = value
    h = unique_response_headers(headers)
    times = (0, 10_000_000, 1_010_000_000, 1_012_000_000, 1_020_000_000)
    require(causal_latency_evidence(h, *times) == {
        "failed_a_gate_us_lower_bound": 1_000_000,
        "post_release_interval_us_upper_bound": 10_000,
        "request_wide_upstream_header_us": 1_005_000})
    bad = [(dict(h, **{HEADER_NAMES[0]: value}), times) for value in
           ("NaN", "inf", "-1.000", "1e3", "1000.0", "0001.000", "999999999.000", "0.001", "1020.002")]
    bad += [(dict(h, **{HEADER_NAMES[1]: "mock-a"}), times),
            (dict(h, **{HEADER_NAMES[4]: "0"}), times),
            (h, (0, 10_000_000, 1_010_000_000, 1_009_000_000, 1_020_000_000)),
            (h, (0, 10_000_000, 1_009_000_000, 1_012_000_000, 1_020_000_000))]
    for candidate, moments in bad:
        try:
            causal_latency_evidence(candidate, *moments)
        except ValueError as error:
            require(not isinstance(error, LatencyAttributionInconclusive))
        else:
            raise ValueError("invalid synthetic latency control accepted")
    try:
        causal_latency_evidence(h, *times[:-1], 2_100_000_000)
    except LatencyAttributionInconclusive:
        pass
    else:
        raise ValueError("ambiguous timing evidence accepted")
    headers[HEADER_NAMES[0].upper()] = "1005.000"
    missing = Message()
    for name in HEADER_NAMES[1:]:
        missing[name] = h[name]
    for invalid in (headers, missing):
        try:
            unique_response_headers(invalid)
        except ValueError:
            pass
        else:
            raise ValueError("invalid synthetic latency header set accepted")
    return len(bad) + 3


class FailureGate:
    """Only in opt-in synthetic run; no modification of the shared mock handler."""
    def __init__(self, a, b):
        self.entered, self.release = threading.Event(), threading.Event()
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.a_arrivals = self.a_count = self.b_count = 0
        self.entered_ns = self.released_ns = self.b_arrival_ns = None
        self.response = None
        gate = self

        class DelayedA(smoke.Handler):
            def do_POST(self):
                with gate.lock:
                    gate.a_arrivals += 1
                return super().do_POST()

            def send_raw(self, data, code=200, headers=None):
                if self.command == "POST" and code == 503:
                    with gate.lock:
                        gate.a_count += 1
                        first = gate.a_count == 1
                    if first:
                        gate.entered_ns = time.monotonic_ns()
                        gate.entered.set()
                        if not gate.release.wait(4):
                            return  # bounded abort; the witness cannot pass
                        gate.released_ns = time.monotonic_ns()
                return super().send_raw(data, code, headers)

        class ObservedB(smoke.Handler):
            def do_POST(self):
                with gate.lock:
                    gate.b_count += 1
                    if gate.b_count == 1:
                        gate.b_arrival_ns = time.monotonic_ns()
                return super().do_POST()

        # These are new, private mock servers, before the host starts.
        a.RequestHandlerClass, b.RequestHandlerClass = DelayedA, ObservedB
        self.a, self.b = a, b

    def require_counts(self, expected_b):
        with self.lock:
            require((self.a_arrivals, self.a_count, self.b_count) == (1, 1, expected_b))
        require((self.a.post_arrivals, self.b.post_arrivals) == (1, expected_b))

    def request(self, port, messages):
        def work():
            try:
                body = json.dumps({"model": "llmrouter-auto", "messages": messages, "stream": False}).encode()
                request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=body,
                    headers={"Content-Type": "application/json", "x-bf-vk": smoke.VK_FULL, "x-bf-session-id": SESSION})
                start = time.monotonic_ns()
                with smoke.OPEN_LOCAL.open(request, timeout=12) as response:
                    raw = response.read(MAX_BYTES + 1)
                    require(len(raw) <= MAX_BYTES)
                    headers = unique_response_headers(response.headers)
                    self.response = (response.status, raw.decode("utf-8", errors="strict"), headers,
                                     start, time.monotonic_ns())
            except urllib.error.HTTPError as error:
                error.close()
            except Exception:
                pass  # no raw response or exception text traverses thread boundary
            finally:
                self.done.set()

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        try:
            require(self.entered.wait(4) and not self.done.is_set())
            self.require_counts(0)
            require(not self.done.wait(HOLD_A_SECONDS))
            self.require_counts(0)
        finally:
            self.release.set()
            worker.join(timeout=13)
        require(not worker.is_alive() and self.response is not None)
        self.require_counts(1)
        status, body, headers, start, end = self.response
        proof = causal_latency_evidence(headers, start, self.entered_ns, self.released_ns, self.b_arrival_ns, end)
        return status, body, headers, proof


def scrape(port, headers):
    # Existing opener refuses redirects and ambient proxies; endpoint is literal loopback.
    request = urllib.request.Request(f"http://127.0.0.1:{port}/metrics", headers={
        "Accept": "text/plain; version=0.0.4", **headers})
    try:
        with smoke.OPEN_LOCAL.open(request, timeout=3) as response:
            return response.status, response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, b""


def bounded_bytes(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES)
    return raw


def authorized_scrape(port):
    status, raw = scrape(port, {"X-Bifrost-Setup-Token": SETUP})
    require(status == 200)
    return aggregate(raw)


def config_for(root, endpoint, plugin, a, b):
    # Deliberately separate from the default smoke path: only this disposable
    # configuration enables native telemetry and a synthetic setup credential.
    pricing = root / "pricing.json"
    pricing.write_text(json.dumps({smoke.MODEL: {"provider": "openai", "base_model": smoke.MODEL,
        "mode": "chat", "input_cost_per_token": 1e-6, "output_cost_per_token": 1e-6,
        "max_input_tokens": 8192, "max_output_tokens": 4096}}))
    params, mcp = root / "params.json", root / "mcp-library.json"
    params.write_text("{}"); mcp.write_text("[]")
    return {"version": 2, "client": {"disable_content_logging": True, "enable_logging": False,
                "enforce_auth_on_inference": True, "allow_direct_keys": False},
            "config_store": {"enabled": True, "type": "sqlite", "config": {"path": str(root / "config.db")}},
            "framework": {"pricing": {"pricing_url": pricing.as_uri(), "model_parameters_url": params.as_uri(),
                "mcp_library_url": mcp.as_uri(), "pricing_sync_interval": 86400}},
            "providers": {"mock-a": smoke.provider(a), "mock-b": smoke.provider(b)},
            "governance": {"auth_config": {"is_enabled": False},
                "virtual_keys": [smoke.vk(smoke.VK_FULL, "smoke-full", ["mock-a", "mock-b"])],
                "routing_rules": [{"id": "local-fallback", "name": "Mock fallback", "enabled": True,
                    "cel_expression": "provider == 'mock-a' && model == '" + smoke.MODEL + "'",
                    "targets": [{"provider": "mock-a", "model": smoke.MODEL, "weight": 1.0}],
                    "fallbacks": ["mock-b/" + smoke.MODEL], "scope": "global", "priority": 0}]},
            "plugins": [{"name": "telemetry", "enabled": True,
                         "config": {"metrics_enabled": True, "user_labels_enabled": False, "custom_labels": []}},
                        {"name": "semantic_cache", "enabled": False},
                        {"name": "llmrouter", "enabled": True, "path": str(plugin), "placement": "builtin", "order": 4,
                         "config": {"endpoint": endpoint, "token_env": "LLMROUTER_TOKEN",
                            "identity_key_env": "LLMROUTER_ID_KEY", "require_exact_pairs": True, "timeout_ms": 3000,
                            "deployments": [{"backend_id": "backend-" + suffix, "model_id": "fixture-chat",
                                "provider": "mock-" + suffix, "model": smoke.MODEL} for suffix in ("a", "b")]}}]}


def native_checks(port, trace, side, a, b, gate=None):
    # A legitimate synthetic operator setup-lock credential, separate from inference VKs.
    for headers, status in (({}, 401), ({"X-Bifrost-Setup-Token": "wrong-synthetic-token"}, 403),
                            ({"x-bf-vk": smoke.VK_FULL}, 401)):
        require(scrape(port, headers) == (status, b""))
    baseline, _ = authorized_scrape(port)
    require(not baseline and (side.post_arrivals, a.post_arrivals, b.post_arrivals) == (0, 0, 0))
    messages = [{"role": "system", "content": MARKER}, {"role": "user", "content": "fallback"}]
    if gate is None:
        status, body, headers = smoke.req(port, messages, session=SESSION, metadata=True)
    else:
        status, body, headers, timing = gate.request(port, messages)
    result = smoke.fixture_json(body)
    require(status == 200 and result["choices"][0]["message"]["content"] == "mock-b")
    require(headers.get("x-bifrost-routing-info-provider") == "mock-b"
            and headers.get("x-bifrost-routing-info-model") == smoke.MODEL
            and headers.get("x-bifrost-routing-info-is-fallback", "").lower() == "true")
    usage = tuple(result["usage"][k] for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
    require(all(type(x) is int for x in usage) and usage == (1, 1, 2))
    require((side.post_arrivals, a.post_arrivals, b.post_arrivals) == (1, 1, 1)
            and a.provider_statuses == [503] and b.provider_statuses == [200])
    require(len(side.calls) == len(side.forwarded_responses) == 1)
    code, cap, decision = side.forwarded_responses[0]
    require(code == 200 and "allowed_pairs_v1" in [c.strip() for c in (cap or "").split(",")]
            and decision.get("error") is None and (decision["model_id"], decision["backend_id"]) == ("fixture-chat", "backend-a"))
    tap = side.calls[0]
    require(tap["messages"] == messages and tap["constraints"]["allowed_pairs"] == [
        {"model_id": "fixture-chat", "backend_id": "backend-a"}, {"model_id": "fixture-chat", "backend_id": "backend-b"}])
    require(side.received_headers[0].get("authorization") == "Bearer " + smoke.TOKEN)
    for mock in (a, b):
        require(len(mock.calls) == 1 and mock.calls[0]["model"] == smoke.MODEL
                and mock.calls[0]["messages"] == messages
                and mock.received_headers[0].get("authorization") == "Bearer " + smoke.PROVIDER_KEYS[mock.kind])
    rows = smoke.decision_rows(trace)
    require(len(rows) == 1 and (rows[0]["model_id"], rows[0]["backend_id"]) == ("fixture-chat", "backend-a")
            and rows[0]["request_id"] == tap["request_id"] and re.fullmatch(r"[0-9a-f]{64}", tap["request_id"]))
    trace_before = bounded_bytes(trace)
    require(all(marker.encode() not in trace_before for marker in MARKERS))
    expected = {"a:0:hooks": 1, "a:0:error": 1, "a:0:retry_observations": 1, "a:0:retry_sum": 0,
                "a:0:upstream_duration_observations": 1, "b:1:hooks": 1, "b:1:success": 1,
                "b:1:input": 1, "b:1:output": 1, "b:1:retry_observations": 1, "b:1:retry_sum": 0,
                "b:1:upstream_duration_observations": 1}
    # The pinned native PostLLMHook updates metrics asynchronously. Wait for
    # the exact small cohort, not an indefinite collector or assumed flush.
    end = time.monotonic() + 8
    while time.monotonic() < end:
        actual, privacy = authorized_scrape(port)
        if actual == expected:
            break
        time.sleep(.1)
    require(actual == expected and all(privacy.values()))
    time.sleep(.2)
    require(authorized_scrape(port) == (actual, privacy))
    require((side.post_arrivals, a.post_arrivals, b.post_arrivals) == (1, 1, 1)
            and bounded_bytes(trace) == trace_before)
    report = {"authorized_scrape": 200, "management_denials": [401, 403, 401], "raw_mock_posts": [1, 1],
              "upstream_statuses": [503, 200], "planned_decisions": 1, "mock_usage": usage,
              "aggregates": actual, "synthetic_identifier_categories": privacy, "synthetic_markers_absent": True}
    if gate is not None:
        report["latency_attribution"] = timing
    return report, trace_before


def require_loopback_only():
    # Local witness refuses ordinary network environments; not a general OS sandbox.
    require(sys.platform.startswith("linux"))
    require([line.split(":")[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]] == ["lo"])
    require(all(line.split()[0] == "lo" for line in Path("/proc/net/route").read_text().splitlines()[1:]))
    ipv6_routes = Path("/proc/net/ipv6_route")
    if ipv6_routes.exists():
        require(all(line.split()[-1] == "lo" for line in ipv6_routes.read_text().splitlines() if line.strip()))


def run_native(binary, plugin, *, latency_attribution=False):
    with contextlib.ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="bifrost-telemetry-smoke-")))
        a, b = (stack.enter_context(smoke.mock(kind)) for kind in ("mock-a", "mock-b"))
        gate = FailureGate(a, b) if latency_attribution else None
        endpoint, trace = stack.enter_context(smoke.actual_cli(root))
        side = stack.enter_context(smoke.mock("sidecar", forward_endpoint=endpoint, capture_forwarded=True))
        config = config_for(root, smoke.url(side) + "/decide", plugin, a, b)
        (root / "config.json").write_text(json.dumps(config))
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0)); port = reserve.getsockname()[1]
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root), "TMPDIR": str(root),
               "BIFROST_SETUP_TOKEN": SETUP, "LLMROUTER_TOKEN": smoke.TOKEN,
               "LLMROUTER_ID_KEY": base64.b64encode(b"synthetic-test-only-identity-key").decode()}
        child = subprocess.Popen([str(binary), "-host", "127.0.0.1", "-port", str(port), "-app-dir", str(root)],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        try:
            end = time.monotonic() + 35
            while time.monotonic() < end:
                require(child.poll() is None)
                try:
                    with smoke.OPEN_LOCAL.open(f"http://127.0.0.1:{port}/health", timeout=1):
                        break
                except (OSError, TimeoutError):
                    time.sleep(.2)
            else:
                raise TimeoutError("synthetic native host startup timed out")
            report, trace_before = native_checks(port, trace, side, a, b, gate)
        finally:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill(); child.wait(timeout=5)
        require((side.post_arrivals, a.post_arrivals, b.post_arrivals) == (1, 1, 1)
                and bounded_bytes(trace) == trace_before)
        if gate is not None:
            gate.require_counts(1)
    return report


def main():
    if not __debug__:
        raise SystemExit("Run verification without Python optimization")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--latency-attribution", action="store_true",
                        help="also verify the causal failed-A delay in the winning-B response header (#122)")
    for component in ("bifrost", "plugin"):
        parser.add_argument("--" + component, type=Path)
        parser.add_argument("--" + component + "-sha256")
    args = parser.parse_args()
    controls = parser_checks()
    latency_controls = latency_boundary_checks() if args.latency_attribution else 0
    if args.self_test:
        if any((args.bifrost, args.plugin, args.bifrost_sha256, args.plugin_sha256)):
            parser.error("use only --self-test for offline verifier controls")
        print(f"bounded synthetic metric verifier: {controls} invalid controls refused: PASS")
        if latency_controls:
            print(f"causal latency attribution verifier: {latency_controls} invalid/ambiguous controls refused: PASS")
        return
    if not all((args.bifrost, args.plugin, args.bifrost_sha256, args.plugin_sha256)):
        parser.error("supply both ABI-matched pinned binaries and their independently recorded SHA-256 digests")
    require_loopback_only()
    binary, plugin = args.bifrost.resolve(), args.plugin.resolve()
    # A bounded total local run, including digest verification, in addition
    # to HTTP/startup/teardown deadlines.
    def timed_out(_number, _frame):
        raise TimeoutError("synthetic native telemetry witness timed out")
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(90)
    try:
        for path, pin in ((binary, args.bifrost_sha256), (plugin, args.plugin_sha256)):
            require(path.is_file() and 0 < path.stat().st_size <= 1 << 30)
            with path.open("rb") as stream:
                digest = hashlib.sha256()
                for block in iter(lambda: stream.read(MAX_BYTES), b""):
                    digest.update(block)
                require(re.fullmatch(r"[0-9a-f]{64}", pin) and digest.hexdigest() == pin)
        # Existing local mock helpers may print native diagnostics on error.
        # Suppress them for this management-plane fixture, even though synthetic.
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            report = run_native(binary, plugin, latency_attribution=args.latency_attribution)
    except LatencyAttributionInconclusive:
        raise SystemExit("synthetic latency attribution inconclusive: post-release interval too long to distinguish the header") from None
    except Exception as error:
        # Report only fixture line number, never exception text, values or raw logs.
        tb, line = error.__traceback__, 0
        while tb is not None:
            if tb.tb_frame.f_code.co_filename == __file__ and tb.tb_frame.f_code.co_name != "require":
                line = tb.tb_lineno
            tb = tb.tb_next
        raise SystemExit(f"synthetic native telemetry witness failed near fixture line {line}; no raw exposition emitted") from None
    finally:
        signal.alarm(0)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
