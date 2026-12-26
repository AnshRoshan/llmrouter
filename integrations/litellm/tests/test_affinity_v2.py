"""Affinity v2 SDK contract unit tests. Actual CLI smoke is separate."""
from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace

import httpx

from test_bridge import A, B, KEY, response
from bridge import (AFFINITY_CAPABILITIES, OUTCOME_CAPABILITIES, AuthorizationScope,
                    Route, RoutingDenied, RoutingUnavailable, SidecarClient, _Call,
                    _DecidePlugin, _opaque, _json_body)


class AffinityClientContract(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.caps = sorted(AFFINITY_CAPABILITIES)
        self.proof = ",".join(self.caps)
        self.calls = []
        self.plan_overrides = {}
        self.final = {
            "replayed": False, "status": "bootstrapped", "turn_recorded": True,
            "session_created": True, "learning_status": "applied", "learning_applied": True,
        }
        self.attempt = {"replayed": False, "learning_applied": False}

    async def respond(self, request):
        path = request.url.path
        payload = json.loads(request.content) if request.content else None
        self.calls.append((path, payload))
        self.assertEqual(request.headers.get("authorization"), "Bearer opaque-fixture-token")
        if path == "/healthz":
            return response({"ok": True, "capabilities": self.caps})
        headers = {"X-LLMRouter-Capabilities": self.proof}
        if path == "/decide/v2/affinity":
            return response({"request_id": payload["request_id"],
                             "decision_id": "opaque-operator-decision",
                             "model_id": A.model_id, "backend_id": A.backend_id,
                             "session_learning": True, "learning_applied": False,
                             "reused_session": False, **self.plan_overrides}, headers=headers)
        if path == "/feedback/v2/affinity":
            return response(self.attempt, headers=headers)
        if path == "/feedback/v2/affinity/final":
            return response(self.final, headers=headers)
        self.fail(f"Unexpected mode path {path}")

    def client(self):
        return SidecarClient("http://127.0.0.1:8787/decide", "opaque-fixture-token",
                             transport=httpx.MockTransport(self.respond))

    async def test_dedicated_capability_no_automatic_downgrade(self):
        client = await self.client().with_affinity_v2()
        self.assertFalse(client._outcomes_verified)
        self.assertTrue(client._affinity_verified)
        self.assertTrue(client._exact_pairs_verified)
        self.assertFalse(self.calls[0][1])
        for operation in (client.decide({}), client.with_outcomes_v2(), client.with_exact_pairs(),
                          client._plan_v2({}), client._receipt_v2("/feedback/v2", b"{}")):
            with self.assertRaises(RoutingDenied):
                await operation
        self.caps = sorted(OUTCOME_CAPABILITIES)
        with self.assertRaises(RoutingUnavailable):
            await self.client().with_affinity_v2()
        self.caps = sorted(AFFINITY_CAPABILITIES | OUTCOME_CAPABILITIES)
        with self.assertRaises(RoutingUnavailable):
            await self.client().with_affinity_v2()
        with self.assertRaises(ValueError):
            await SidecarClient("http://127.0.0.1:8787/decide").with_affinity_v2()
        with self.assertRaises(ValueError):
            await SidecarClient("https://remote.invalid/decide", "opaque-fixture-token",
                                transport=httpx.MockTransport(self.respond)).with_affinity_v2()
        self.assertEqual([c[0] for c in self.calls], ["/healthz"] * 3)

    async def test_exact_pair_and_opaque_session_only(self):
        client = await self.client().with_affinity_v2()
        plugin = _DecidePlugin(client, [A, B])
        scope = AuthorizationScope("raw-private-tenant", frozenset([A.pair]), "raw-private-session")
        ref = _opaque(KEY, "session", scope.tenant_id, "stable", scope.session_id)
        for override in ({}, {"model_id": B.model_id, "backend_id": B.backend_id}):
            self.plan_overrides = override
            call = _Call(scope, (("developer", "synthetic development instruction"), ("user", "text")),
                         ref, "private-client", "opaque-request", outcome_mode=True, affinity_mode=True)
            token = plugin._call.set(call)
            context = SimpleNamespace(candidate_models=[A.deployment_model, B.deployment_model])
            try:
                if override:
                    with self.assertRaises(RoutingDenied):
                        await plugin.run(context)
                    self.assertIsNone(call.plan)
                else:
                    narrowed = await plugin.run(context)
                    self.assertEqual(narrowed.candidate_models, [A.deployment_model])
                    self.assertEqual(call.plan.pair, A.pair)
                    with self.assertRaises(RoutingDenied):
                        await plugin.run(context)
            finally:
                plugin._call.reset(token)
        for path, body in self.calls[1:]:
            self.assertEqual(path, "/decide/v2/affinity")
            self.assertEqual(body["session_ref"], ref)
            self.assertEqual(body["constraints"]["allowed_pairs"],
                             [{"model_id": A.model_id, "backend_id": A.backend_id}])
            self.assertEqual(body["messages"][0]["role"], "developer")
            self.assertEqual(set(body), {"messages", "request_id", "constraints", "session_ref"})
            self.assertNotIn("raw-private-tenant", json.dumps(body))
            self.assertNotIn("raw-private-session", json.dumps(body))
        self.assertEqual(len(self.calls), 3)

    async def test_same_response_mode_and_strict_plan_shape(self):
        client = await self.client().with_affinity_v2()
        payload = {"request_id": "opaque-request"}
        for proof in ("canonical_identity_v2,allowed_pairs_v1", self.proof + ",outcomes_v2",
                      self.proof.replace("authoritative_affinity_v2", "authoritative_affinity_v20")):
            self.proof, before = proof, self.proof
            with self.assertRaises(RoutingUnavailable):
                await client._plan_affinity(payload)
            self.proof = before
        for override in ({"session_learning": False}, {"learning_applied": True},
                         {"reused_session": 1}, {"sticky_key": "unexpected-private"},
                         {"session_key": "unexpected-private"}, {"request_id": "wrong"},
                         {"decision_id": "unsafe\nidentifier"}):
            self.plan_overrides = override
            with self.assertRaises(RoutingUnavailable):
                await client._plan_affinity(payload)
        self.plan_overrides = {"reused_session": True}
        self.assertTrue((await client._plan_affinity(payload)).reused_session)

    async def test_typed_final_receipts_never_confuse_replay_and_learning(self):
        client = await self.client().with_affinity_v2()
        body = _json_body({"outcome": "succeeded"})
        good = self.final.copy()
        self.assertEqual(await client._receipt_affinity("/feedback/v2/affinity/final", body), good)
        for wrong in ({"replayed": True}, {"turn_recorded": False}, {"session_created": False},
                      {"learning_applied": False}, {"learning_status": "not_applied"},
                      {"status": "fabricated"}, {"raw_prompt": "unexpected"}):
            self.final = {**good, **wrong}
            with self.assertRaises(RoutingUnavailable):
                await client._receipt_affinity("/feedback/v2/affinity/final", body)
        self.final = {"replayed": True, "status": "replayed", "turn_recorded": False,
                      "session_created": False, "learning_status": "not_applied",
                      "learning_applied": False}
        self.assertFalse((await client._receipt_affinity(
            "/feedback/v2/affinity/final", body))["learning_applied"])
        self.final = good
        with self.assertRaises(RoutingUnavailable):
            await client._receipt_affinity("/feedback/v2/affinity/final",
                                            _json_body({"outcome": "failed"}))
        self.attempt = {"replayed": False, "learning_applied": True}
        with self.assertRaises(RoutingUnavailable):
            await client._receipt_affinity("/feedback/v2/affinity", b"{}")
        self.attempt["learning_applied"] = False
        self.assertFalse((await client._receipt_affinity("/feedback/v2/affinity", b"{}"))["learning_applied"])


if __name__ == "__main__":
    unittest.main()
