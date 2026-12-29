"""Pinned SDK negative controls for a possible Proxy routing-plugin adapter (issue #127).

Actual Router decisions over mock_response, not HTTP Proxy auth, upstream
execution or proof of a supported Proxy integration. A disposable child
keeps the SDK's process-global state out of the rest of the integration suite.
"""
import copy
import importlib.metadata
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

A = "openai/gpt-4o-mini"
B = "openai/gpt-4o"
GROUP = "llmrouter-proxy-fixture-virtual"
ID_A = "llmrouter-proxy-fixture-a"
ID_B = "llmrouter-proxy-fixture-b"
GLOBAL = "llmrouter-proxy-fixture-global"
TEAM_B = "llmrouter-proxy-fixture-team-b"
IDS = {ID_A, ID_B, GLOBAL, TEAM_B}
MAX_DIAGNOSTIC_BYTES = 65536


def deployment(provider_model, deployment_id, *, blocked=False, team=None):
    info = {"id": deployment_id, "blocked": blocked}
    if team is not None:
        info["team_id"] = team
    return {"model_name": GROUP, "litellm_params": {
        "model": provider_model, "api_key": "synthetic-only-key",
        "api_base": "http://127.0.0.1:9/v1", "mock_response": deployment_id,
    }, "model_info": info}


class Narrow:
    def __init__(self, chosen):
        self.chosen = chosen
        self.seen = []

    async def run(self, context):
        # This is a provider-string list, not authenticated exact pairs.
        self.seen.append(tuple(context.candidate_models))
        context.candidate_models = [self.chosen]
        return context


def worker_env(home):
    # No provider credentials, proxy, endpoint overrides or caller settings.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update({
        "HOME": str(home), "USERPROFILE": str(home), "TMPDIR": str(home),
        "TEMP": str(home), "TMP": str(home), "XDG_CACHE_HOME": str(home / "cache"),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PYTHONUTF8": "1",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LITELLM_OFFLINE_MODE": "True",
        "LITELLM_TELEMETRY_GROUPS": "", "LITELLM_LOG": "ERROR",
    })
    return env


def holders(module):
    if module is None:
        return set(), set()
    return ({id(r) for r in module.routers_holding_global_callbacks},
            {id(r) for r in module.live_check_owners})


@unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned requirements.txt for SDK tests")
class ProxyPluginBoundary(unittest.TestCase):
    def test_pinned_mock_boundary_in_disposable_process(self):
        parent_sdk = sys.modules.get("litellm")
        parent_costs = copy.deepcopy(parent_sdk.model_cost) if parent_sdk is not None else None
        parent_callbacks = sys.modules.get("litellm.router_utils.global_callback_holders")
        parent_holders = holders(parent_callbacks)
        parent_env = dict(os.environ)
        with tempfile.TemporaryDirectory(prefix="llmrouter-proxy-boundary-") as tmp:
            home = Path(tmp)
            with (home / "stdout").open("wb") as stdout, (home / "stderr").open("wb") as stderr:
                run = subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve()), "--probe"],
                                     env=worker_env(home), stdout=stdout, stderr=stderr, timeout=120,
                                     stdin=subprocess.DEVNULL, check=False)
            def bounded(name):
                with (home / name).open("rb") as stream:
                    data = stream.read(MAX_DIAGNOSTIC_BYTES + 1)
                self.assertLessEqual(len(data), MAX_DIAGNOSTIC_BYTES, "oversized mock diagnostic")
                return data.decode("utf-8", errors="replace")
            stdout, stderr = bounded("stdout"), bounded("stderr")
        self.assertEqual(run.returncode, 0, stderr[-4096:] + stdout[-4096:])
        self.assertEqual(json.loads(stdout.splitlines()[-1]),
                         {"cases": 3, "retired": 7, "network_calls": 0})
        # No import, provider cost-map mutation (including nested values),
        # callback registration or environment change escapes the child.
        self.assertIs(sys.modules.get("litellm"), parent_sdk)
        self.assertIs(sys.modules.get("litellm.router_utils.global_callback_holders"), parent_callbacks)
        self.assertTrue(dict(os.environ) == parent_env, "parent environment changed")
        if parent_sdk is not None:
            self.assertTrue(parent_sdk.model_cost == parent_costs, "parent cost map changed")
        for after, before in zip(holders(parent_callbacks), parent_holders):
            self.assertLessEqual(after, before, "new routing callback holder in parent")


    def test_pinned_exact_id_filter_order_in_disposable_process(self):
        # Keep this independent from the provider-string plugin proof; do not
        # import/register the SDK in the test-discovery process.
        parent_sdk = sys.modules.get("litellm")
        parent_env = dict(os.environ)
        with tempfile.TemporaryDirectory(prefix="llmrouter-exact-filter-") as tmp:
            home = Path(tmp)
            with (home / "result").open("wb") as output:
                run = subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve()),
                                      "--exact-filter-probe"], env=worker_env(home),
                                     stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                     timeout=120, check=False)
            with (home / "result").open("rb") as output:
                result = output.read(MAX_DIAGNOSTIC_BYTES + 1)
        # Do not print raw SDK diagnostics, even on fixture failure.
        self.assertTrue(len(result) <= MAX_DIAGNOSTIC_BYTES, "oversized mock diagnostic")
        self.assertEqual(run.returncode, 0, "pinned exact-ID mock witness failed (11–22: case ordinal + 10)")
        self.assertTrue(json.loads(result) == {"cases": 12, "retired": 12, "network_calls": 0},
                        "unexpected exact-ID mock evidence")
        self.assertIs(sys.modules.get("litellm"), parent_sdk)
        self.assertTrue(dict(os.environ) == parent_env, "parent environment changed")


    def test_pinned_complexity_tier_groups_in_disposable_process(self):
        # The complexity-tier plugin is a separate pre-routing mechanism,
        # not the general Router plugin or the deployment-ID callback.
        parent_sdk = sys.modules.get("litellm")
        parent_env = dict(os.environ)
        with tempfile.TemporaryDirectory(prefix="llmrouter-complexity-tier-") as tmp:
            home = Path(tmp)
            with (home / "result").open("wb") as output:
                run = subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve()),
                                      "--complexity-tier-probe"], env=worker_env(home),
                                     stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                     timeout=120, check=False)
            with (home / "result").open("rb") as output:
                result = output.read(MAX_DIAGNOSTIC_BYTES + 1)
        self.assertTrue(len(result) <= MAX_DIAGNOSTIC_BYTES, "oversized mock diagnostic")
        self.assertEqual(run.returncode, 0, "pinned complexity-tier witness failed (11–16: case ordinal + 10)")
        self.assertTrue(json.loads(result) == {"cases": 6, "retired": 6, "network_calls": 0},
                        "unexpected complexity-tier mock evidence")
        self.assertIs(sys.modules.get("litellm"), parent_sdk)
        self.assertTrue(dict(os.environ) == parent_env, "parent environment changed")


def run_worker():
    """Invoked only in the dedicated, sanitized child process."""
    if not __debug__:
        raise RuntimeError("verification must not be disabled")
    guard = AssertionError("mock-only witness must not connect to a network endpoint")
    with patch.object(socket.socket, "connect", side_effect=guard) as connect, \
         patch.object(socket.socket, "connect_ex", side_effect=guard) as connect_ex, \
         patch.object(socket, "getaddrinfo", side_effect=guard) as dns:
        # Guard the SDK import too; no SDK global objects are created in parent.
        import litellm
        from litellm.router_utils import global_callback_holders as callback_holders

        if importlib.metadata.version("litellm") != "1.115.1":
            raise RuntimeError("install the pinned SDK")
        retired = 0
        initial_holders = holders(callback_holders)
        if IDS.intersection(litellm.model_cost):
            raise RuntimeError("synthetic deployment ID collides with installed cost map")

        class Cases(unittest.IsolatedAsyncioTestCase):
            async def pick(self, entries, chosen, expected_pool, *, team=None):
                nonlocal retired
                plugin = Narrow(chosen)
                router = None
                try:
                    router = litellm.Router(
                        model_list=entries, plugins=[plugin], routing_strategy="simple-shuffle",
                        enable_pre_call_checks=True, num_retries=0, max_fallbacks=0,
                        cache_responses=False, fallbacks=[], default_fallbacks=[],
                        context_window_fallbacks=[], content_policy_fallbacks=[])
                    # Direct SDK metadata, not proof of HTTP Proxy authentication.
                    metadata = {} if team is None else {"user_api_key_team_id": team}
                    result = await router.acompletion(
                        model=GROUP, messages=[{"role": "user", "content": "synthetic request"}],
                        max_tokens=8, metadata=metadata)
                finally:
                    if router is not None:
                        router.retire()
                        retired += 1
                    # Only remove IDs owned by this fixture; provider rate
                    # entries changed internally by the SDK die with the child.
                    for fixture_id in IDS:
                        litellm.model_cost.pop(fixture_id, None)
                    self.assertFalse(IDS.intersection(litellm.model_cost))
                    for after, before in zip(holders(callback_holders), initial_holders):
                        self.assertLessEqual(after, before, "router retirement left a callback holder")
                    self.assertEqual(plugin.seen, [expected_pool])
                selected = result._hidden_params.get("model_id")
                self.assertEqual(result.choices[0].message.content, selected)
                return selected

            async def test_plugin_sees_blocked_candidate_before_native_denial(self):
                entries = [deployment(A, ID_A), deployment(B, ID_B, blocked=True)]
                self.assertEqual(await self.pick(entries, A, (A, B)), ID_A)
                with self.assertRaisesRegex(ValueError, "No deployments left after routing-plugin filtering"):
                    await self.pick(entries, B, (A, B))

            async def test_repeated_provider_string_cannot_resolve_exact_deployment(self):
                self.assertEqual(await self.pick(
                    [deployment(A, ID_A), deployment(A, ID_B, blocked=True)], A, (A, A)), ID_A)
                self.assertEqual(await self.pick(
                    [deployment(A, ID_A, blocked=True), deployment(A, ID_B)], A, (A, A)), ID_B)

            async def test_plugin_list_is_not_native_team_filtered(self):
                entries = [deployment(A, GLOBAL), deployment(B, TEAM_B, team="team-b")]
                self.assertEqual(await self.pick(entries, B, (A, B), team="team-b"), TEAM_B)
                self.assertEqual(await self.pick(entries, A, (A, B), team="team-a"), GLOBAL)
                with self.assertRaisesRegex(ValueError, "No deployments left after routing-plugin filtering"):
                    await self.pick(entries, B, (A, B), team="team-a")

        diagnostic = io.StringIO()
        result = unittest.TextTestRunner(stream=diagnostic, verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
        if not result.wasSuccessful():
            print(diagnostic.getvalue(), file=sys.stderr)
            return 2
        connect.assert_not_called()
        connect_ex.assert_not_called()
        dns.assert_not_called()
        print(json.dumps({"cases": result.testsRun, "retired": retired, "network_calls": 0}))
        return 0


def run_exact_filter_worker():
    """Actual pinned SDK callbacks over synthetic mock results, never Proxy auth."""
    import asyncio
    from contextlib import redirect_stdout, redirect_stderr

    if not __debug__:
        raise RuntimeError("verification must not be disabled")
    guard = AssertionError("mock-only witness must not connect to a network endpoint")
    with patch.object(socket.socket, "connect", side_effect=guard) as connect, \
         patch.object(socket.socket, "connect_ex", side_effect=guard) as connect_ex, \
         patch.object(socket, "getaddrinfo", side_effect=guard) as dns, \
         open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        # Deployment records can contain secrets. Only synthetic IDs are kept
        # for assertions; never print/serialize SDK records or error messages.
        import litellm
        from litellm.integrations.custom_logger import CustomLogger
        from litellm.router_utils import global_callback_holders as callback_holders
        from litellm.types.router import RouterErrors, RouterRateLimitError

        assert importlib.metadata.version("litellm") == "1.115.1"
        a, b, c = ID_A, ID_B, "llmrouter-proxy-fixture-other-group"
        ids = {a, b, c}
        assert not ids.intersection(litellm.model_cost)
        initial_holders = holders(callback_holders)
        retired = started = 0
        refused = "fixture selection outside current callback IDs"

        def entry(deployment_id, *, blocked=False, team=None, budget=False, other=False):
            row = deployment(A, deployment_id, blocked=blocked, team=team)
            if budget:
                row["litellm_params"].update(max_budget=1.0, budget_duration="1h")
            if other:
                row["model_name"] = GROUP + "-other"
            return row

        class Observe(CustomLogger):
            def __init__(self, stages, label, choose=None, *, inject=None, guard_current=False):
                super().__init__()
                self.stages, self.label = stages, label
                self.choose, self.inject, self.guard_current = choose, inject, guard_current

            async def async_filter_deployments(self, model, healthy_deployments, messages,
                                               request_kwargs=None, parent_otel_span=None):
                current = tuple(row["model_info"]["id"] for row in healthy_deployments)
                self.stages.append((self.label, current))
                if self.inject is not None:
                    # Adverse control only: a fabricated record from this
                    # fixture, not an adapter or reuse of real SDK records.
                    if self.guard_current and self.inject["model_info"]["id"] not in current:
                        raise ValueError(refused)
                    return [self.inject]
                if self.choose is None:
                    return healthy_deployments
                return [row for row in healthy_deployments if row["model_info"]["id"] == self.choose]

        async def run(entries, expected, selected, *, choose=a, team=None, cooldown=False,
                      budget=False, early_choose=None, inject=None, guard_current=False, denial=None):
            nonlocal retired, started
            started += 1
            stages = []
            early = Observe(stages, "early", early_choose)
            late = Observe(stages, "late", choose, inject=inject, guard_current=guard_current)
            previous = litellm.callbacks
            litellm.callbacks = [early]
            router = None
            try:
                router = litellm.Router(
                    model_list=entries, routing_strategy="simple-shuffle", enable_pre_call_checks=True,
                    num_retries=0, max_fallbacks=0, cache_responses=False,
                    fallbacks=[], default_fallbacks=[], context_window_fallbacks=[], content_policy_fallbacks=[])
                # Deliberate local ordering after Router construction. This
                # is NOT an authenticated Proxy configuration guarantee.
                litellm.callbacks.append(late)
                callbacks = [x for x in litellm.callbacks if isinstance(x, CustomLogger)]
                if budget:
                    limiter = router.router_budget_logger
                    assert limiter is not None and callbacks == [early, limiter, late]
                    key = f"deployment_spend:{b}:1h"
                    limiter.dual_cache.set_cache(key, 2.0, local_only=True, ttl=600)
                    assert limiter.dual_cache.get_cache(key, local_only=True) == 2.0
                else:
                    assert callbacks == [early, late]
                if cooldown:
                    router.health().cooldowns.add_deployment_to_cooldown(
                        b, Exception("synthetic cooldown"), 429, 60)
                metadata = {} if team is None else {"user_api_key_team_id": team}
                try:
                    result = await router.acompletion(model=GROUP,
                        messages=[{"role": "user", "content": "synthetic request"}], max_tokens=8, metadata=metadata)
                except RouterRateLimitError as error:
                    assert denial == "stage" and error.status_code == 429 and selected is None
                except ValueError as error:
                    assert type(error) is ValueError and selected is None
                    assert ((denial == "budget" and str(error).startswith(
                        RouterErrors.no_deployments_with_provider_budget_routing.value + ":"))
                        or (denial == "guard" and str(error) == refused))
                else:
                    assert denial is None and selected in ids
                    assert result._hidden_params.get("model_id") == selected
                    assert result.choices[0].message.content == selected
                assert stages == expected
            finally:
                if router is not None:
                    router.retire()
                    retired += 1
                litellm.callbacks = previous
                for deployment_id in ids:
                    litellm.model_cost.pop(deployment_id, None)
                for after, before in zip(holders(callback_holders), initial_holders):
                    assert after <= before

        both = [("early", (a, b)), ("late", (a, b))]
        only_a = [("early", (a,)), ("late", (a,))]
        budget_filtered = [("early", (a, b)), ("late", (a,))]

        async def cases():
            # Same provider string, distinct exact logical deployment IDs.
            await run([entry(a), entry(b)], both, b, choose=b)
            await run([entry(a), entry(b, blocked=True)], only_a, a)
            await run([entry(a), entry(b, blocked=True)], only_a, None,
                      inject=entry(b, blocked=True), denial="stage")
            await run([entry(a), entry(b, team="team-b")], only_a, a, team="team-a")
            await run([entry(a), entry(b, team="team-b")], both, b, team="team-b", choose=b)
            await run([entry(a), entry(b, team="team-b")], only_a, a)
            await run([entry(a), entry(b)], only_a, a, cooldown=True)
            await run([entry(a), entry(b, budget=True)], budget_filtered, a, budget=True)
            await run([entry(a), entry(b, budget=True)], [("early", (a, b))], None,
                      budget=True, early_choose=b, denial="budget")
            # Pinned limitation: the final stage intersects with its ORIGINAL
            # cohort; a trusted callback can reintroduce a removed member.
            await run([entry(a), entry(b, budget=True)], budget_filtered, b,
                      budget=True, inject=entry(b, budget=True))
            # A safe adapter must never expand its CURRENT input cohort.
            await run([entry(a), entry(b, budget=True)], budget_filtered, None,
                      budget=True, inject=entry(b, budget=True), guard_current=True, denial="guard")
            await run([entry(a), entry(b), entry(c, other=True)], both, None,
                      inject=entry(c, other=True), denial="stage")

        try:
            asyncio.run(cases())
            assert started == retired == 12 and not ids.intersection(litellm.model_cost)
            assert not (connect.call_count or connect_ex.call_count or dns.call_count)
        except Exception:
            # Only exit status leaves this child on failure, not the SDK's
            # raw data, exception string or captured diagnostic output. A
            # numeric case ordinal still lets maintainers locate the failure.
            return 10 + started
    print(json.dumps({"cases": started, "retired": retired, "network_calls": 0}))
    return 0


def run_complexity_tier_worker():
    """Actual pinned SDK tier selection over mock responses, not Proxy auth."""
    import asyncio
    from contextlib import redirect_stdout, redirect_stderr

    if not __debug__:
        raise RuntimeError("verification must not be disabled")
    guard = AssertionError("mock-only witness must not connect to a network endpoint")
    with patch.object(socket.socket, "connect", side_effect=guard) as connect, \
         patch.object(socket.socket, "connect_ex", side_effect=guard) as connect_ex, \
         patch.object(socket, "getaddrinfo", side_effect=guard) as dns, \
         patch.object(socket.socket, "sendto", side_effect=guard) as sendto, \
         open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        import litellm
        from litellm.router_utils import global_callback_holders as callback_holders

        assert importlib.metadata.version("litellm") == "1.115.1"
        marker = GROUP + "-complexity-marker"
        tier_group = GROUP + "-complexity-tier"
        other_group = GROUP + "-complexity-explicit"
        a, b, c, marker_id = (ID_A + "-tier", ID_B + "-tier", ID_A + "-explicit",
                              ID_A + "-marker")
        ids = {a, b, c, marker_id}
        assert not ids.intersection(litellm.model_cost)
        initial_holders = holders(callback_holders)
        started = retired = 0
        empty_error = "No candidate models left for tier SIMPLE after routing-plugin filtering"
        guard_error = "fixture refuses a model outside the current tier"

        def entry(group, deployment_id, blocked=False):
            # Same fictional provider model, exact distinct deployment IDs;
            # the provider never receives a request because mock_response is set.
            row = deployment(A, deployment_id, blocked=blocked)
            row["model_name"] = group
            row["litellm_params"]["max_retries"] = 0
            return row

        async def run(mode, expected_id, *, blocked_a=False, explicit=False, denial=None):
            nonlocal started, retired
            started += 1
            # LiteLLM can copy its plugin configuration. Keep only synthetic
            # group names in this case-local closure, not an instance field.
            seen = []

            class TierPlugin:
                async def run(self, context):
                    allowed = tuple(context.candidate_models)
                    seen.append(allowed)
                    if mode == "empty":
                        context.candidate_models = []
                    elif mode in ("inject-other", "guard-other"):
                        if mode == "guard-other" and other_group not in allowed:
                            raise ValueError(guard_error)
                        # Deliberately adverse trusted fixture control. An
                        # adapter must never expand the given current pool.
                        context.candidate_models = [other_group]
                    return context

            config = {
                "tiers": {name: tier_group for name in ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")},
                "default_model": other_group, "plugins": [TierPlugin()],
                "classifier_type": "heuristic", "adaptive": False,
                "enable_context_window_escalation": False, "max_tokens_from_tier_model": False,
                "context_compaction": False, "cache_aware_routing": False, "session_affinity": False,
            }
            models = [
                {"model_name": marker, "litellm_params": {
                    "model": "auto_router/complexity_router", "complexity_router_config": config},
                 "model_info": {"id": marker_id}},
                entry(tier_group, a, blocked=blocked_a),
                entry(tier_group, b, blocked=not blocked_a),
                entry(other_group, c),
            ]
            previous = litellm.callbacks
            litellm.callbacks = []
            router = None
            try:
                router = litellm.Router(
                    model_list=models, routing_strategy="simple-shuffle", enable_pre_call_checks=True,
                    num_retries=0, max_fallbacks=0, cache_responses=False, fallbacks=[],
                    default_fallbacks=[], context_window_fallbacks=[], content_policy_fallbacks=[])
                try:
                    result = await router.acompletion(
                        model=other_group if explicit else marker,
                        messages=[{"role": "user", "content": "hello"}], max_tokens=4)
                except ValueError as error:
                    assert type(error) is ValueError and expected_id is None
                    assert denial in (empty_error, guard_error) and str(error) == denial
                else:
                    assert denial is None and expected_id in ids
                    assert result._hidden_params.get("model_id") == expected_id
                    assert result.choices[0].message.content == expected_id
                assert seen == ([] if explicit else [(tier_group,)])
            finally:
                if router is not None:
                    router.retire()
                    retired += 1
                litellm.callbacks = previous
                for deployment_id in ids:
                    litellm.model_cost.pop(deployment_id, None)
                for after, before in zip(holders(callback_holders), initial_holders):
                    assert after <= before

        async def cases():
            # Same configured tier group given to the plugin, but opposite
            # native deployment blocks result in different exact mock IDs.
            await run("preserve", a)
            await run("preserve", b, blocked_a=True)
            # Even with an explicit default_model, empty plugin output is a
            # refusal rather than a request to route elsewhere.
            await run("empty", None, denial=empty_error)
            # The pin trusts the plugin-returned group names, not just those
            # it was given. This is trusted callback behavior, not an attack
            # by an external client or evidence of an auth bypass.
            await run("inject-other", c)
            await run("guard-other", None, denial=guard_error)
            # An ordinary explicitly named group bypasses this marker's
            # plugin, even when that plugin would have refused an expansion.
            await run("guard-other", c, explicit=True)

        try:
            asyncio.run(cases())
            assert started == retired == 6 and not ids.intersection(litellm.model_cost)
            assert not (connect.call_count or connect_ex.call_count or dns.call_count or sendto.call_count)
        except Exception:
            # Only a numeric case ordinal leaves the sanitized child, no SDK
            # records/credentials/messages or raw exception text.
            return 10 + started
    print(json.dumps({"cases": started, "retired": retired, "network_calls": 0}))
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        raise SystemExit(run_worker())
    if sys.argv[1:] == ["--exact-filter-probe"]:
        raise SystemExit(run_exact_filter_worker())
    if sys.argv[1:] == ["--complexity-tier-probe"]:
        raise SystemExit(run_complexity_tier_worker())
    raise SystemExit("Run this fixture via unittest discovery")
