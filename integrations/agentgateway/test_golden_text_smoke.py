"""Pure golden witness controls; no native binary, sockets or provider traffic."""
import email.message
import io
import hashlib
import json
import unittest
import types

import golden_text_smoke as g
import smoke


class GoldenWitnessTest(unittest.TestCase):
    def setUp(self):
        self.fixture = g.load()
        self.request = self.fixture["request"]
        self.projection = {"messages": self.request["messages"],
                           "session_id": "a" * 8 + "-aaaa-4aaa-aaaa-" + "a" * 12,
                           "request_id": "b" * 8 + "-bbbb-4bbb-bbbb-" + "b" * 12,
                           "constraints": {"allowed_pairs": self.fixture["allowed_pairs"],
                               "allowed_models": [p["model_id"] for p in self.fixture["allowed_pairs"]]}}
        self.tap_headers = [("authorization", "Bearer " + smoke.KEYS["LLMROUTER_TOKEN"])]
        self.provider = {**self.request, "model": "mock-model-a"}
        self.provider_headers = [("authorization", "Bearer " + smoke.KEYS["PROVIDER_A_KEY"])]

    def test_frozen_fixture_and_projection(self):
        self.assertEqual(self.fixture["allowed_pairs"], smoke.EXPECTED_PAIRS)
        self.assertEqual(self.fixture["expected_pair"], smoke.EXPECTED_PAIRS[0])
        g.verify_projection(self.projection, self.tap_headers, self.fixture)
        for update in ({"temperature": .25}, {"request_id": self.projection["session_id"]},
                       {"messages": list(reversed(self.request["messages"]))},
                       {"constraints": {"allowed_pairs": self.fixture["allowed_pairs"]}}):
            with self.subTest(update=update.keys()), self.assertRaises(AssertionError):
                g.verify_projection({**self.projection, **update}, self.tap_headers, self.fixture)

    def test_strict_json_and_bounded_response(self):
        self.assertEqual(g.strict_json(b'{"x":{"literal":"\\u03b1"}}'), {"x": {"literal": "α"}})
        for raw in (b"", b"x" * (g.MAX_BYTES + 1), b"\xff", b'{"a":1,"\\u0061":2}',
                    b'{"x":{"y":1,"y":2}}', b'{"x":NaN}', b'{"x":1e999}',
                    b'{"x":123456789012345678901}', b'{"x":"\\ud800"}', b'[' * 2000 + b'0' + b']' * 2000):
            with self.subTest(size=len(raw)), self.assertRaises(ValueError):
                g.strict_json(raw)
        with self.assertRaises(AssertionError):
            g.bounded_read(io.BytesIO(b"x" * (g.MAX_BYTES + 1)))

    def test_headers_preserve_normalized_duplicates_and_all_values(self):
        raw = email.message.Message()
        raw["Authorization"] = "Bearer " + smoke.KEYS["LLMROUTER_TOKEN"]
        raw["aUtHoRiZaTiOn"] = "Bearer " + smoke.KEYS["AGENTGATEWAY_CLIENT_KEY"]
        raw["X-Extra"] = "safe"
        raw["x-extra"] = smoke.HEADER_MARKER
        headers = g.header_pairs(raw)
        self.assertEqual(len(headers), 4)
        with self.assertRaises(ValueError):
            g.single_header(headers, "authorization")
        with self.assertRaises(AssertionError):
            g.assert_absent(headers, (smoke.HEADER_MARKER,))
        with self.assertRaises(AssertionError):
            g.verify_projection(self.projection, self.tap_headers + [("x-api-key", "safe")], self.fixture)
        with self.assertRaises(AssertionError):
            g.verify_provider(self.provider, self.provider_headers + [("other", smoke.KEYS["LLMROUTER_TOKEN"])], self.request)

    def test_no_prompt_or_permitted_own_auth_in_other_fields(self):
        prompt = self.request["messages"][1]["content"]
        for verify, body, headers, request, own_key in (
                (g.verify_projection, self.projection, self.tap_headers,
                 self.fixture, "LLMROUTER_TOKEN"),
                (g.verify_provider, self.provider, self.provider_headers,
                 self.request, "PROVIDER_A_KEY")):
            for leak in (prompt, g.MARKER, smoke.KEYS[own_key]):
                with self.subTest(verify=verify.__name__, location="header"), self.assertRaises(AssertionError):
                    verify(body, headers + [("x-debug", "safe"), ("X-Debug", leak)], request)
                with self.subTest(verify=verify.__name__, location="body"), self.assertRaises(AssertionError):
                    verify({**body, "debug": {"nested": leak}}, headers, request)

    def test_raw_post_counter_precedes_validation(self):
        for duplicate_header, body in ((True, b"{}"), (False, b'{"a":1,"a":2}')):
            handler = g.Capture.__new__(g.Capture)  # no socket: feed synthetic request fields
            handler.server = types.SimpleNamespace(post_arrivals=0, captured=[], kind="tap")
            handler.headers = email.message.Message()
            handler.headers["Content-Length"] = str(len(body))
            if duplicate_header:
                handler.headers["content-length"] = str(len(body))
            handler.headers["Authorization"] = "Bearer " + smoke.KEYS["LLMROUTER_TOKEN"]
            handler.rfile = io.BytesIO(body)
            handler.send_json = lambda obj, status: status
            self.assertEqual(handler.do_POST(), 400)
            self.assertEqual(handler.server.post_arrivals, 1)
            self.assertEqual(handler.server.captured, [])

    def test_same_response_proof_rejects_bad_status_pair_and_duplicate(self):
        headers = [("x-llmrouter-capabilities", "other, allowed_pairs_v1")]
        body = {**self.fixture["expected_pair"], "error": None}
        g.verify_selection(200, headers, body, self.fixture)
        for status, h, response in ((503, headers, body),
                (200, [("x-llmrouter-capabilities", "fake_allowed_pairs_v1")], body),
                (200, headers, {**body, "backend_id": "anthropic"}),
                (200, headers, {**body, "error": "failure"})):
            with self.subTest(status=status), self.assertRaises(AssertionError):
                g.verify_selection(status, h, response, self.fixture)
        with self.assertRaises(ValueError):
            g.verify_selection(200, headers + headers, body, self.fixture)
        for leak in (self.request["messages"][2]["content"], g.MARKER,
                     smoke.KEYS["LLMROUTER_TOKEN"], smoke.KEYS["PROVIDER_A_KEY"]):
            with self.assertRaises(AssertionError):
                g.verify_selection(200, headers + [("x-debug", leak)], body, self.fixture)
            with self.assertRaises(AssertionError):
                g.verify_selection(200, headers, {**body, "debug": {"nested": leak}}, self.fixture)

    def test_native_controls_exact_semantics_not_guessed_spelling(self):
        self.assertEqual(g.verify_provider(self.provider, self.provider_headers, self.request), "max_tokens")
        remapped = dict(self.provider, max_completion_tokens=self.provider["max_tokens"])
        del remapped["max_tokens"]
        self.assertEqual(g.verify_provider(remapped, self.provider_headers, self.request), "max_completion_tokens")
        for update in ({"max_tokens": 38}, {"max_tokens": True}, {"max_tokens": 37.0},
                       {"max_completion_tokens": 37}, {"temperature": .5}, {"stream": True},
                       {"messages": list(reversed(self.request["messages"]))}):
            with self.subTest(update=update.keys()), self.assertRaises(AssertionError):
                g.verify_provider({**self.provider, **update}, self.provider_headers, self.request)

    def test_pinned_native_tool_decline_not_generic_failure(self):
        error = {"error": {"message": "Virtual model llmrouter-auto callout failed",
                            "type": "invalid_request_error", "code": "virtual_model_callout_failed"}}
        raw = json.dumps(error).encode()
        baseline = (1, 1, 0, 1)
        g.verify_tool_decline(503, raw, baseline, baseline, b"trace", b"trace", self.fixture)
        # The same check at shutdown must refuse a POST/trace change that was
        # absent when the negative response first returned.
        for delayed_counts, delayed_trace in (((1, 2, 0, 1), b"trace"), (baseline, b"trace\nlate")):
            with self.assertRaises(AssertionError):
                g.verify_tool_decline(503, raw, baseline, delayed_counts, b"trace", delayed_trace, self.fixture)
        for status, body, before, after, trace_after in (
                (400, raw, baseline, baseline, b"trace"),
                (502, raw, baseline, baseline, b"trace"),
                (503, b'{"error":{"message":"unrelated outage"}}', baseline, baseline, b"trace"),
                (503, raw, (0, 0, 0, 0), (0, 0, 0, 0), b"trace"),
                (503, raw, baseline, (2, 1, 0, 1), b"trace"),
                (503, raw, baseline, (1, 2, 0, 1), b"trace"),
                (503, raw, baseline, (1, 1, 1, 1), b"trace"),
                (503, raw, baseline, (1, 1, 0, 2), b"trace"),
                (503, raw, baseline, baseline, b"trace\nmore")):
            with self.assertRaises(AssertionError):
                g.verify_tool_decline(status, body, before, after, b"trace", trace_after, self.fixture)
        line = ('request http.method=POST http.path=/v1/chat/completions http.status=503 '
                'agw.ai.original_model=llmrouter-auto error="model router: virtual model llmrouter-auto '
                'callout failed: execution: Invalid argument count: expected 1, got 0" reason=ModelRouting duration=0ms')
        g.verify_tool_decline_log("unrelated startup\n" + line + "\n")
        for bad in ("", line.replace("http.status=503", "http.status=400"),
                    line.replace("http.status=503", "http.status=5030"),
                    line.replace("http.path=/v1/chat/completions", "http.path=/v1/chat/completions-other"),
                    line.replace("http.method=POST", "http.method=POSTER"),
                    line.replace("agw.ai.original_model=llmrouter-auto", "agw.ai.original_model=llmrouter-auto-other"),
                    line.replace("reason=ModelRouting", "reason=ModelRoutingOther"),
                    line.replace("ModelRouting", "Authorization"),
                    line.replace("Invalid argument count: expected 1, got 0", "upstream timeout"),
                    line.replace("llmrouter-auto", "other-alias"),
                    line + "\n" + line.replace("Invalid argument count: expected 1, got 0", "network error"),
                    line + "\n" + line):
            with self.assertRaises(AssertionError):
                g.verify_tool_decline_log(bad)

    def test_decoded_and_escaped_fixture_leaks_and_trace_correlation(self):
        first_user = next(m["content"] for m in self.request["messages"] if m["role"] == "user")
        digest = hashlib.sha256(first_user.encode("utf-8")).hexdigest()[:16]
        good_row = {"event": "decision", "request_id": self.projection["request_id"],
                    "session_key": "sid:" + self.projection["session_id"],
                    **self.fixture["expected_pair"], "text": digest}
        raw = lambda row: json.dumps(row).encode("utf-8") + b"\n"
        g.verify_trace(raw(good_row), self.fixture, self.projection)
        messages = self.request["messages"]
        leaked = raw({**good_row, "text": "\n".join(m["content"] for m in messages)})
        # Whole unescaped literal searches alone miss every one of these.
        self.assertTrue(all(m["content"].encode() not in leaked for m in messages))
        for row in ({**good_row, "text": "\n".join(m["content"] for m in messages)},
                    {**good_row, "extra": {messages[1]["content"]: 0}},
                    {**good_row, "extra": json.dumps({"nested": messages[2]["content"]})},
                    {**good_row, "extra": {"nested": [smoke.KEYS["PROVIDER_A_KEY"]]}},
                    {**good_row, "request_id": "unrelated"},
                    {**good_row, "session_key": "unrelated"},
                    {**good_row, "text": "unredacted"},
                    {**good_row, "text": "1234567890abcdef"}):
            with self.assertRaises(AssertionError):
                g.verify_trace(raw(row), self.fixture, self.projection)
        with self.assertRaises(AssertionError):
            g.verify_trace(raw(good_row) * 2, self.fixture, self.projection)
        with self.assertRaises(AssertionError):
            g.verify_trace(raw(good_row) + raw({"event": "usage"}), self.fixture, self.projection)
        # A forbidden value in a nested decoded key or escaped string must be caught too.
        value = messages[3]["content"]
        with self.assertRaises(AssertionError):
            g.assert_absent({"nested": [json.dumps(value, ensure_ascii=True)]}, (value,))


if __name__ == "__main__":
    unittest.main()
