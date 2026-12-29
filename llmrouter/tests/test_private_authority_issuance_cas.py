"""Test-only #121 read/score/CAS issuance, no durable coordinator or clock API."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_private_authority_final_transaction as f
from llmrouter import (BackendRegistry, BackendSpec, CacheSemantics, Constraints, IdentityConfig,
                       Message, PriceCard, PriceRegistry, Router, RoutingRequest, WorkloadClass,
                       take_snapshot)
from llmrouter.affinity import SessionPolicy
from llmrouter.outcomes import IssuedDecision, OutcomeLedgerError, RoutePair


@dataclass(frozen=True)
class Capture:
    binding: f.store._Binding
    key: str
    request: str
    tick: int
    incarnation: str | None
    revision: int | None
    expires: float | None
    prompt_fp: str
    invalidators: str
    # Immutable, bounded canonical encoding of the validated detached image.
    policy_image: bytes | None


@dataclass(frozen=True)
class Intent:
    capture: Capture
    plan: IssuedDecision


@contextmanager
def fixture(scope="one"):
    """A deliberately distinct synthetic schema/configuration; never open an old DB."""
    binding = f.store._Binding(f.tag("issuance-scope-" + scope), f.tag("issuance-epoch"),
                               f.tag("issuance-cas-fixture-v1"), ttl_ticks=20,
                               max_decisions=8, max_pairs=3, max_attempts=4)
    identity = IdentityConfig("canonical-v2", "synthetic-issuance-proof")
    key = f.sid("stale-plan")
    req = RoutingRequest((Message("system", "x" * 4000), Message("user", "synthetic")),
                         workload=WorkloadClass.CHAT, session_id=key.removeprefix("sid:"),
                         expected_gap_s=30, expected_turns=5,
                         constraints=Constraints(allowed_pairs=frozenset(
                             (p.model_id, p.backend_id) for p in f.PAIRS)), identity=identity)
    cards = {"model-a": PriceCard("model-a", 5., 2., CacheSemantics(min_cacheable_tokens=32),
                                  quality_prior={"chat": .9}, p50_latency_ms=100),
             "model-c": PriceCard("model-c", 1., 1., CacheSemantics(min_cacheable_tokens=32),
                                  quality_prior={"chat": .7}, p50_latency_ms=100)}
    router = Router(PriceRegistry(cards), BackendRegistry(
        [BackendSpec(p.backend_id, models=(p.model_id,)) for p in f.PAIRS]), identity=identity)
    cold = router.engine.decide_detached(req, None, now=0)
    meta = dict(prompt_fp=req.prompt_fingerprint(), invalidators_hash=req.invalidators_fingerprint(),
                workload=cold.workload.value, source=cold.workload_source.value,
                confidence=cold.workload_confidence, prefix_tokens=router.engine.estimate_prefix_tokens(req))
    assert req.sticky_key() == key
    # Reuse the earlier private final fixture and real SessionPolicy arithmetic,
    # but derive its synthetic metadata from actual SDK input, scoped to this test.
    with patch.object(f, "BIND", binding), patch.object(f, "META", meta):
        yield binding, key, router, req


def refuse(code):
    raise OutcomeLedgerError(409, code)


def admit(db, key, request, sessions, pending):
    # Match live coordinator precedence (the earlier final fixture's ordering
    # deliberately is not a production admission-parity claim).
    if db.execute("SELECT 1 FROM receipt_decisions WHERE request_id=?", (request,)).fetchone():
        refuse("request_already_issued")
    if key in pending:
        refuse("session_busy")
    if len(pending) >= f.CAP:
        raise OutcomeLedgerError(503, "affinity_pending_capacity")
    if key not in sessions and len(sessions) + sum(p.expected_inc is None for p in pending.values()) >= f.CAP:
        raise OutcomeLedgerError(503, "affinity_session_capacity")


def capture(db, binding, tick, key, request):
    """One synthetic tick; commit due maintenance before releasing the lock."""
    f.validid(key)
    f.validid(request)
    sessions, pending = f.preflight(db, binding, tick)
    admit(db, key, request, sessions, pending)
    item = sessions.get(key)
    return Capture(binding, key, request, tick, item.incarnation if item else None,
                   item.revision if item else None, item.policy.expires_at if item else None,
                   f.META["prompt_fp"], f.META["invalidators_hash"],
                   f.encode(f.policy_payload(item.policy)) if item else None)


def captured_policy(image: Capture) -> SessionPolicy | None:
    """Validate the complete private image and reconstruct a fresh mutable copy.

    This is a trusted test object, not a signed token or an untrusted import.
    The prior fixture's real typed normalization is also used at commit.
    """
    try:
        if (type(image.tick) is not int or not 0 <= image.tick <= f.MAX_SAFE_INTEGER
                or type(image.prompt_fp) is not str or type(image.invalidators) is not str):
            raise ValueError
        if image.incarnation is None:
            if any(v is not None for v in (image.revision, image.expires, image.policy_image)):
                raise ValueError
            return None
        if (type(image.revision) is not int or not 1 <= image.revision <= f.MAX_SAFE_INTEGER
                or type(image.expires) not in (int, float) or not math.isfinite(image.expires)
                or not image.tick < image.expires <= f.MAX_SAFE_INTEGER
                or type(image.policy_image) is not bytes):
            raise ValueError
        f.validid(image.incarnation)
        state = f.session_image(image.key, image.incarnation, image.revision,
                                image.expires, image.policy_image).policy
        if (state.invalidators_hash != image.invalidators
                or f.encode(f.policy_payload(state)) != image.policy_image):
            raise ValueError
        return state
    except (f.store._StoreUnavailable, OutcomeLedgerError, TypeError, ValueError, OverflowError, RecursionError):
        raise OutcomeLedgerError(400, "invalid_capture") from None


def score(db, router, req, image):
    """Actual read-only SDK scoring, not a callback inside a transaction."""
    assert not db.in_transaction and image.key == req.sticky_key()
    assert (image.prompt_fp, image.invalidators) == (req.prompt_fingerprint(), req.invalidators_fingerprint())
    before = take_snapshot(router)
    policy = captured_policy(image)
    policy_before = replace(policy) if policy is not None else None
    decision = router.engine.decide_detached(req, policy, now=image.tick)
    after = take_snapshot(router)
    before.pop("saved_wall", None)
    after.pop("saved_wall", None)
    assert before == after and policy == policy_before and not db.in_transaction
    plan = IssuedDecision("decision-" + image.request, image.request,
                          RoutePair(decision.model_id, decision.backend_id),
                          tuple(RoutePair(c.model_id, c.backend_id) for c in decision.candidates))
    assert set((p.model_id, p.backend_id) for p in plan.authorized_pairs) <= req.constraints.allowed_pairs
    return Intent(image, plan), decision


def issue(db, binding, tick, key, intent, generation):
    """Revalidate the exact image we scored, not whichever image now exists."""
    if type(intent) is not Intent or type(intent.capture) is not Capture:
        raise OutcomeLedgerError(400, "invalid_capture")
    expected = intent.capture
    # Scope and session are selected by the trusted fixture owner, never by
    # the supplied intent. This typed test object is not a signed wire token.
    if expected.binding != binding or expected.key != key:
        raise OutcomeLedgerError(404, "decision_not_found")
    f.validid(key)
    f.validid(generation)
    if (type(expected.tick) is not int or expected.tick < 0 or type(tick) is not int
            or tick < expected.tick):
        raise f.store._StoreUnavailable("fixture_clock_invalid")
    if type(intent.plan) is not IssuedDecision or intent.plan.request_id != expected.request:
        raise OutcomeLedgerError(400, "invalid_capture")
    # Fail closed even for a malformed captured image that was never scored.
    captured_policy(expected)
    sessions, pending = f.preflight(db, binding, tick)
    admit(db, expected.key, expected.request, sessions, pending)
    current = sessions.get(expected.key)
    if expected.incarnation is None:
        if current is not None:
            refuse("stale_snapshot")
        # Keep this absence witness short-lived. This is a fixture limit,
        # not a new wire deadline or retained absence-version protocol.
        if tick - expected.tick >= f.PENDING_TTL:
            refuse("stale_snapshot")
    elif current is None:
        refuse("session_expired")
    elif ((current.incarnation, current.revision, current.policy.expires_at) != (
            expected.incarnation, expected.revision, expected.expires)
            or f.encode(f.policy_payload(current.policy)) != expected.policy_image):
        # A matching revision alone is insufficient: the exact normalized
        # scoring image must still match, including measured cache history.
        refuse("stale_snapshot")
    if (expected.prompt_fp, expected.invalidators) != (f.META["prompt_fp"], f.META["invalidators_hash"]):
        refuse("session_identity_mismatch")
    # Still under this same BEGIN IMMEDIATE; no other writer can change the
    # compared revision. The existing fixture inserts typed decision+pending.
    assert intent.plan.request_id == expected.request
    return f.stage_plan(db, binding, tick, intent.plan, expected.key, generation)


def prepare(db, config, tick, request):
    binding, key, router, req = config
    image = f.tx(db, capture, binding, tick, key, request)
    assert isinstance(image, Capture) and not db.in_transaction
    return score(db, router, req, image)


def bootstrap(db, config, request, tick, *, actual=None, read=False):
    binding, key, _, _ = config
    intent, decision = prepare(db, config, tick, request)
    plan = f.tx(db, issue, binding, tick, key, intent, "generation-" + request)
    assert plan == intent.plan
    event = f.attempt(plan, actual or plan.planned, request)
    if read:
        event["usage"].update(input_tokens=0, cache_read_tokens=1000, cache_miss_tokens=0)
    f.tx(db, f.stage_attempt, binding, tick, event)
    receipt, _ = f.tx(db, f.stage_final, binding, tick, f.final(plan, request, "final-" + request))
    assert receipt["status"] in ("bootstrapped", "recorded")
    return plan, receipt


def worker(path, scope, request, read_tick, commit_tick, gate, reached, pipe, pause):
    """A spawned synthetic SQLite client. Read/score completes before the gate."""
    try:
        with fixture(scope) as config:
            db = f.connect(path)
            try:
                image, decision = prepare(db, config, read_tick, request)
                pipe.send(("scored", image.capture.revision, image.plan.planned,
                           tuple((c.model_id, c.backend_id, c.cost_usd) for c in decision.candidates)))
                if not gate.wait(30):
                    os._exit(85)
                if pause == "before_pending":
                    def observe(sql):
                        if sql.startswith("INSERT INTO fixture_pending VALUES"):
                            # The typed decision INSERT already ran. The
                            # pending INSERT has not; stop before commit.
                            reached.set()
                            if pipe.poll(30):
                                pipe.recv()
                            os._exit(86)
                    db.set_trace_callback(observe)
                result = f.tx(db, issue, config[0], commit_tick, config[1], image, "generation-" + request)
                if pause == "after_commit":
                    # No plan response is sent, even though SQLite committed.
                    reached.set()
                    if pipe.poll(30):
                        pipe.recv()
                    os._exit(87)
                pipe.send(("result", result))
            finally:
                db.close()
    except BaseException as exc:
        pipe.send(("error", repr(exc)))
        raise
    finally:
        pipe.close()


class Worker:
    def __init__(self, ctx, path, request, read_tick, commit_tick, gate, pause=None, scope="one"):
        self.pipe, child = ctx.Pipe()
        self.reached = ctx.Event()
        self.process = ctx.Process(target=worker, args=(path, scope, request, read_tick, commit_tick,
                                                        gate, self.reached, child, pause))
        self.process.start()
        child.close()

    def receive(self, label):
        assert self.pipe.poll(30), "worker did not report"
        result = self.pipe.recv()
        assert result[0] == label, result
        return result[1:]

    def kill(self):
        self.process.kill()
        self.process.join(10)
        assert self.process.exitcode is not None and self.process.exitcode != 0

    def close(self):
        if self.process.is_alive():
            self.process.kill()
        self.process.join(10)
        self.pipe.close()


class PrivateIssuanceCAS(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="llmrouter-issuance-cas-fixture-")
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.ctx = mp.get_context("spawn")

    def fresh(self, name):
        path = str(self.folder / (name + ".sqlite"))
        db = f.connect(path)
        self.addCleanup(db.close)
        f.tx(db, f.initialize)
        return path, db

    def start(self, path, request, read_tick, commit_tick, gate, pause=None):
        child = Worker(self.ctx, path, request, read_tick, commit_tick, gate, pause)
        self.addCleanup(child.close)
        return child

    def test_real_scoring_revision_race_refuses_without_rebinding(self):
        with fixture() as config:
            binding, key, router, req = config
            path, db = self.fresh("revision")
            initial, _ = bootstrap(db, config, "initial", 0)
            gate = self.ctx.Event()
            stale = self.start(path, "stale", 1, 3, gate)
            revision, _, scored = stale.receive("scored")
            self.assertEqual(revision, 1)
            _, accepted = bootstrap(db, config, "peer", 2, actual=initial.planned, read=True)
            self.assertEqual(accepted["status"], "recorded")
            self.assertEqual(db.execute("SELECT revision FROM fixture_sessions").fetchone(), (2,))
            fresh_intent, current = prepare(db, config, 3, "current-probe")
            old_cost = next(cost for m, b, cost in scored if (m, b) == (
                initial.planned.model_id, initial.planned.backend_id))
            new_cost = next(c.cost_usd for c in current.candidates if (c.model_id, c.backend_id) == (
                initial.planned.model_id, initial.planned.backend_id))
            self.assertAlmostEqual(old_cost, .0019645)
            self.assertAlmostEqual(new_cost, .003364)
            before = f.authority_state(db)
            gate.set()
            self.assertEqual(stale.receive("result")[0], (409, "stale_snapshot"))
            self.assertEqual(f.authority_state(db), before)
            self.assertIsNone(db.execute("SELECT 1 FROM receipt_decisions WHERE request_id='stale'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM fixture_pending").fetchone())
            # A fresh score on revision two is admissible, not a global outage.
            self.assertEqual(f.tx(db, issue, binding, 3, key, fresh_intent, "current-generation"), fresh_intent.plan)
            self.assertEqual(db.execute("SELECT expected_rev FROM fixture_pending").fetchone(), (2,))

    def test_complete_immutable_image_rejects_malformed_and_same_revision_drift(self):
        with fixture() as config:
            binding, key, router, req = config
            _, db = self.fresh("altered-image")
            initial, _ = bootstrap(db, config, "initial", 0)
            original, old_decision = prepare(db, config, 1, "old")
            self.assertIs(type(original.capture.policy_image), bytes)
            original_image = json.loads(original.capture.policy_image)
            self.assertEqual(original.capture.revision, 1)
            before = f.snapshot(db)
            for key_field, value in (("ewma_hits", float("nan")), ("turns_seen", True)):
                with self.subTest(key_field=key_field):
                    # Adversarial input to this trusted test object, not an
                    # imported database or a supported serialization format.
                    malformed = dict(original_image, **{key_field: value})
                    image = replace(original.capture, policy_image=json.dumps(malformed).encode("utf-8"))
                    with self.assertRaises(OutcomeLedgerError) as err:
                        score(db, router, req, image)
                    self.assertEqual((err.exception.status, err.exception.code), (400, "invalid_capture"))
                    self.assertEqual(f.tx(db, issue, binding, 1, key, replace(original, capture=image),
                                          "generation-old"), (400, "invalid_capture"))
                    self.assertEqual(f.snapshot(db), before)

            # Valid-but-altered cache image with unchanged incarnation and
            # revision. Actual detached pricing observes the altered EWMA.
            changed = dict(original_image, ewma_hits=.9, ewma_total=.9, observed_cache_hit_rate=1.)
            altered = replace(original.capture, policy_image=f.encode(changed))
            altered_intent, altered_decision = score(db, router, req, altered)
            def cost(decision):
                return next(c.cost_usd for c in decision.candidates if (c.model_id, c.backend_id) == (
                    initial.planned.model_id, initial.planned.backend_id))
            self.assertAlmostEqual(cost(old_decision), .0019645)
            self.assertAlmostEqual(cost(altered_decision), .00151)
            self.assertEqual(altered.revision, original.capture.revision)
            authority = f.authority_state(db)
            self.assertEqual(f.tx(db, issue, binding, 2, key, altered_intent, "generation-old"),
                             (409, "stale_snapshot"))
            self.assertEqual(f.authority_state(db), authority)
            self.assertEqual(db.execute("SELECT watermark FROM receipt_meta").fetchone(), (2,))
            self.assertIsNone(db.execute("SELECT 1 FROM receipt_decisions WHERE request_id='old'").fetchone())
            fresh, _ = prepare(db, config, 2, "fresh")
            self.assertEqual(f.tx(db, issue, binding, 2, key, fresh, "generation-fresh"), fresh.plan)
            self.assertEqual(db.execute("SELECT expected_rev FROM fixture_pending").fetchone(), (1,))

    def test_defensive_stored_same_revision_image_mismatch(self):
        with fixture() as config:
            binding, key, _, _ = config
            _, db = self.fresh("defensive-image")
            bootstrap(db, config, "initial", 0)
            original, _ = prepare(db, config, 1, "old")
            # Deliberately inject a different *valid* image without changing
            # incarnation or revision. This cannot arise through the fixture's
            # normal CAS/write flow; it is not a tamper-recovery procedure.
            data = json.loads(original.capture.policy_image)
            data.update(ewma_hits=.9, ewma_total=.9, observed_cache_hit_rate=1.)
            db.execute("UPDATE fixture_sessions SET payload=? WHERE sid=?", (f.encode(data), key))
            before = f.authority_state(db)
            self.assertEqual(f.tx(db, issue, binding, 2, key, original, "generation-old"),
                             (409, "stale_snapshot"))
            self.assertEqual(f.authority_state(db), before)
            self.assertIsNone(db.execute("SELECT 1 FROM fixture_pending").fetchone())

    def test_absence_to_present_refuses_then_fresh_rescore(self):
        with fixture() as config:
            binding, key, _, _ = config
            _, db = self.fresh("absence")
            stale, _ = prepare(db, config, 0, "stale-cold")
            self.assertIsNone(stale.capture.incarnation)
            bootstrap(db, config, "peer", 1)
            before = f.authority_state(db)
            self.assertEqual(f.tx(db, issue, binding, 2, key, stale, "stale-generation"),
                             (409, "stale_snapshot"))
            self.assertEqual(f.authority_state(db), before)
            fresh, _ = prepare(db, config, 2, "fresh")
            self.assertEqual(f.tx(db, issue, binding, 2, key, fresh, "fresh-generation"), fresh.plan)
            self.assertEqual(db.execute("SELECT expected_inc,expected_rev FROM fixture_pending").fetchone(),
                             ("generation-peer", 1))

    def test_exact_expiry_and_recreated_incarnation(self):
        with fixture() as config:
            binding, key, _, _ = config
            _, db = self.fresh("expiry")
            bootstrap(db, config, "initial", 0)
            stale, _ = prepare(db, config, f.SESSION_TTL - 1, "stale")
            self.assertEqual(f.tx(db, issue, binding, f.SESSION_TTL, key, stale, "generation-stale"),
                             (409, "session_expired"))
            self.assertIsNone(f.image(db, key))
            self.assertIsNone(db.execute("SELECT 1 FROM fixture_pending").fetchone())
            bootstrap(db, config, "recreated", f.SESSION_TTL)
            self.assertEqual(db.execute("SELECT incarnation,revision FROM fixture_sessions").fetchone(),
                             ("generation-recreated", 1))
            before = f.authority_state(db)
            self.assertEqual(f.tx(db, issue, binding, f.SESSION_TTL + 1, key, stale, "generation-stale"),
                             (409, "stale_snapshot"))
            self.assertEqual(f.authority_state(db), before)
            self.assertIsNone(db.execute("SELECT 1 FROM receipt_decisions WHERE request_id='stale'").fetchone())
            fresh, _ = prepare(db, config, f.SESSION_TTL + 1, "fresh-after-recreation")
            self.assertEqual(f.tx(db, issue, binding, f.SESSION_TTL + 1, key, fresh, "fresh-generation"), fresh.plan)
            self.assertEqual(db.execute("SELECT expected_inc,expected_rev FROM fixture_pending").fetchone(),
                             ("generation-recreated", 1))

    def test_two_spawned_scored_absent_races_duplicate_and_busy(self):
        for same in (True, False):
            with self.subTest(same=same), fixture() as config:
                path, db = self.fresh("race-" + str(same))
                gate = self.ctx.Event()
                a = self.start(path, "one", 0, 1, gate)
                b = self.start(path, "one" if same else "two", 0, 1, gate)
                self.assertIsNone(a.receive("scored")[0])
                self.assertIsNone(b.receive("scored")[0])
                self.assertEqual(db.execute("SELECT count(*) FROM receipt_decisions").fetchone(), (0,))
                gate.set()
                results = [a.receive("result")[0], b.receive("result")[0]]
                self.assertEqual(sum(isinstance(x, IssuedDecision) for x in results), 1)
                self.assertIn((409, "request_already_issued" if same else "session_busy"), results)
                self.assertEqual(db.execute("SELECT count(*) FROM receipt_decisions").fetchone(), (1,))
                self.assertEqual(db.execute("SELECT count(*) FROM fixture_pending").fetchone(), (1,))

    def test_crash_mid_insertion_and_after_commit_before_ack(self):
        for pause in ("before_pending", "after_commit"):
            with self.subTest(pause=pause), fixture() as config:
                binding, key, _, _ = config
                path, db = self.fresh(pause)
                original, _ = prepare(db, config, 0, "lost")
                gate = self.ctx.Event()
                child = self.start(path, "lost", 0, 1, gate, pause=pause)
                self.assertIsNone(child.receive("scored")[0])
                gate.set()
                self.assertTrue(child.reached.wait(30))
                visible = 0 if pause == "before_pending" else 1
                # Another real connection sees neither partial insertion,
                # or a fully committed plan+reservation, before killing child.
                self.assertEqual(db.execute("SELECT count(*) FROM receipt_decisions").fetchone(), (visible,))
                self.assertEqual(db.execute("SELECT count(*) FROM fixture_pending").fetchone(), (visible,))
                child.kill()
                # Open a fresh independent connection after death, rather than
                # relying only on the connection that observed the transaction.
                db = f.connect(path)
                self.addCleanup(db.close)
                self.assertEqual(db.execute("SELECT count(*) FROM receipt_decisions").fetchone(), (visible,))
                self.assertEqual(db.execute("SELECT count(*) FROM fixture_pending").fetchone(), (visible,))
                if not visible:
                    intent, _ = prepare(db, config, 2, "lost")
                    self.assertEqual(f.tx(db, issue, binding, 2, key, intent, "generation-lost"), intent.plan)
                else:
                    before = f.authority_state(db)
                    # Existing #199 fixture remains unchanged and still fails
                    # closed with its session-busy precedence while pending.
                    self.assertEqual(f.tx(db, f.stage_plan, binding, 2, original.plan, key, "generation-lost"),
                                     (409, "session_busy"))
                    self.assertEqual(f.authority_state(db), before)
                    self.assertEqual(f.tx(db, issue, binding, 2, key, original, "generation-lost"),
                                     (409, "request_already_issued"))
                    self.assertEqual(f.authority_state(db), before)
                    self.assertEqual(f.tx(db, capture, binding, 2, key, "lost"), (409, "request_already_issued"))
                    self.assertEqual(f.tx(db, capture, binding, 2, key, "other"), (409, "session_busy"))
                    # Pending expiration alone does not release request deduplication.
                    self.assertEqual(f.tx(db, f.stage_plan, binding, 1 + f.PENDING_TTL, original.plan, key,
                                          "generation-lost"), (409, "request_already_issued"))
                    self.assertEqual(f.tx(db, capture, binding, 1 + f.PENDING_TTL, key, "lost"),
                                     (409, "request_already_issued"))
                    self.assertIsNone(db.execute("SELECT 1 FROM fixture_pending").fetchone())
                    fresh, _ = prepare(db, config, 1 + f.PENDING_TTL, "other")
                    self.assertEqual(f.tx(db, issue, binding, 1 + f.PENDING_TTL, key, fresh, "generation-other"), fresh.plan)

    def test_scope_binding_prevents_cross_database_intent_reuse(self):
        with fixture("one") as cfg1:
            _, db1 = self.fresh("tenant-one")
            intent1, _ = prepare(db1, cfg1, 0, "same")
            self.assertEqual(f.tx(db1, issue, cfg1[0], 0, cfg1[1], intent1, "same-generation"), intent1.plan)
        with fixture("two") as cfg2:
            _, db2 = self.fresh("tenant-two")
            before = f.snapshot(db2)
            self.assertEqual(f.tx(db2, issue, cfg2[0], 1, cfg2[1], intent1, "same-generation"),
                             (404, "decision_not_found"))
            self.assertEqual(f.snapshot(db2), before)
            intent2, _ = prepare(db2, cfg2, 1, "same")
            before = f.snapshot(db2)
            # Deliberately malformed/private binding or key witnesses are not
            # accepted just because their shape or plan request ID matches.
            for altered in (replace(intent2.capture, binding=replace(cfg2[0], epoch_tag=f.tag("wrong-epoch"))),
                            replace(intent2.capture, binding=replace(cfg2[0], config_tag=f.tag("wrong-config"))),
                            replace(intent2.capture, key=f.sid("other-session"))):
                with self.subTest(altered=altered):
                    self.assertEqual(f.tx(db2, issue, cfg2[0], 1, cfg2[1], replace(intent2, capture=altered),
                                          "same-generation"), (404, "decision_not_found"))
                    self.assertEqual(f.snapshot(db2), before)
            for malformed in (replace(intent2, capture=replace(intent2.capture, revision=1)),
                              replace(intent2, plan=replace(intent2.plan, request_id="other"))):
                self.assertEqual(f.tx(db2, issue, cfg2[0], 1, cfg2[1], malformed, "same-generation"),
                                 (400, "invalid_capture"))
                self.assertEqual(f.snapshot(db2), before)
            # Even a matching intent/binding pair cannot select an already
            # initialized database with a different persisted epoch/config.
            wrong = replace(cfg2[0], epoch_tag=f.tag("wrong-epoch"))
            with patch.object(f, "BIND", wrong):
                with self.assertRaises(f.store._StoreUnavailable):
                    f.tx(db2, issue, wrong, 1, cfg2[1], replace(intent2, capture=replace(intent2.capture, binding=wrong)),
                         "same-generation")
            self.assertEqual(f.snapshot(db2), before)
            self.assertEqual(f.tx(db2, issue, cfg2[0], 1, cfg2[1], intent2, "same-generation"), intent2.plan)
            self.assertEqual(intent1.plan, intent2.plan)  # isolated synthetic symbolic IDs


if __name__ == "__main__":
    unittest.main()
