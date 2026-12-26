"""Provider billing buckets and cache-learning signals must never overlap."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from llmrouter import BackendRegistry, BackendSpec, Message, PriceRegistry, Router
from llmrouter.adapters import AnthropicAdapter, OpenAIAdapter, Usage, _merge_usage
from llmrouter.pricing import ANTHROPIC_CACHE, OPENAI_CACHE_CURRENT, OPENAI_CACHE_WRITE, PriceCard
from llmrouter.trace import TraceSink
from llmrouter.types import RoutingRequest


def _openai_usage(raw):
    return OpenAIAdapter().parse(
        {"usage": raw}, model="m", backend_id="openai", latency_ms=0
    ).usage


def _buckets(u):
    return u.input_tokens, u.cache_read_tokens, u.cache_write_tokens


@pytest.mark.parametrize("raw,buckets,expected_misses", [
    ({"prompt_tokens": 10_000, "prompt_tokens_details": {"cached_tokens": 8_000}},
     (2_000, 8_000, 0), 2_000),
    ({"prompt_tokens": 10_000, "prompt_tokens_details": {"cached_tokens": 0}},
     (10_000, 0, 0), 10_000),
    ({"prompt_tokens": 10_000, "prompt_tokens_details": {"cached_tokens": 10_000}},
     (0, 10_000, 0), 0),
    ({"prompt_tokens": 10_000, "prompt_tokens_details": {
        "cached_tokens": 4_000, "cache_write_tokens": 2_000}},
     (4_000, 4_000, 2_000), 6_000),
    ({"prompt_tokens": 10_000, "prompt_cache_hit_tokens": 8_000,
      "prompt_cache_miss_tokens": 2_000}, (2_000, 8_000, 0), 2_000),
    ({"prompt_cache_hit_tokens": 8_000, "prompt_cache_miss_tokens": 2_000},
     (2_000, 8_000, 0), 2_000),
    ({"prompt_tokens": 10_000, "prompt_cache_miss_tokens": 2_000},
     (2_000, 8_000, 0), 2_000),
    ({"prompt_tokens": 10_000}, (10_000, 0, 0), None),
    ({"prompt_tokens": 10_000, "prompt_tokens_details": {
        "cached_tokens": 9_000, "cache_write_tokens": 5_000}},
     (0, 9_000, 1_000), 1_000),
    ({"prompt_tokens": 10_000, "prompt_tokens_details": {
        "cached_tokens": -3, "cache_write_tokens": -5}},
     (10_000, 0, 0), 10_000),
])
def test_openai_compatible_normalization_matches_stream(raw, buckets, expected_misses):
    raw = dict(raw, completion_tokens=37)
    u = _openai_usage(raw)
    stream = OpenAIAdapter().parse_stream_event({"usage": raw, "model": "m"})
    assert stream.usage == u
    assert _buckets(u) == buckets
    assert sum(buckets) == u.total_input_tokens == 10_000
    assert u.output_tokens == 37
    assert u.cache_miss_tokens == expected_misses
    assert u.raw == raw


def test_prompt_charge_exact_reproduction_including_explicit_writes():
    normal = PriceCard("m", 1.0, 0.0, OPENAI_CACHE_CURRENT)
    with_write = PriceCard("m", 1.0, 0.0, OPENAI_CACHE_WRITE)
    u = _openai_usage({"prompt_tokens": 10_000,
                       "prompt_tokens_details": {"cached_tokens": 8_000}})
    assert u.hit_rate == pytest.approx(.8)
    assert normal.usage_cost(u) == pytest.approx(.0028)
    # No write premium on a mere automatic-cache miss, even for a card
    # with separate explicit-write pricing.
    assert with_write.usage_cost(u) == pytest.approx(.0028)
    u = _openai_usage({"prompt_tokens": 10_000, "prompt_tokens_details": {
        "cached_tokens": 4_000, "cache_write_tokens": 2_000}})
    assert with_write.usage_cost(u) == pytest.approx(.0069)


def test_anthropic_disjoint_write_tiers_and_partial_stream():
    raw = {"input_tokens": 100, "cache_read_input_tokens": 2_000,
           "cache_creation_input_tokens": 3_000,
           "cache_creation": {"ephemeral_5m_input_tokens": 1_000,
                              "ephemeral_1h_input_tokens": 2_000}}
    adapter = AnthropicAdapter()
    parsed = adapter.parse(
        {"usage": dict(raw, output_tokens=50)},
        model="m", backend_id="anthropic", latency_ms=0,
    ).usage
    first = adapter.parse_stream_event({"type": "message_start",
                                        "message": {"usage": raw}}).usage
    final = adapter.parse_stream_event({"type": "message_delta",
                                        "usage": {"output_tokens": 50}}).usage
    merged = _merge_usage(first, final)
    for u in (parsed, merged):
        assert _buckets(u) == (100, 2_000, 3_000)
        assert u.output_tokens == 50
        assert u.total_input_tokens == 5_100
        assert u.learning_miss_tokens == 3_000
        assert u.cache_write_1h_tokens == 2_000
        assert u.hit_rate == pytest.approx(.4)
        card = PriceCard("m", 1.0, 2.0, ANTHROPIC_CACHE)
        assert card.usage_cost(u) == pytest.approx(.00565)


def test_cumulative_stream_replaces_all_prompt_buckets_together():
    old = _openai_usage({"prompt_tokens": 10, "prompt_tokens_details": {
        "cached_tokens": 8, "cache_write_tokens": 1}, "completion_tokens": 2})
    corrected = _openai_usage({"prompt_tokens": 10, "prompt_tokens_details": {
        "cached_tokens": 10, "cache_write_tokens": 0}, "completion_tokens": 3})
    merged = _merge_usage(old, corrected)
    assert _buckets(merged) == (0, 10, 0)
    assert merged.output_tokens == 3
    assert merged.learning_miss_tokens == 0
    assert merged.total_input_tokens == 10


def test_legacy_disjoint_usage_constructor_and_price():
    # Positional order of the original public constructor is preserved.
    u = Usage(100, 50, 80, 20, "m", {})
    assert u.total_input_tokens == 200
    assert u.hit_rate == pytest.approx(.8)
    assert PriceCard("m", 1.0, 2.0, ANTHROPIC_CACHE).usage_cost(u) == pytest.approx(.000233)


class _Response:
    status_code = 200

    def __init__(self, usage):
        self.usage = usage

    def json(self):
        return {"usage": self.usage, "model": "m",
                "choices": [{"message": {"content": "ok"}}]}

    async def aiter_lines(self):
        yield 'data: {"choices":[{"delta":{"content":"ok"}}]}'
        yield "data: " + json.dumps({"model": "m", "usage": self.usage})
        yield "data: [DONE]"


class _Transport:
    def __init__(self, raw):
        self.raw = raw

    async def post(self, *args, **kwargs):
        return _Response(self.raw)

    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        yield _Response(self.raw)


def _router(raw, trace=None):
    return Router(
        prices=PriceRegistry({"m": PriceCard("m", 1.0, 0.0, OPENAI_CACHE_CURRENT)}),
        backends=BackendRegistry([BackendSpec("openai", models=("m",),
                                               base_url="https://invalid.test")]),
        transport=_Transport(raw),
        trace=trace,
    )


@pytest.mark.parametrize("stream", [False, True])
def test_execution_learns_hit_rate_and_prices_normalized_usage(stream, tmp_path):
    raw = {"prompt_tokens": 10_000, "prompt_tokens_details": {"cached_tokens": 8_000}}
    trace_path = tmp_path / "trace.jsonl"
    router = _router(raw, TraceSink(str(trace_path)))

    async def run():
        options = {"workload": "chat", "session_id": "s"}
        if not stream:
            return await router.acomplete([Message("user", "hello")], **options)
        final = None
        async for chunk in router.astream([Message("user", "hello")], **options):
            if chunk.completion is not None:
                final = chunk.completion
        return final

    completion = asyncio.run(run())
    assert completion.text == "ok"
    assert _buckets(completion.usage) == (2_000, 8_000, 0)
    assert router.stats()["estimated_cost_usd"] == pytest.approx(.0028)
    assert router.sessions.peek("sid:s").observed_cache_hit_rate == pytest.approx(.8)
    router.close_trace()
    rows = [json.loads(line) for line in trace_path.read_text().splitlines()]
    usage = next(row for row in rows if row["event"] == "usage")
    assert usage["cost_usd"] == pytest.approx(.0028)


def test_external_gateway_usage_learns_misses_without_billing_them(tmp_path):
    path = tmp_path / "trace.jsonl"
    router = _router({}, TraceSink(str(path)))
    req = RoutingRequest((Message("user", "hello"),), session_id="s")
    router.note_decision(req, router.decide(req))
    router.note_usage(req, Usage(2_000, 0, 8_000, 0, cache_miss_tokens=2_000))
    assert router.sessions.peek("sid:s").observed_cache_hit_rate == pytest.approx(.8)
    router.close_trace()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    usage = next(row for row in rows if row["event"] == "usage")
    assert usage["cost_usd"] == pytest.approx(.0028)


def test_provider_without_cache_telemetry_does_not_learn_false_misses():
    router = _router({"prompt_tokens": 10_000})
    asyncio.run(router.acomplete([Message("user", "hello")], session_id="s"))
    assert router.sessions.peek("sid:s").observed_cache_hit_rate is None
    assert router.stats()["estimated_cost_usd"] == pytest.approx(.01)


def test_delegation_uses_same_write_tier_cost_as_execution():
    from llmrouter import Brief, TaskPhase
    from llmrouter.adapters import Completion

    card = PriceCard("sidekick", 1.0, 2.0, ANTHROPIC_CACHE)
    router = Router(
        prices=PriceRegistry({"sidekick": card}),
        backends=BackendRegistry([BackendSpec("anthropic", models=("sidekick",))]),
        lead_model="lead", sidekick_model="sidekick",
    )
    usage = Usage(100, 50, 2_000, 3_000, cache_write_1h_tokens=2_000)

    async def complete(*args, **kwargs):
        return Completion("ok", usage, "sidekick", "anthropic", 0)

    router.acomplete = complete
    result = asyncio.run(router.adelegate(
        Brief(task="apply patch", phase=TaskPhase.IMPLEMENT), lead_session_id="s"))
    pair = router.pairs.get("lead", "sidekick")
    assert pair.measured_cost_per_task == pytest.approx(.00565)
    assert result.tokens_used == 5_150


def test_deepseek_hit_miss_only_cumulative_correction_to_zero():
    old = _openai_usage({"prompt_cache_hit_tokens": 8_000, "prompt_cache_miss_tokens": 2_000})
    new = _openai_usage({"prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 10_000})
    merged = _merge_usage(old, new)
    assert _buckets(merged) == (10_000, 0, 0)
    assert merged.total_input_tokens == 10_000
    assert merged.learning_miss_tokens == 10_000


def test_anthropic_split_only_cumulative_correction_to_zero():
    adapter = AnthropicAdapter()
    first = adapter.parse_stream_event({"type": "message_start", "message": {
        "usage": {"cache_creation": {"ephemeral_5m_input_tokens": 100,
                                      "ephemeral_1h_input_tokens": 100}}
    }}).usage
    final = adapter.parse_stream_event({"type": "message_delta", "usage": {
        "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}
    }}).usage
    merged = _merge_usage(first, final)
    assert merged.cache_write_tokens == 0
    assert merged.cache_write_1h_tokens == 0


def test_anthropic_repeated_aggregate_write_count_preserves_known_split():
    adapter = AnthropicAdapter()
    first = adapter.parse_stream_event({"type": "message_start", "message": {
        "usage": {"cache_creation_input_tokens": 200,
                  "cache_creation": {"ephemeral_5m_input_tokens": 100,
                                     "ephemeral_1h_input_tokens": 100}}
    }}).usage
    final = adapter.parse_stream_event({"type": "message_delta", "usage": {
        "cache_creation_input_tokens": 200, "output_tokens": 3
    }}).usage
    merged = _merge_usage(first, final)
    assert merged.cache_write_tokens == 200
    assert merged.cache_write_1h_tokens == 100
    assert merged.output_tokens == 3
