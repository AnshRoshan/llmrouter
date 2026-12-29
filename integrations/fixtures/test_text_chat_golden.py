"""Portable fixture contract; stdlib-only, no network or provider traffic."""
import copy
import json
import unittest

import text_chat_golden as subject


class TextChatGoldenTest(unittest.TestCase):
    def setUp(self):
        self.original = subject.load()

    def validate(self, value):
        return subject.validate(json.dumps(value, ensure_ascii=True).encode("utf-8"))

    def test_frozen_common_fixture(self):
        doc = self.original
        self.assertEqual(doc["schema"], "llmrouter-text-chat-golden-v1")
        self.assertEqual([m["role"] for m in doc["request"]["messages"]],
                         ["system", "user", "assistant", "user"])
        self.assertIn("golden-private-marker", doc["request"]["messages"][0]["content"])
        self.assertEqual(doc["request"]["temperature"], .25)
        self.assertEqual(doc["request"]["max_tokens"], 37)
        self.assertIs(doc["request"]["stream"], False)
        self.assertEqual({subject.pair(p) for p in doc["allowed_pairs"]},
                         {("gpt-frontier-class", "openai"), ("claude-sonnet-class", "anthropic")})
        self.assertEqual(subject.pair(doc["expected_pair"]), ("gpt-frontier-class", "openai"))
        # Actual core parser and scorer: the synthetic fleet picks A regardless
        # of pair order. This is not a gateway dispatch or provider benchmark.
        from llmrouter.fleet_config import parse_fleet
        from llmrouter.router import Router
        from llmrouter.types import RoutingRequest
        prices, backends = parse_fleet(doc["fleet"])
        for allowed in (doc["allowed_pairs"], list(reversed(doc["allowed_pairs"]))):
            request = RoutingRequest.from_payload({
                "messages": doc["request"]["messages"],
                "constraints": {"allowed_pairs": allowed, "allowed_models": [p["model_id"] for p in allowed]},
            })
            selected = Router(prices, backends).decide(request)
            self.assertEqual((selected.model_id, selected.backend_id), subject.pair(doc["expected_pair"]))
            self.assertEqual(len(selected.candidates), 2)

    def test_bounded_strict_json(self):
        for raw in (
            b"", b"x" * (subject.MAX_FIXTURE_BYTES + 1), b"\xff",
            b'{"a":1,"\\u0061":2}', b'{"a":{"x":1,"x":2}}',
            b'{"a":NaN}', b'{"a":1e999}', b'{"a":123456789012345678901}',
            b'[' * 2000 + b'0' + b']' * 2000,
        ):
            with self.subTest(size=len(raw)):
                with self.assertRaises(ValueError):
                    subject.validate(raw)

    def test_nonportable_and_unbound_case_rejected(self):
        for mutate in (
            lambda d: d.update(schema="unknown"),
            lambda d: d.update(extra="unknown"),
            lambda d: d["request"].update(stream=True),
            lambda d: d["request"].update(max_tokens=True),
            lambda d: d["request"].update(max_tokens=1),
            lambda d: d["request"].update(temperature=-1),
            lambda d: d["request"].update(base_url="https://example.invalid"),
            lambda d: d["request"]["messages"][0].update(role="developer"),
            lambda d: d["request"]["messages"][0].update(content=[{"type": "text", "text": "fictional"}]),
            lambda d: d["request"]["messages"][0].update(content="\ud800"),
            lambda d: d["allowed_pairs"].append(d["allowed_pairs"][0]),
            lambda d: d["allowed_pairs"][0].update(backend_id="other"),
            lambda d: d["expected_pair"].update(backend_id="not-allowed"),
            lambda d: d["fleet"]["backends"][0].update(models=["claude-sonnet-class"]),
            lambda d: d["fleet"]["models"][0].update(input_per_mtok=-1),
            lambda d: d["fleet"]["models"][0].update(api_key="synthetic-extra-field"),
            lambda d: d["unsupported_tool"]["function"].update(parameters={"type": "string"}),
        ):
            with self.subTest(mutate=mutate):
                doc = copy.deepcopy(self.original)
                mutate(doc)
                with self.assertRaises(ValueError):
                    self.validate(doc)


if __name__ == "__main__":
    unittest.main()
