"""Text-estimation regressions for structured tool input and prefix ordering."""
import json

from llmrouter import (
    BackendRegistry, BackendSpec, CacheSemantics, Constraints, Message,
    PolicyEngine, PriceCard, PriceRegistry, RoutingRequest, SegmentKind,
    WorkloadClass, WorkloadResolver,
)


def engine():
    card = PriceCard("text", 4, 12, cache=CacheSemantics(min_cacheable_tokens=64),
                     supports_vision=True, quality_prior={"chat": .8})
    return PolicyEngine(PriceRegistry({"text": card}),
                        BackendRegistry([BackendSpec("b", models=("text",))]),
                        WorkloadResolver())


def req(*messages):
    return RoutingRequest(
        tuple(Message(role, content) for role, content in messages),
        workload=WorkloadClass.CHAT,
        constraints=Constraints(allowed_models=frozenset(("text",))),
    )


def test_nested_result_modalities_are_not_priced_as_raw_text_repr():
    e = engine()
    media = [
        {"type": "image", "source": {"type": "base64", "data": "x" * 100_000}},
        {"type": "input_audio", "input_audio": {"data": "a" * 100_000}},
        {"type": "future_modality", "payload": "z" * 100_000},
    ]
    mixed = req(("user", [{"type": "tool_result", "content": [
        media[0], {"type": "text", "text": "x" * 40},
        {"type": "tool_result", "content": [
            media[1], {"type": "input_text", "text": "😀" * 8}, media[2],
        ]},
    ]}]))
    text = req(("user", "x" * 40 + "\n" + "😀" * 8))
    assert e.estimate_total_tokens(mixed) == e.estimate_total_tokens(text) == 12
    assert e.estimate_prefix_tokens(mixed) == 0
    # The modeled ordinary-input quote is identical for the known text; this
    # deliberately does not estimate/bill the actual provider's modality use.
    assert e.decide(mixed).candidates[0].cost_usd == e.decide(text).candidates[0].cost_usd

    for content in (media[:2], media[0], [[media[0]], [media[1]]]):
        r = req(("user", [{"type": "tool_result", "content": content}]))
        assert e.estimate_total_tokens(r) == 0


def test_literal_structured_tool_result_stays_textual_json():
    e = engine()
    values = [
        {"records": [{"type": "order", "value": "hello"}], "n": 7},
        [{"value": "a"}, {"value": "b"}], ["😀" * 8, "hello"], {"result": [1, 2]},
        [{"type": "order", "value": "hello"}, {"type": "invoice", "value": "paid"}],
    ]
    for value in values:
        literal = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        structured = req(("tool", [{"type": "tool_result", "content": value}]))
        assert e.estimate_total_tokens(structured) == len(literal) // 4


def test_known_tool_call_names_and_arguments_are_text_input():
    e = engine()
    arguments = {"q": "a" * 10_000}
    rendered = json.dumps(arguments, separators=(",", ":"))
    r = req(("assistant", [{"type": "tool_use", "name": "foo", "input": arguments}]),
            ("user", [{"type": "tool_result", "content": "ok"}]))
    equivalent = req(("assistant", "foo\n" + rendered), ("user", "ok"))
    assert e.estimate_prefix_tokens(r) == e.estimate_prefix_tokens(equivalent) == 2503
    assert e.estimate_total_tokens(r) == e.estimate_total_tokens(equivalent) == 2503
    assert e.decide(r).candidates[0].cost_usd == e.decide(equivalent).candidates[0].cost_usd
    # The Chat Completions function form may already carry JSON string args.
    call = req(("assistant", [{"type": "function",
                               "function": {"name": "foo", "arguments": rendered}}]),
               ("user", [{"type": "function_call_output", "output": "ok"}]))
    assert e.estimate_total_tokens(call) == e.estimate_total_tokens(r)


def test_new_trailing_system_content_is_full_input_not_reusable_prefix():
    e = engine()
    r = req(("user", "new!"), ("system", "a" * 8_000))
    assert e.estimate_prefix_tokens(r) == 0
    assert e.estimate_total_tokens(r) == 2001
    assert e.segment_tokens(r, e.estimate_prefix_tokens(r)) == {}
    plain = req(("user", "new!" + "a" * 8_000))
    assert e.decide(r).candidates[0].cost_usd == e.decide(plain).candidates[0].cost_usd


def test_leading_controls_and_old_history_are_reusable_tail_controls_are_not():
    e = engine()
    r = req(("system", "s" * 400), ("developer", "d" * 400),
            ("user", "u" * 400), ("assistant", "a" * 400),
            ("user", "n" * 400), ("system", "new" * 266 + "xx"),
            ("tool", "t" * 400), ("developer", "z" * 400))
    assert e.estimate_prefix_tokens(r) == 400
    assert e.estimate_total_tokens(r) == 900
    segments = e.segment_tokens(r, e.estimate_prefix_tokens(r))
    assert segments == {SegmentKind.SYSTEM: 200, SegmentKind.HISTORY: 200}


def test_segment_estimates_do_not_include_phantom_control_join_tokens():
    e = engine()
    r = req(*(('system' if i % 2 else 'developer', 'x') for i in range(8)), ("user", "new!"))
    prefix = e.estimate_prefix_tokens(r)
    assert prefix == 2
    assert e.estimate_total_tokens(r) == 3
    assert e.segment_tokens(r, prefix) == {SegmentKind.SYSTEM: 2}
