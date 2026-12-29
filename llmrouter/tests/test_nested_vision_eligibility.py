"""Recognized nested image results narrow the ordinary decision pool only."""
from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from llmrouter import (BackendRegistry, BackendSpec, PriceCard, PriceRegistry, Router,
                       RoutingRequest, WorkloadClass, WorkloadResolver)
from llmrouter.affinity_outcomes import AffinityOutcomeCoordinator, AffinityPlan
from llmrouter.canonical_identity import IdentityConfig
from llmrouter.learning import FEATURE_NAMES, PORTABLE_CHECKPOINT_FORMAT, extract_features
from llmrouter.outcomes import RoutePair
from llmrouter.policy import _nested_result_has_images

CASES = json.loads((Path(__file__).parent / "fixtures/nested-vision-eligibility.json").read_text())["cases"]
IDENTITIES = (IdentityConfig(), IdentityConfig("canonical-v2", "nested-vision-fixture"))
TEXT, VISION = ("text", "t"), ("vision", "v")
PLAIN = CASES[0]
NESTED = next(case for case in CASES if case["id"] == "nested-image")


def router(identity, resolver=None):
    cards = {
        m: PriceCard(m, cost, cost, supports_tools=True, supports_vision=vision,
                     quality_prior={"agent": .8})
        for m, cost, vision in (("text", .1, False), ("vision", 1, True))
    }
    return Router(PriceRegistry(cards), BackendRegistry([
        BackendSpec("t", models=("text",)), BackendSpec("v", models=("vision",)),
    ]), resolver=resolver, identity=identity)


def request(identity, case, sid="stable", pairs=(TEXT, VISION), models=None):
    constraints = {"require_tools": True}
    if pairs is not None:
        constraints["allowed_pairs"] = [{"model_id": m, "backend_id": b} for m, b in pairs]
    if models is not None:
        constraints["allowed_models"] = models
    return RoutingRequest.from_payload({
        "messages": [
            {"role": "system", "content": "s" * 8000},
            {"role": "user", "content": "inspect synthetic data"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tool-a",
              "name": "read_image", "input": case.get("tool_input", {})}]},
            {"role": "user", "content": case["content"]},
        ],
        "tools": [{"name": "read_image", "description": "fixture only",
                   "input_schema": {"type": "object", "properties": {}}}],
        "workload": "agent", "session_id": sid,
        "constraints": constraints,
    }, identity=identity)


def check_decision(d, case):
    selected = VISION if case["requires_vision"] else TEXT
    assert (d.model_id, d.backend_id) == selected
    expected = {VISION} if case["requires_vision"] else {TEXT, VISION}
    assert {(c.model_id, c.backend_id) for c in d.candidates} == expected


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
@pytest.mark.parametrize("case", CASES, ids=lambda x: x["id"])
def test_ordinary_exact_eligibility_preserves_existing_public_features(identity, case):
    r = router(identity)
    plain, req = request(identity, PLAIN), request(identity, case)
    assert req.sticky_key() == plain.sticky_key()
    assert req.prompt_fingerprint() == plain.prompt_fingerprint()
    assert req.has_images() is case["public_has_images"]
    assert (req.invalidators_fingerprint() != plain.invalidators_fingerprint()) is case["public_has_images"]
    x = extract_features(req, WorkloadClass.AGENT, checkpoint_format=PORTABLE_CHECKPOINT_FORMAT)
    assert x[FEATURE_NAMES.index("has_images")] == int(case["public_has_images"])
    if case["same_text_estimate"]:
        assert r.engine.estimate_total_tokens(req) == r.engine.estimate_total_tokens(plain)
    check_decision(r.decide(req), case)
    strict = request(identity, case, pairs=(TEXT,))
    if case["requires_vision"]:
        with pytest.raises(RuntimeError, match="every candidate"):
            r.decide(strict)
    else:
        assert r.decide(strict).backend_id == "t"


@pytest.mark.parametrize("case", CASES, ids=lambda x: x["id"])
def test_canonical_detached_cold_exact_pair_controls(case):
    r = router(IDENTITIES[1])
    sid = "aff2:" + "b" * 64
    req = request(IDENTITIES[1], case, sid)
    check_decision(r.engine.decide_detached(req, None, now=100), case)
    strict = request(IDENTITIES[1], case, sid, pairs=(TEXT,))
    if case["requires_vision"]:
        with pytest.raises(RuntimeError, match="every candidate"):
            r.engine.decide_detached(strict, None, now=100)
    else:
        assert r.engine.decide_detached(strict, None, now=100).backend_id == "t"
    assert len(r.sessions) == 0


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
def test_warm_ordinary_text_pin_cannot_override_nested_image_requirement(identity):
    r = router(identity)
    old, next_req = request(identity, PLAIN), request(identity, NESTED)
    r.note_decision(old, r.decide(old))
    s = r.sessions.peek(old.sticky_key())
    s.switched_at = s.last_seen  # a prior model migration lock
    d = r.decide(next_req)
    check_decision(d, NESTED)
    assert d.switched and d.reused_session and not d.stranded
    assert (s.pinned_model, s.pinned_backend) == TEXT
    assert s.invalidators_hash == next_req.invalidators_fingerprint() == old.invalidators_fingerprint()
    r.note_decision(next_req, d)
    assert (s.pinned_model, s.pinned_backend) == VISION


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
def test_omitted_pairs_warm_pin_and_model_only_restriction(identity):
    r = router(identity)
    first, nested = request(identity, PLAIN, pairs=None), request(identity, NESTED, pairs=None)
    r.note_decision(first, r.decide(first))
    d = r.decide(nested)
    check_decision(d, NESTED)
    assert d.switched and d.reused_session
    with pytest.raises(RuntimeError, match="every candidate"):
        r.decide(request(identity, NESTED, pairs=None, models=["text"]))


def test_legacy_deep_supported_typed_array_is_iterative_not_a_new_depth_limit():
    r = router(IDENTITIES[0])
    child = NESTED["content"][0]["content"]
    for _ in range(256):
        child = [child]
    deep = {"content": [{"type": "tool_result", "content": child}], "requires_vision": True}
    check_decision(r.decide(request(IDENTITIES[0], deep)), deep)


def test_actual_authoritative_warm_text_snapshot_remains_read_only_but_ineligible():
    identity = IDENTITIES[1]
    r = router(identity)
    scope, ref, now = "trusted-scope", "a" * 64, [100.]
    c = AffinityOutcomeCoordinator(scope, clock=lambda: now[0])
    template = request(identity, PLAIN)
    decisions = []

    def issue(rid, case):
        def select(ctx):
            req = request(identity, case, ctx.session_key.removeprefix("sid:"))
            d = r.engine.decide_detached(req, ctx.session, now=now[0])
            decisions.append((d, ctx.session))
            return AffinityPlan(RoutePair(d.model_id, d.backend_id),
                                [RoutePair(v.model_id, v.backend_id) for v in d.candidates],
                                d.workload, d.workload_source, d.workload_confidence,
                                r.engine.estimate_prefix_tokens(req))
        return c.issue(scope, session_ref=ref, request_id=rid,
                       prompt_fingerprint=template.prompt_fingerprint(),
                       invalidators_hash=template.invalidators_fingerprint(), select=select).decision
    first = issue("first", PLAIN)
    c.record(scope, {"request_id": "first", "decision_id": first.decision_id, "event_id": "e1",
                    "attempt_id": "a1", "actual": RoutePair(*TEXT).to_payload(), "outcome": "succeeded"})
    final = c.finalize(scope, {"request_id": "first", "decision_id": first.decision_id,
                              "final_event_id": "f1", "outcome": "succeeded", "served_attempt_id": "a1"})
    assert final.turn_recorded
    now[0] += 1
    old = c.snapshot(scope, ref)
    before = replace(old)
    next_plan = issue("second", NESTED)
    d, scratch = decisions[-1]
    check_decision(d, NESTED)
    assert d.switched and next_plan.planned == RoutePair(*VISION)
    assert old == before == scratch == c.snapshot(scope, ref)
    assert len(r.sessions) == 0


def test_structural_cycle_and_scan_budget_fail_closed_before_scoring():
    identity = IDENTITIES[0]
    r = router(identity)
    cyclic = []
    cyclic.append(cyclic)
    case = {"content": [{"type": "tool_result", "content": cyclic}]}
    with pytest.raises(ValueError, match="cyclic nested result capability"):
        r.decide(request(identity, case, pairs=(TEXT,)))
    # Keep the production bound intact: test only the over-bound path with
    # a local tiny budget, including an otherwise valid text-only result.
    for case in (
        {"content": [{"type": "tool_result", "content": ["x"] * 100}]},
        {"content": [{"type": "tool_result", "content": ["x"] * 6},
                     {"type": "tool_result", "content": ["x"] * 6}]},
    ):
        with patch("llmrouter.policy._MAX_NESTED_RESULT_SLOTS", 10):
            with pytest.raises(ValueError, match="nested result capability scan exceeds bounds"):
                r.decide(request(identity, case, pairs=(TEXT,)))
    assert len(r.sessions) == 0


def test_full_scan_after_image_and_shared_arrays_count_per_occurrence():
    identity = IDENTITIES[0]
    r = router(identity)
    image = {"type": "image", "source": "synthetic"}
    cyclic = []
    cyclic.append(cyclic)
    shared = [image, "x", "y", "z"]
    case = lambda values: {"content": [{"type": "tool_result", "content": values}]}
    with patch.object(r.engine, "estimate_prefix_tokens", side_effect=AssertionError("estimator reached")):
        # Even a positive early match must not hide later malformed structure.
        for values in ([image, cyclic], [image, {"type": "tool_output", "output": cyclic}]):
            with pytest.raises(ValueError, match="cyclic nested result capability"):
                r.decide(request(identity, case(values), pairs=(TEXT, VISION)))
        # 2 outer-message slots + 3 parent slots + 4 per occurrence. Visiting
        # the shared array only once would fit; actual repeat expansion does not.
        with patch("llmrouter.policy._MAX_NESTED_RESULT_SLOTS", 9):
            with pytest.raises(ValueError, match="nested result capability scan exceeds bounds"):
                r.decide(request(identity, case([shared, shared, shared])))
    repeat = case([shared, shared, shared])
    repeat["requires_vision"] = True
    check_decision(r.decide(request(identity, repeat)), repeat)


def test_declared_sequence_lengths_must_match_actual_bounded_iteration():
    class Skewed(list):
        def __init__(self, items, declared):
            super().__init__(items)
            self.declared = declared
            self.reads = 0

        def __len__(self):
            return self.declared

        def __iter__(self):
            for item in list.__iter__(self):
                self.reads += 1
                yield item

    identity = IDENTITIES[0]
    image = {"type": "image", "source": "synthetic"}
    for declared, items, reads in ((1, [image] * 20, 2), (2, [image], 1)):
        skew = Skewed(items, declared)
        req = request(identity, {"content": [{"type": "tool_result", "content": skew}]})
        with pytest.raises(ValueError, match="nested result capability scan inconsistent length"):
            _nested_result_has_images(req)
        assert skew.reads == reads
    # The outer message-content iterator also must not exceed its reservation.
    block = {"type": "tool_result", "content": [image]}
    outer = Skewed([block] * 20, 1)
    with pytest.raises(ValueError, match="nested result capability scan inconsistent length"):
        _nested_result_has_images(request(identity, {"content": outer}))
    assert outer.reads == 2
    # Matching direct SDK sequence semantics are still accepted.
    stable = Skewed([image], 1)
    assert _nested_result_has_images(request(identity, {"content": [{"type": "tool_result", "content": stable}]}))


@pytest.mark.parametrize("identity", IDENTITIES, ids=lambda x: x.scheme)
def test_custom_resolver_added_image_is_rechecked_once_before_estimation(identity):
    class AddingImage(WorkloadResolver):
        def resolve(self, req, **kwargs):
            result = super().resolve(req, **kwargs)
            req.messages[-1].content[0]["content"].append({"type": "image_url", "image_url": {"url": "synthetic"}})
            return result

    r = router(identity, AddingImage())
    # Each request must own fresh nested content; the resolver mutates it.
    plain = lambda: {"content": [{"type": "tool_result", "content": [{"type": "text", "text": "result"}]}]}
    req = request(identity, plain())
    assert not req.has_images()
    check_decision(r.decide(req), {"requires_vision": True})
    with pytest.raises(RuntimeError, match="every candidate"):
        r.decide(request(identity, plain(), pairs=(TEXT,)))


def test_custom_resolver_introduced_cycle_refuses_before_estimator():
    class AddingCycle(WorkloadResolver):
        def resolve(self, req, **kwargs):
            result = super().resolve(req, **kwargs)
            values = req.messages[-1].content[0]["content"]
            values.append(values)
            return result

    r = router(IDENTITIES[0], AddingCycle())
    plain = {"content": [{"type": "tool_result", "content": [{"type": "image", "source": "synthetic"}]}]}
    with patch.object(r.engine, "estimate_prefix_tokens", side_effect=AssertionError("estimator reached")):
        with pytest.raises(ValueError, match="cyclic nested result capability"):
            r.decide(request(IDENTITIES[0], plain))


def test_custom_same_length_sequence_cannot_hide_indexed_or_reverse_image():
    image = {"type": "image", "source": "synthetic"}

    class HiddenImage(list):
        def __iter__(self):
            yield "ordinary text"

    class HiddenReverse(list):
        def __reversed__(self):
            yield image

    # An ordinary recognized result containing typed text followed by a
    # subclass is otherwise accepted by both forward and reverse consumers.
    r = router(IDENTITIES[0])
    for values in (HiddenImage([image]), HiddenReverse(["ordinary text"])):
        case = {"content": [{"type": "tool_result", "content": [{"type": "text", "text": "known"}, values]}]}
        with patch.object(r.engine, "estimate_prefix_tokens", side_effect=AssertionError("estimator reached")):
            with pytest.raises(ValueError, match="nested result capability scan inconsistent iteration"):
                r.decide(request(IDENTITIES[0], case, pairs=(TEXT,)))

    class NoEquality:
        def __eq__(self, other):
            raise AssertionError("custom equality called")

    class Matching(list):
        pass

    ordinary = Matching([image, "ordinary text", NoEquality()])
    req = request(IDENTITIES[0], {"content": [{"type": "tool_result", "content": ordinary}]})
    assert _nested_result_has_images(req)

    class DifferentObject(list):
        def __iter__(self):
            yield NoEquality()

    req = request(IDENTITIES[0], {"content": [{"type": "tool_result", "content": DifferentObject([NoEquality()])}]})
    with pytest.raises(ValueError, match="nested result capability scan inconsistent iteration"):
        _nested_result_has_images(req)
