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


if __name__ == "__main__":
    if sys.argv[1:] != ["--probe"]:
        raise SystemExit("Run this fixture via unittest discovery")
    raise SystemExit(run_worker())
