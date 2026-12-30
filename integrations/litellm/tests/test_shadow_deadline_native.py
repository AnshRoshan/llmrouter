"""Optional pinned SDK wire/child-deadline witness, NOT a deployed shadow plugin."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, redirect_stdout, redirect_stderr, suppress
from copy import deepcopy
import importlib.metadata
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
GROUP = "synthetic-shadow-native-wire"
IDS = ("synthetic-shadow-wire-a", "synthetic-shadow-wire-b", "synthetic-shadow-wire-foreign")
MAX_RESULT_BYTES = 4096
ENTERED = b"entered-detached-scorer\n"
CHILD_RESULT = {"recommendation": "B", "candidates": 2, "child_state_unchanged": True, "network_calls": 0}


def local_sources():
    # The exact checkout, not any previously installed package or PYTHONPATH.
    sys.path[:0] = [str(ROOT / "llmrouter/src"), str(ROOT / "llmrouter/tests"), str(Path(__file__).resolve().parent)]


def make_core():
    from llmrouter import IdentityConfig, Router, Usage
    from llmrouter.fleet_config import parse_fleet
    from test_shadow_rollout_fixture import F, MODEL, req, sampled

    identity = IdentityConfig("canonical-v2", "synthetic-pool-a")
    a, b = (MODEL, "a-native"), (MODEL, "a-candidate")
    grant = frozenset((a, b))
    require_sampled = sampled("tenant-a", "shared-session", 5000)
    assert require_sampled
    engine = Router(*parse_fleet(F["fleet"]), identity=identity)
    # Invented observations through actual SDK paths, including live state that
    # plain take_snapshot doesn't capture. No real model ever saw these data.
    with patch("time.monotonic", return_value=100.0), patch("time.time", return_value=1_000_000.0):
        seed = req(identity, "tenant-a", "seed-session", {a}, "invented seed")
        d = engine.decide(seed)
        engine.note_decision(seed, d)
        engine.note_usage(seed, Usage(input_tokens=100, output_tokens=20, billable_counters_known=True))
        unknown = req(identity, "tenant-a", "unpriced-seed", {a}, "invented unknown")
        engine.note_usage(unknown, Usage(billable_counters_known=False))
        engine.report_feedback(seed.session_id, misrouted=False, request=seed, decision=d)
        engine.backends.health(b[1]).record_success(20.0, now=100.0)
    request = req(identity, "tenant-a", "shared-session", grant, "first")
    return engine, request, grant, a, b, ("synthetic-foreign", a[1])


def live_state(engine):
    from test_shadow_rollout_fixture import snapshot
    # Never patch the running SDK event loop's clock around an await.
    with patch("time.monotonic", return_value=100.0), patch("time.time", return_value=1_000_000.0):
        saved, health = snapshot(engine)
        return (saved, health, deepcopy(engine._last_decision), deepcopy(engine._feedback_context),
                engine._live_cost.snapshot(), deepcopy(tuple(engine._feedback)))


def assert_seeded(before):
    assert before[0]["sessions"] and before[1]["a-candidate"]["successes"] == 1
    assert before[2] is not None and before[3] is not None and len(before[5]) == 1
    assert (before[4]["usage_rows"], before[4]["priced_rows"], before[4]["unpriced_rows"]) == (2, 1, 1)


def preview_child():
    """A genuine scorer entered at a deterministic pipe gate; never dispatch."""
    local_sources()
    guard = AssertionError("pure preview must not make a network call")
    with patch.object(socket.socket, "connect", side_effect=guard) as conn, \
         patch.object(socket.socket, "connect_ex", side_effect=guard) as ex, \
         patch.object(socket, "getaddrinfo", side_effect=guard) as dns:
        engine, request, grant, _, b, _ = make_core()
        before = live_state(engine)
        assert_seeded(before)
        original = engine.engine.estimate_prefix_tokens
        entered = False

        def gate(req):
            nonlocal entered
            if not entered:
                entered = True
                print(ENTERED.decode().strip(), flush=True)
                # No sleeps or manufactured timeout exceptions. The test
                # parent owns this single-byte release; withheld = blocked.
                if sys.stdin.buffer.read(1) != b"G":
                    raise RuntimeError("synthetic preview gate closed")
            return original(req)

        with patch.object(engine.engine, "estimate_prefix_tokens", side_effect=gate):
            d = engine.engine.decide_detached(request, None, now=100.0)
        assert entered and {(c.model_id, c.backend_id) for c in d.candidates} == grant
        assert (d.model_id, d.backend_id) == b and not d.reused_session
        assert live_state(engine) == before
        conn.assert_not_called(); ex.assert_not_called(); dns.assert_not_called()
    print(json.dumps(CHILD_RESULT), flush=True)


def guard_literal_loopback(stack):
    """Extra Python guard, not an OS or native-dependency sandbox."""
    refused = []
    lookup, connect, connect_ex = socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex

    def check(host):
        try:
            allowed = ipaddress.ip_address(host).is_loopback
        except (ValueError, TypeError):
            allowed = False
        if not allowed:
            refused.append(True)
            raise OSError("synthetic fixture requires literal loopback")

    def addresses(host, *args, **kwargs):
        check(host)
        return lookup(host, *args, **kwargs)

    def guarded(method):
        def invoke(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check(address[0])
            return method(sock, address)
        return invoke

    stack.enter_context(patch.object(socket, "getaddrinfo", addresses))
    stack.enter_context(patch.object(socket.socket, "connect", guarded(connect)))
    stack.enter_context(patch.object(socket.socket, "connect_ex", guarded(connect_ex)))
    return refused


def select_fixture_grant(group, grant, fixed_grant, inventory):
    # An independently supplied STATIC SYNTHETIC host scope, not an auth
    # algorithm. SDK plugins do not establish an authenticated candidate set.
    if group != GROUP or not grant or grant != fixed_grant:
        return None
    entries = [entry for pair, entry in inventory if pair in grant]
    assert {pair for pair, _ in inventory if pair in grant} == grant
    assert [entry["model_info"]["id"] for entry in entries] == list(IDS[:2])
    return entries


async def reap(child):
    if child is None:
        return
    if child.returncode is None:
        with suppress(ProcessLookupError):
            child.kill()
        await asyncio.wait_for(child.wait(), 5)
    if child.stdin is not None and not child.stdin.is_closing():
        child.stdin.close()
    assert child.returncode is not None


async def run_native_probe():
    local_sources()
    from test_proxy_plugin_boundary import holders, worker_env
    from local_mock import LocalProvider, MOCK_KEY

    with ExitStack() as stack:
        refused = guard_literal_loopback(stack)
        import httpx
        import litellm
        from litellm.router_utils import global_callback_holders as callback_holders
        from litellm.types.router import RouterRateLimitError
        assert importlib.metadata.version("litellm") == "1.115.1"
        initial = holders(callback_holders)
        assert not set(IDS).intersection(litellm.model_cost)
        engine, request, grant, a, b, foreign = make_core()
        before = live_state(engine)
        assert_seeded(before)
        messages = [{"role": m.role, "content": m.content} for m in request.messages]
        rows = []
        previous_client = litellm.aclient_session
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5,
                                     transport=httpx.AsyncHTTPTransport(trust_env=False, retries=0)) as client:
            litellm.aclient_session = client
            try:
                for mode in ("completed", "deadline", "killed", "both-blocked", "wrong-group", "empty-grant", "foreign-grant"):
                    arrived = threading.Event()

                    def hook(_prefix, _prefix_tokens, total):
                        # Only a real authorized mock HTTP arrival sets this.
                        arrived.set()
                        return {"input_tokens": total, "cache_read_tokens": 0, "cache_write_tokens": 0,
                                "cache_write_1h_tokens": 0}

                    with LocalProvider(a[1], usage_hook=hook) as pa, LocalProvider(b[1]) as pb, LocalProvider("foreign") as pc:
                        def deployment(provider, model, deployment_id, blocked):
                            return {"model_name": GROUP, "litellm_params": {"model": model, "api_key": MOCK_KEY,
                                "api_base": provider.api_base, "max_retries": 0},
                                "model_info": {"id": deployment_id, "blocked": blocked}}

                        inventory = [(a, deployment(pa, "openai/gpt-4o-mini", IDS[0], mode == "both-blocked")),
                                     (b, deployment(pb, "openai/gpt-4o", IDS[1], True)),
                                     (foreign, deployment(pc, "openai/gpt-4.1-mini", IDS[2], False))]
                        requested_group = GROUP + "-other" if mode == "wrong-group" else GROUP
                        requested_grant = (frozenset() if mode == "empty-grant" else
                                           grant | {foreign} if mode == "foreign-grant" else grant)
                        entries = select_fixture_grant(requested_group, requested_grant, grant, inventory)
                        child = native = native_task = None
                        proposed, entered, deadline, native_during_gate, denial = [], False, False, False, None
                        actual = None
                        try:
                            if entries is None:
                                # No native SDK Router and no preview child on failed scope preflight.
                                assert mode in ("wrong-group", "empty-grant", "foreign-grant")
                                denial = "fixture-preflight"
                            else:
                                native = litellm.Router(model_list=entries, routing_strategy="simple-shuffle",
                                    enable_pre_call_checks=True, num_retries=0, max_fallbacks=0, cache_responses=False,
                                    fallbacks=[], default_fallbacks=[], context_window_fallbacks=[], content_policy_fallbacks=[])
                                if mode != "killed":
                                    child = await asyncio.create_subprocess_exec(sys.executable, "-IB", str(Path(__file__).resolve()),
                                        "--preview-child", env=worker_env(Path(os.environ["HOME"])),
                                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                        stderr=asyncio.subprocess.DEVNULL, limit=MAX_RESULT_BYTES)
                                    assert await asyncio.wait_for(child.stdout.readline(), 10) == ENTERED
                                    entered = True
                                # One native call, independent of preview completion/selection.
                                native_task = asyncio.create_task(native.acompletion(model=GROUP, messages=messages,
                                                                                     max_tokens=8, stream=False))
                                if mode in ("completed", "both-blocked"):
                                    if mode == "completed":
                                        assert await asyncio.wait_for(asyncio.to_thread(arrived.wait, 8), 9)
                                        assert child.returncode is None
                                        native_during_gate = True
                                    child.stdin.write(b"G")
                                    await child.stdin.drain()
                                    child.stdin.close()
                                    answer = await asyncio.wait_for(child.stdout.readline(), 5)
                                    assert json.loads(answer) == CHILD_RESULT
                                    assert await asyncio.wait_for(child.wait(), 5) == 0
                                    assert await asyncio.wait_for(child.stdout.read(MAX_RESULT_BYTES), 2) == b""
                                    proposed.append("B")
                                elif mode == "deadline":
                                    # A real wait deadline after the scorer entered its fixture gate.
                                    # The child cannot complete; never cancel the independent native task.
                                    try:
                                        await asyncio.wait_for(child.wait(), .1)
                                    except asyncio.TimeoutError:
                                        deadline = True
                                    else:
                                        raise AssertionError("unreleased synthetic scorer unexpectedly completed")
                                    assert child.returncode is None
                                    await reap(child)
                                    assert child.returncode == -signal.SIGKILL if os.name == "posix" else child.returncode != 0
                                    # Discard any result beyond the bound; none may have survived this gate.
                                    assert await asyncio.wait_for(child.stdout.read(MAX_RESULT_BYTES), 2) == b""
                                try:
                                    result = await asyncio.wait_for(native_task, 15)
                                except RouterRateLimitError as error:
                                    assert mode == "both-blocked" and error.status_code == 429
                                    denial = "native-filter"
                                else:
                                    assert mode != "both-blocked"
                                    assert result._hidden_params.get("model_id") == IDS[0]
                                    assert result.choices[0].message.role == "assistant"
                                    assert result.choices[0].message.content == "fixture response from a-native"
                                    actual = "A"
                        finally:
                            await reap(child)
                            if native_task is not None and not native_task.done():
                                native_task.cancel()
                                with suppress(asyncio.CancelledError):
                                    await asyncio.wait_for(native_task, 5)
                            if native is not None:
                                native.retire()
                            for deployment_id in IDS:
                                litellm.model_cost.pop(deployment_id, None)
                            for after, earlier in zip(holders(callback_holders), initial):
                                assert after <= earlier
                        assert live_state(engine) == before and litellm.aclient_session is client
                    # Every wire arrival counts, including malformed/unauthorized POSTs.
                    # Check again after all local mock servers have shut down.
                    expected = (1, 0, 0) if actual == "A" else (0, 0, 0)
                    assert (pa.arrivals, pb.arrivals, pc.arrivals) == expected
                    if actual == "A":
                        assert len(pa.calls) == 1 and pa.calls[0]["status"] == 200 and not pa.calls[0]["stream"]
                        assert pa.calls[0]["model"] == "gpt-4o-mini"
                    else:
                        assert pa.calls == []
                    assert pb.calls == pc.calls == []
                    assert live_state(engine) == before
                    rows.append({"mode": mode, "native": actual, "denial": denial, "raw_posts": list(expected),
                        "scorer_entered": entered, "deadline_expired": deadline,
                        "native_during_preview_gate": native_during_gate, "recommendations": proposed,
                        "child_reaped": child is None or child.returncode is not None, "parent_unchanged": True})
            finally:
                litellm.aclient_session = previous_client
        assert not refused and live_state(engine) == before
    return rows


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned requirements.txt for SDK tests")
class ShadowDeadlineNative(unittest.TestCase):
    def test_pinned_real_local_dispatch_with_bounded_preview_child(self):
        from test_proxy_plugin_boundary import holders, worker_env
        parent_sdk = sys.modules.get("litellm")
        parent_callbacks = sys.modules.get("litellm.router_utils.global_callback_holders")
        parent_costs = deepcopy(parent_sdk.model_cost) if parent_sdk is not None else None
        parent_holders, parent_env = holders(parent_callbacks), dict(os.environ)
        with tempfile.TemporaryDirectory(prefix="llmrouter-shadow-wire-") as tmp:
            home = Path(tmp)
            with (home / "result").open("wb") as stdout:
                # A final outer bound around the disposable SDK process and all
                # preview children. On POSIX kill only the fixture process group.
                proc = subprocess.Popen([sys.executable, "-IB", str(Path(__file__).resolve()), "--native-probe"],
                    env=worker_env(home), stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.DEVNULL,
                    start_new_session=(os.name == "posix"))
                try:
                    code = proc.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        if os.name == "posix":
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                    proc.wait(timeout=5)
                    self.fail("synthetic native deadline witness exceeded its outer bound")
            with (home / "result").open("rb") as stream:
                data = stream.read(MAX_RESULT_BYTES + 1)
        self.assertLessEqual(len(data), MAX_RESULT_BYTES)
        if code != 0:
            try:
                failed = json.loads(data).get("fixture_failure_line")
            except (ValueError, AttributeError, TypeError):
                failed = 0
            self.fail(f"synthetic native deadline witness failed near fixture line {failed if type(failed) is int else 0}")
        evidence = json.loads(data)
        expected = []
        for mode in ("completed", "deadline", "killed", "both-blocked", "wrong-group", "empty-grant", "foreign-grant"):
            actual = "A" if mode in ("completed", "deadline", "killed") else None
            expected.append({"mode": mode, "native": actual, "denial": None if actual else
                "native-filter" if mode == "both-blocked" else "fixture-preflight", "raw_posts": [int(actual == "A"), 0, 0],
                "scorer_entered": mode in ("completed", "deadline", "both-blocked"), "deadline_expired": mode == "deadline",
                "native_during_preview_gate": mode == "completed", "recommendations": ["B"] if mode in ("completed", "both-blocked") else [],
                "child_reaped": True, "parent_unchanged": True})
        self.assertEqual(evidence, expected)  # only fixed synthetic labels/counts
        self.assertIs(sys.modules.get("litellm"), parent_sdk)
        self.assertIs(sys.modules.get("litellm.router_utils.global_callback_holders"), parent_callbacks)
        self.assertTrue(dict(os.environ) == parent_env)
        if parent_sdk is not None:
            self.assertTrue(parent_sdk.model_cost == parent_costs)
        for after, earlier in zip(holders(parent_callbacks), parent_holders):
            self.assertLessEqual(after, earlier)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("verification must not be disabled")
    if sys.argv[1:] == ["--preview-child"]:
        try:
            preview_child()
        except Exception:
            raise SystemExit(2) from None
    elif sys.argv[1:] == ["--native-probe"]:
        # Do not emit SDK diagnostic strings, models, provider data or keys on failure.
        try:
            with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
                evidence = asyncio.run(asyncio.wait_for(run_native_probe(), 105))
        except Exception as error:
            tb, line = error.__traceback__, 0
            while tb is not None:
                if tb.tb_frame.f_code.co_filename == __file__:
                    line = tb.tb_lineno
                tb = tb.tb_next
            print(json.dumps({"fixture_failure_line": line}))
            raise SystemExit(2) from None
        print(json.dumps(evidence, sort_keys=True))
    else:
        raise SystemExit("run this fixture via unittest discovery")
