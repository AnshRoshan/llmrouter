"""Actual typed receipt storage, local SQLite only; no coordinator or provider."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import multiprocessing as mp
import sqlite3
import tempfile
import unittest
from pathlib import Path

from llmrouter.outcomes import FeedbackEvent, OutcomeLedger, OutcomeLedgerError, RoutePair
from llmrouter import _receipt_store as store


def _tag(name):
    # Invented fixture tags, not deployed keys or authenticated identities.
    return hashlib.sha256(("synthetic-receipts:" + name).encode()).digest()


BINDING = store._Binding(_tag("scope"), _tag("epoch"), _tag("config"), ttl_ticks=10,
                         max_decisions=2, max_pairs=3, max_attempts=3)
A = RoutePair("example-é", "local-a")
B = RoutePair("example-e\u0301", "local-a")  # distinct exact authorized string
C = RoutePair("example-other", "local-b")
UNAUTHORIZED = RoutePair(A.model_id, C.backend_id)


def _connect(path, timeout=2):
    db = sqlite3.connect(path, isolation_level=None, timeout=timeout)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


def _tx(db, fn, *args):
    db.execute("BEGIN IMMEDIATE")
    try:
        result = fn(db, *args)
    except OutcomeLedgerError as exc:
        # Normal policy refusal after a valid clock may commit its maintenance;
        # a public response would only be emitted after this commit succeeds.
        db.commit()
        return exc.status, exc.code
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()
        return result


def _payload(plan, name="event", attempt="attempt", pair=A, latency=1):
    return {"request_id": plan.request_id, "decision_id": plan.decision_id,
            "event_id": name, "attempt_id": attempt, "actual": pair.to_payload(),
            "outcome": "succeeded", "usage": {"input_tokens": 5, "output_tokens": 2,
                                                "cache_read_tokens": 3, "cache_write_tokens": 0},
            "latency_ms": latency}


def _counts(db):
    return (*[db.execute("SELECT count(*) FROM " + name).fetchone()[0]
              for name in ("receipt_decisions", "receipt_attempts")],
            db.execute("SELECT watermark FROM receipt_meta").fetchone()[0])


def _worker(path, binding, now, payload, pipe, barrier=None, pause=None):
    db = _connect(path)
    try:
        if barrier is not None:
            barrier.wait(20)
        db.execute("BEGIN IMMEDIATE")
        try:
            receipt = store._stage_attempt(db, binding, now, payload)
            result = ("receipt", receipt.replayed)
        except OutcomeLedgerError as exc:
            result = ("refused", exc.status, exc.code)
        except BaseException:
            db.rollback()
            raise
        if pause == "before_commit":
            pipe.send(("barrier", pause))  # synthetic test barrier, not an ack
            if pipe.recv() != "continue":
                raise AssertionError("invalid test barrier")
        db.commit()
        if pause == "after_commit":
            pipe.send(("barrier", pause))
            if pipe.recv() != "continue":
                raise AssertionError("invalid test barrier")
        pipe.send(("done", result))
    finally:
        db.close()
        pipe.close()


class _Worker:
    def __init__(self, ctx, path, binding, now, payload, *, barrier=None, pause=None):
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(target=_worker, args=(path, binding, now, payload, child, barrier, pause))
        try:
            self.process.start()
        except BaseException:
            self.pipe.close()
            raise
        finally:
            child.close()

    def receive(self):
        if not self.pipe.poll(30):
            raise AssertionError("fixture worker unavailable")
        return self.pipe.recv()

    def result(self):
        kind, value = self.receive()
        assert kind == "done"
        self.process.join(15)
        assert self.process.exitcode == 0
        return value

    def kill_at(self, pause):
        assert self.receive() == ("barrier", pause)
        self.process.kill()
        self.process.join(15)
        assert self.process.exitcode is not None and self.process.exitcode != 0

    def close(self):
        if self.process.is_alive():
            self.process.kill()
        self.process.join(10)
        self.pipe.close()
        assert not self.process.is_alive()


class ReceiptStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="llmrouter-normalized-receipts-")
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "receipts.sqlite")
        self.db = _connect(self.path)
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",))
        _tx(self.db, store._initialize, BINDING)
        self.clock = 0
        # The real existing in-memory ledger is an independent semantic oracle
        # for the same normalized typed decision/attempt IDs and outcomes.
        self.ledger = OutcomeLedger(ttl_s=10, max_attempts=3, clock=lambda: self.clock)
        self.plan = self._plan("request-one")

    def _plan(self, request):
        return self.ledger.issue("scope-one", request_id=request, planned=A,
                                 authorized_pairs=(A, B, C))

    def _stage(self, plan=None, now=0):
        return _tx(self.db, store._stage_decision, BINDING, now, self.plan if plan is None else plan)

    def _attempt(self, payload=None, now=1):
        return _tx(self.db, store._stage_attempt, BINDING, now,
                   _payload(self.plan) if payload is None else payload)

    def _oracle(self, payload, now):
        self.clock = now
        try:
            return self.ledger.record("scope-one", payload)
        except OutcomeLedgerError as exc:
            return exc.status, exc.code

    def test_real_typed_plan_attempt_and_semantic_replay_after_reopen(self):
        self.assertEqual(self._stage(), self.plan)
        original = _payload(self.plan)
        typed = FeedbackEvent.from_payload(original)
        self.assertEqual(self._attempt(typed), self._oracle(typed, 1))
        # Reopen the DB on a distinct connection; accepted normalized data not
        # Python object identity or an in-process event index is authoritative.
        other = _connect(self.path)
        self.addCleanup(other.close)
        equivalent = dict(reversed(list(original.items())))
        equivalent["latency_ms"] = 1.0
        equivalent["usage"] = dict(reversed(list(original["usage"].items())))
        self.assertEqual(_tx(other, store._stage_attempt, BINDING, 2, equivalent),
                         self._oracle(equivalent, 2))
        # Omitted optional counter versus explicit zero, and NFC/NFD route
        # strings both authorized: preserve exact accepted event identity.
        missed = {**original, "usage": {**original["usage"], "cache_miss_tokens": 0}}
        changed = {**original, "actual": B.to_payload()}
        for conflict in (missed, changed):
            self.assertEqual(_tx(other, store._stage_attempt, BINDING, 2, conflict),
                             (409, "event_conflict"))
            self.assertEqual(self._oracle(conflict, 2), (409, "event_conflict"))
        minus_zero = _payload(self.plan, "zero", "zero-try", latency=-0.0)
        self.assertEqual(_tx(other, store._stage_attempt, BINDING, 3, minus_zero), self._oracle(minus_zero, 3))
        self.assertEqual(self._attempt({**minus_zero, "latency_ms": 0}, 3),
                         self._oracle({**minus_zero, "latency_ms": 0}, 3))
        self.assertEqual(_counts(other), (1, 2, 3))

    def test_scoped_request_event_and_attempt_uniqueness_and_capacity(self):
        self.assertEqual(self._stage(), self.plan)
        self.assertEqual(self._stage(), (409, "request_already_issued"))
        same_id = replace(self.plan, request_id="different")
        self.assertEqual(self._stage(same_id), (409, "decision_conflict"))
        p2 = self._plan("request-two")
        p3 = self._plan("request-three")
        self.assertEqual(self._stage(p2), p2)
        self.assertEqual(self._stage(p3), (503, "ledger_capacity"))
        self.assertFalse(self._attempt().replayed)
        # Existing in-memory protocol semantics: event id scoped across live
        # decisions; attempt id only unique *within* its decision.
        self.assertEqual(self._attempt(_payload(p2), 2), (409, "event_conflict"))
        self.assertFalse(self._attempt(_payload(p2, "event-two"), 2).replayed)
        self.assertEqual(self._attempt(_payload(self.plan, "new-event"), 2), (409, "attempt_conflict"))
        self.assertEqual(self._attempt(_payload(self.plan, "new-event", "new-try", pair=UNAUTHORIZED), 2),
                         (409, "unauthorized_pair"))
        wrong = {**_payload(self.plan), "request_id": "wrong-request"}
        self.assertEqual(self._attempt(wrong, 2), (409, "request_conflict"))
        for i in (2, 3):
            self.assertFalse(self._attempt(_payload(self.plan, f"event-{i}", f"try-{i}"), 3).replayed)
        self.assertEqual(self._attempt(_payload(self.plan, "full", "full-try"), 3), (409, "attempt_capacity"))
        self.assertTrue(self._attempt(now=3).replayed)  # replay works at capacity
        self.assertEqual(_counts(self.db), (2, 4, 3))  # no eviction on pressure
        # Different operator scope uses another deliberately empty store.
        scope2 = replace(BINDING, scope_tag=_tag("other-scope"))
        isolated = _connect(str(Path(self.path).with_name("other.sqlite")))
        self.addCleanup(isolated.close)
        _tx(isolated, store._initialize, scope2)
        self.assertEqual(_tx(isolated, store._stage_attempt, scope2, 1, _payload(self.plan)),
                         (404, "decision_not_found"))
        self.assertEqual(_tx(isolated, store._stage_decision, scope2, 1, self.plan), self.plan)
        self.assertFalse(_tx(isolated, store._stage_attempt, scope2, 1, _payload(self.plan)).replayed)
        self.assertEqual(_counts(isolated), (1, 1, 1))

    def test_expiry_maintenance_commit_and_no_resurrection(self):
        self._stage()
        self._attempt()
        self.assertTrue(self._attempt(now=9).replayed)
        self.assertEqual(_counts(self.db), (1, 1, 9))
        self.assertEqual(self._attempt(now=10), (404, "decision_not_found"))
        self.assertEqual(_counts(self.db), (0, 0, 10))
        other = _connect(self.path)
        self.addCleanup(other.close)
        with self.assertRaisesRegex(store._StoreUnavailable, "clock_invalid"):
            _tx(other, store._stage_attempt, BINDING, 9, _payload(self.plan))
        self.assertEqual(_counts(other), (0, 0, 10))
        new = replace(self.plan, decision_id="new-decision")
        self.assertEqual(_tx(other, store._stage_decision, BINDING, 10, new), new)
        # The owner must mint a genuinely fresh decision ID, never restage
        # an expired ID. The old event cannot bind to the new decision even
        # with the same request/event/attempt IDs available after retention.
        self.assertEqual(_tx(other, store._stage_attempt, BINDING, 10, _payload(self.plan)),
                         (404, "decision_not_found"))
        self.assertFalse(_tx(other, store._stage_attempt, BINDING, 10, _payload(new)).replayed)
        self.assertEqual(_counts(other), (1, 1, 10))  # retention, not forever

    def test_scope_epoch_config_and_known_bad_input_never_overwrite(self):
        self._stage()
        before = tuple(self.db.iterdump())
        for binding in (replace(BINDING, scope_tag=_tag("wrong")),
                        replace(BINDING, epoch_tag=_tag("reboot")),
                        replace(BINDING, config_tag=_tag("new-config")),
                        replace(BINDING, max_attempts=2)):
            with self.assertRaisesRegex(store._StoreUnavailable, "binding_mismatch"):
                _tx(self.db, store._stage_attempt, binding, 9, _payload(self.plan))
        for now in (-1, True, 1.0, 2**53 - 10):
            with self.assertRaisesRegex(store._StoreUnavailable, "clock_invalid"):
                _tx(self.db, store._stage_attempt, BINDING, now, _payload(self.plan))
        for payload in ({**_payload(self.plan), "latency_ms": None},
                        {**_payload(self.plan), "private_session_ref": "synthetic-private-marker"}):
            self.assertEqual(self._attempt(payload), (400, "invalid_feedback"))
        for plan in (replace(self.plan, learning_ref="private-marker"),
                     replace(self.plan, authorized_pairs=(B,)),
                     replace(self.plan, authorized_pairs=(A, B, C, B))):
            self.assertEqual(self._stage(plan), (400, "invalid_plan"))
        with self.assertRaisesRegex(store._StoreUnavailable, "not_empty"):
            _tx(self.db, store._initialize, BINDING)
        self.assertEqual(tuple(self.db.iterdump()), before)
        # Accessed stored rows retain only opaque wire/route IDs and declared
        # tags, not raw prompts, private refs, credentials or unknown fields.
        self.assertNotIn("private-marker", "\n".join(before))

    def test_explicit_transaction_and_outer_rollback_all_records(self):
        with self.assertRaisesRegex(store._StoreUnavailable, "requires_transaction"):
            store._stage_decision(self.db, BINDING, 0, self.plan)
        extra = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(extra.close)
        extra.execute("BEGIN IMMEDIATE")  # foreign keys off
        try:
            with self.assertRaisesRegex(store._StoreUnavailable, "requires_transaction"):
                store._stage_decision(extra, BINDING, 0, self.plan)
        finally:
            extra.rollback()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.assertEqual(store._stage_decision(self.db, BINDING, 0, self.plan), self.plan)
            self.assertFalse(store._stage_attempt(self.db, BINDING, 0, _payload(self.plan)).replayed)
            self.assertTrue(self.db.in_transaction)
            other = _connect(self.path)
            self.addCleanup(other.close)
            self.assertEqual(_counts(other), (0, 0, -1))  # no partial visible writes
        finally:
            self.db.rollback()
        self.assertEqual(_counts(other), (0, 0, -1))
        self.assertEqual(self._stage(), self.plan)
        self.assertFalse(self._attempt().replayed)
        fresh = _connect(str(Path(self.path).with_name("new.sqlite")))
        self.addCleanup(fresh.close)
        fresh.execute("BEGIN IMMEDIATE")
        store._initialize(fresh, BINDING)
        self.assertTrue(fresh.in_transaction)
        fresh.rollback()
        self.assertIsNone(fresh.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone())

    def test_malformed_and_oversized_accessed_rows_fail_closed(self):
        self._stage()
        self._attempt()
        before = tuple(self.db.iterdump())
        original_plan = self.db.execute("SELECT payload FROM receipt_decisions").fetchone()[0]
        original_attempt = self.db.execute("SELECT payload FROM receipt_attempts").fetchone()[0]
        plan = json.loads(original_plan)
        attempt = json.loads(original_attempt)
        corruptions = (
            ("receipt_decisions", b'{"decision_id":"private-marker",' + original_plan[1:]),
            ("receipt_decisions", json.dumps({**plan, "request_id": "wrong"}).encode()),
            ("receipt_decisions", json.dumps({**plan, "authorized_pairs": [plan["planned"]]*65}).encode()),
            ("receipt_decisions", b"x"*(store._MAX_PLAN_BYTES + 1)),
            ("receipt_attempts", b'\xff'),
            ("receipt_attempts", b'{"attempt_id":"private-marker",' + original_attempt[1:]),
            ("receipt_attempts", json.dumps({**attempt, "attempt_id": "wrong"}).encode()),
            ("receipt_attempts", json.dumps({**attempt, "actual": UNAUTHORIZED.to_payload()}).encode()),
            ("receipt_attempts", b"x"*(store._MAX_ATTEMPT_BYTES + 1)),
        )
        # Simulated malformed store, not a claim of tamper-proofing or recovery.
        for table, raw in corruptions:
            with self.subTest(table=table, size=len(raw)):
                self.db.execute("PRAGMA ignore_check_constraints=ON")
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self.db.execute("UPDATE " + table + " SET payload=?", (raw,))
                    with self.assertRaisesRegex(store._StoreUnavailable, "^receipt_store_invalid_row$"):
                        store._stage_attempt(self.db, BINDING, 2, _payload(self.plan))
                finally:
                    self.db.rollback()
                    self.db.execute("PRAGMA ignore_check_constraints=OFF")
                self.assertEqual(tuple(self.db.iterdump()), before)
        # Count guard applies even to a replay against a malformed oversized
        # per-decision store (rather than admitting because the ID exists).
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for i in range(BINDING.max_attempts):
                self.db.execute("INSERT INTO receipt_attempts VALUES(?,?,?,?)",
                                (f"corrupt-{i}", self.plan.decision_id, f"corrupt-{i}", original_attempt))
            with self.assertRaisesRegex(store._StoreUnavailable, "^receipt_store_invalid_row$"):
                store._stage_attempt(self.db, BINDING, 2, _payload(self.plan))
        finally:
            self.db.rollback()
        self.assertEqual(tuple(self.db.iterdump()), before)
        self.assertTrue(self._attempt(now=2).replayed)

    def test_corrupt_counts_or_sizes_refused_before_expiry_cascade(self):
        binding = replace(BINDING, max_attempts=1)
        # Simulated corruption committed using a separate explicit setup, not
        # attacker-controlled database input or a supported repair mechanism.
        for corruption in ("over-cap", "orphan", "oversize-plan", "oversize-attempt", "stale-deadline"):
            with self.subTest(corruption=corruption):
                db = _connect(str(Path(self.path).with_name(corruption + ".sqlite")))
                self.addCleanup(db.close)
                _tx(db, store._initialize, binding)
                _tx(db, store._stage_decision, binding, 0, self.plan)
                _tx(db, store._stage_attempt, binding, 1, _payload(self.plan))
                raw = db.execute("SELECT payload FROM receipt_attempts").fetchone()[0]
                # Per-decision cap violation is possible without changing
                # the schema or disabling FK/check constraints. Only orphan
                # and oversized-row corruption need explicit CHECK bypasses.
                if corruption == "orphan":
                    db.execute("PRAGMA foreign_keys=OFF")
                if corruption.startswith("oversize-"):
                    db.execute("PRAGMA ignore_check_constraints=ON")
                db.execute("BEGIN IMMEDIATE")
                if corruption in ("over-cap", "orphan"):
                    did = self.plan.decision_id if corruption == "over-cap" else "not-issued"
                    db.execute("INSERT INTO receipt_attempts VALUES(?,?,?,?)",
                               ("extra-event", did, "extra-attempt", raw))
                elif corruption == "oversize-plan":
                    db.execute("UPDATE receipt_decisions SET payload=?", (b"x"*(store._MAX_PLAN_BYTES+1),))
                elif corruption == "oversize-attempt":
                    db.execute("UPDATE receipt_attempts SET payload=?", (b"x"*(store._MAX_ATTEMPT_BYTES+1),))
                else:
                    db.execute("UPDATE receipt_decisions SET deadline=1")
                db.commit()
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA ignore_check_constraints=OFF")
                before = tuple(db.iterdump())
                for now in (9, 10):
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        with self.assertRaisesRegex(store._StoreUnavailable, "^receipt_store_invalid_row$"):
                            store._stage_attempt(db, binding, now, _payload(self.plan))
                        # Refuse BEFORE watermark/prune, even at exact deadline;
                        # no silently cleaned corruption or partial maintenance.
                        self.assertEqual(tuple(db.iterdump()), before)
                    finally:
                        db.rollback()
                    self.assertEqual(tuple(db.iterdump()), before)

    def test_valid_full_store_expires_and_rejects_old_event(self):
        p2 = self._plan("request-two")
        for plan in (self.plan, p2):
            self.assertEqual(self._stage(plan), plan)
        for plan in (self.plan, p2):
            for i in range(BINDING.max_attempts):
                self.assertFalse(self._attempt(_payload(plan, f"event-{plan.request_id}-{i}", f"try-{i}"), 1).replayed)
        self.assertEqual(_counts(self.db), (2, 6, 1))
        event = _payload(self.plan, "event-request-one-0", "try-0")
        self.assertTrue(self._attempt(event, 9).replayed)
        self.assertEqual(self._attempt(event, 10), (404, "decision_not_found"))
        self.assertEqual(_counts(self.db), (0, 0, 10))

    def test_due_bounded_malformed_payload_is_not_replayed_but_can_expire(self):
        self._stage()
        self._attempt()
        # Bounded malformed JSON isn't accepted from a live row. Due rows need
        # not be decoded: they are discarded under the fixed retention rule.
        self.db.execute("UPDATE receipt_attempts SET payload=?", (b"{bad",))
        with self.assertRaisesRegex(store._StoreUnavailable, "^receipt_store_invalid_row$"):
            self._attempt(now=9)
        self.assertEqual(_counts(self.db), (1, 1, 1))
        self.assertEqual(self._attempt(now=10), (404, "decision_not_found"))
        self.assertEqual(_counts(self.db), (0, 0, 10))

    def _worker(self, now, payload, **kwargs):
        worker = _Worker(mp.get_context("spawn"), self.path, BINDING, now, payload, **kwargs)
        self.addCleanup(worker.close)
        return worker

    def test_two_process_semantic_replay_race_and_conflict(self):
        self._stage()
        ctx = mp.get_context("spawn")
        barrier = ctx.Barrier(2)
        p = _payload(self.plan)
        w1 = self._worker(1, p, barrier=barrier)
        w2 = self._worker(1, {**p, "latency_ms": 1.0}, barrier=barrier)
        self.assertEqual(sorted((w1.result(), w2.result())), [("receipt", False), ("receipt", True)])
        self.assertEqual(_counts(self.db), (1, 1, 1))
        barrier = ctx.Barrier(2)
        p = _payload(self.plan, "conflicting", "next")
        w3 = self._worker(2, p, barrier=barrier)
        w4 = self._worker(2, {**p, "actual": B.to_payload()}, barrier=barrier)
        self.assertEqual(sorted((w3.result(), w4.result())),
                         [("receipt", False), ("refused", 409, "event_conflict")])
        self.assertEqual(_counts(self.db), (1, 2, 2))

    def test_two_process_lock_interruption_before_and_after_commit(self):
        self._stage()
        payload = _payload(self.plan)
        first = self._worker(1, payload, pause="before_commit")
        self.assertEqual(first.receive(), ("barrier", "before_commit"))
        self.assertEqual(_counts(self.db), (1, 0, 0))  # reader sees pre-transaction state
        contender = _connect(self.path, timeout=0.1)
        self.addCleanup(contender.close)
        with self.assertRaises(sqlite3.OperationalError):
            contender.execute("BEGIN IMMEDIATE")
        self.assertFalse(contender.in_transaction)
        first.process.kill()
        first.process.join(15)
        self.assertIsNotNone(first.process.exitcode)
        self.assertNotEqual(first.process.exitcode, 0)
        self.assertEqual(_counts(contender), (1, 0, 0))
        second = self._worker(1, payload, pause="after_commit")
        second.kill_at("after_commit")
        self.assertEqual(_counts(contender), (1, 1, 1))
        third = self._worker(2, {**payload, "latency_ms": 1.0})
        self.assertEqual(third.result(), ("receipt", True))
        self.assertEqual(_counts(contender), (1, 1, 2))


if __name__ == "__main__":
    unittest.main()
