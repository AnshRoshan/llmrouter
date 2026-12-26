"""Shared fixture conformance through the Python decision engine."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import unittest

from llmrouter import Message, Router, RoutingRequest
from llmrouter.fleet_config import MAX_CONFIG_BYTES, load_fleet, parse_fleet, parse_fleet_json
from llmrouter.types import Constraints, WorkloadClass

FIXTURE = Path(__file__).parents[2] / "docs" / "fleet-config.example.json"
RAW = FIXTURE.read_text(encoding="utf-8")


def config():
    return json.loads(RAW)


class FleetConfigTest(unittest.TestCase):
    def test_build_explicit_registries_and_choose_exact_pairs(self):
        prices, backends = load_fleet(FIXTURE)
        self.assertEqual(prices.ids(), ("example/cloud-large", "example/local-small"))
        self.assertEqual(backends.ids(), ("cloud-region-a", "local-region-a"))
        self.assertFalse(backends.candidates_for("unknown-model"))
        self.assertFalse(backends.spec("cloud-region-a").supports("example/local-small"))
        large = prices.require("example/cloud-large")
        self.assertAlmostEqual(large.input_cost(1000), .004)
        self.assertAlmostEqual(large.cache_read_cost(1000), .0004)
        self.assertAlmostEqual(large.cache_write_cost(1000, "1h"), .008)
        self.assertEqual(large.context_window, 200000)
        self.assertEqual(large.quality("code"), .9)
        router = Router(prices=prices, backends=backends)
        messages = (Message("user", "test"),)
        tool = router.decide(RoutingRequest(
            messages, workload=WorkloadClass.CHAT, session_id="fixture-tools",
            constraints=Constraints(require_tools=True),
        ))
        self.assertEqual((tool.model_id, tool.backend_id), ("example/cloud-large", "cloud-region-a"))
        local = router.decide(RoutingRequest(
            messages, workload=WorkloadClass.CHAT, session_id="fixture-local",
            constraints=Constraints(allowed_models=frozenset({"example/local-small"})),
        ))
        self.assertEqual((local.model_id, local.backend_id), ("example/local-small", "local-region-a"))
        self.assertIsNone(router.transport)
        self.assertIn("gpt", " ".join(Router.pure().prices.ids()))

    def test_prices_explicit_and_defaults_do_not_leak(self):
        obj = config()
        obj["models"][0]["input_per_mtok"] = 0
        obj["models"][0]["cache"]["read_mult"] = 0
        a, _ = parse_fleet(obj)
        b, _ = parse_fleet(config())
        self.assertEqual(a.require("example/cloud-large").input_per_mtok, 0)
        self.assertEqual(b.require("example/cloud-large").input_per_mtok, 4)
        self.assertIsNone(a.get("gpt-4o"))
        self.assertEqual(a.require("example/cloud-large").task_cost_multiplier, 1)
        self.assertEqual(a.require("example/cloud-large").effective_input_per_mtok(), 0)

    def test_invalid_configs_fail_closed(self):
        edits = [
            lambda d: d.update(schema="invalid"),
            lambda d: d.update(models=[]),
            lambda d: d.update(backends=[]),
            lambda d: d.update(api_key="never-log"),
            lambda d: d["models"][0].update(input_per_mtok=-1),
            lambda d: d["models"][0].update(input_per_mtok=float("inf")),
            lambda d: d["models"][0].update(input_per_mtok=True),
            lambda d: d["models"][0].update(input_per_mtok=1e300),
            lambda d: d["models"][0].pop("output_per_mtok"),
            lambda d: d["models"][0].update(context_window=1.5),
            lambda d: d["models"][0].update(context_window=0),
            lambda d: d["models"][0].update(supports_tools="false"),
            lambda d: d["models"][0]["quality_prior"].pop("chat"),
            lambda d: d["models"][0]["quality_prior"].update(chat=1.1),
            lambda d: d["models"][0]["quality_prior"].update(spam=.5),
            lambda d: d["models"][0]["cache"].pop("write_mult_1h"),
            lambda d: d["models"][0]["cache"].update(ttl_options=["5m", "5m"]),
            lambda d: d["models"][0]["cache"].update(ttl_options=["5m"]),
            lambda d: d["models"][0]["cache"].update(ttl_options=["1h"], supports_mixed_ttl=False,
                                                       max_breakpoints=1),
            lambda d: d["models"][0].update(model_id="https://user:pass@example.com"),
            lambda d: d["models"][0].update(residency_tags=["file:/var/private"]),
            lambda d: d["backends"][0].update(backend_id="user:pass@example.com"),
            lambda d: d["backends"][0].update(backend_id="HTTP:example.com"),
            lambda d: d["models"][0].update(model_id="*"),
            lambda d: d["models"][0].update(model_id="model\n"),
            lambda d: d["models"].append(copy.deepcopy(d["models"][0])),
            lambda d: d["backends"].append(copy.deepcopy(d["backends"][0])),
            lambda d: d["backends"][0].update(models=[]),
            lambda d: d["backends"][0].update(models=["unknown"]),
            lambda d: d["backends"][0].update(models=["example/cloud-large", "example/cloud-large"]),
            lambda d: d["backends"].pop(),
            lambda d: d["backends"][0].update(base_url="http://example"),
            lambda d: d["backends"][0].update(max_concurrency=0),
            lambda d: d["backends"][0].update(timeout_s=0),
            lambda d: d["backends"][0].update(cost_factor=None),
        ]
        for i, edit in enumerate(edits):
            with self.subTest(case=i):
                obj = config()
                edit(obj)
                with self.assertRaises(ValueError):
                    parse_fleet(obj)

    def test_url_like_identifiers_rejected_without_echo(self):
        obj = config()
        secret = "https://user:pass@example.com"
        obj["models"][0]["model_id"] = secret
        obj["backends"][0]["models"] = [secret]
        with self.assertRaisesRegex(ValueError, "URL-like identifiers") as exc:
            parse_fleet(obj)
        self.assertNotIn(secret, str(exc.exception))

    def test_identifiers_allow_explicit_model_versions_and_revisions(self):
        obj = config()
        obj["models"][0]["model_id"] = "provider/model:version"
        obj["backends"][0]["models"] = ["provider/model:version"]
        obj["backends"][0]["backend_id"] = "gateway/backend@revision"
        prices, backends = parse_fleet(obj)
        self.assertIsNotNone(prices.get("provider/model:version"))
        self.assertIsNotNone(backends.spec("gateway/backend@revision"))

    def test_json_rejects_duplicates_escaped_keys_and_nonfinite(self):
        with self.assertRaisesRegex(ValueError, "duplicate JSON object field"):
            parse_fleet_json('{"schema": "test", "schema": "test"}')
        with self.assertRaisesRegex(ValueError, "duplicate JSON object field"):
            parse_fleet_json('{"cache": {"read_mult": 1, "read_\\u006dult": 0}}')
        for text in ('{"secret":"do not print"', '{"input": NaN}', '{"input": Infinity}'):
            with self.assertRaises(ValueError) as exc:
                parse_fleet_json(text)
            self.assertNotIn("do not print", str(exc.exception))
        with self.assertRaisesRegex(ValueError, "invalid UTF-8") as exc:
            parse_fleet_json('{"secret": "do not print\ud800"}')
        self.assertNotIn("do not print", str(exc.exception))
        with self.assertRaisesRegex(ValueError, "exceeds"):
            parse_fleet_json(" " * (MAX_CONFIG_BYTES + 1))


if __name__ == "__main__":
    unittest.main()
