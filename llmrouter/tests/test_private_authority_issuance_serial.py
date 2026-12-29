"""Test-only #121 committed issuance identity witness on one never-restored DB.

The serial and labels are synthetic, not a production ID, clock or backup API.
No existing fixture schema is upgraded and no real dispatch is performed.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import multiprocessing as mp
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import test_private_authority_final_transaction as f
import test_private_authority_issuance_cas as cas
from llmrouter.outcomes import OutcomeLedgerError

SERIAL_CAP = 3  # intentionally tiny, not a production counter range
VERSION = 1
REQUEST = "same-logical-request"
ATTEMPT = "same-symbolic-attempt"
FINAL = "same-symbolic-final"


@contextmanager
def fixture(scope="one", session=None):
    # Different synthetic configuration for a freshly initialized database.
    with cas.fixture(scope) as (old_binding, key, router, req):
        binding = replace(old_binding, config_tag=f.tag("issuance-serial-test-v1"))
        if session is not None:
            key = f.sid(session)
            req = replace(req, session_id=key.removeprefix("sid:"))
            assert req.sticky_key() == key
            assert req.prompt_fingerprint() == f.META["prompt_fp"]
            assert req.invalidators_fingerprint() == f.META["invalidators_hash"]
        with patch.object(f, "BIND", binding):
            yield binding, key, router, req


def initialize(db):
    # Existing #198/#199/#208 databases are never imported or extended.
    f.initialize(db)
    db.execute("""CREATE TABLE fixture_issuance_serial (
        singleton INTEGER PRIMARY KEY, version INTEGER NOT NULL, allocated INTEGER NOT NULL)""")
    db.execute("INSERT INTO fixture_issuance_serial VALUES(1,?,0)", (VERSION,))


def read_serial(db):
    # The row is intentionally retained when all receipt/session rows expire.
    # Bounded scalar validation, not authenticated database integrity.
    try:
        rows = db.execute(f"SELECT {f.intcol('singleton')},{f.intcol('version')},"
                          f"{f.intcol('allocated')} FROM fixture_issuance_serial LIMIT 2").fetchall()
    except sqlite3.Error:
        raise f.store._StoreUnavailable("fixture_serial_invalid") from None
    if (len(rows) != 1 or rows[0][:2] != (1, VERSION) or type(rows[0][2]) is not int
            or not 0 <= rows[0][2] <= SERIAL_CAP):
        raise f.store._StoreUnavailable("fixture_serial_invalid")
    return rows[0][2]


def decision_label(serial):
    return f"synthetic-decision-serial-{serial}"


def generation_label(serial):
    return f"synthetic-generation-serial-{serial}"


def issue(db, binding, tick, key, intent, fault=lambda: None):
    f.store._require_transaction(db)
    serial = read_serial(db)
    if serial == SERIAL_CAP:
        # Unavailable, never wrap, reset, free a live receipt, or bypass CAS.
        raise f.store._StoreUnavailable("fixture_serial_exhausted")
    allocated = serial + 1
    # The caller still owns the transaction; this substitution is private
    # fixture metadata, not a new wire ID convention or a scoring input.
    plan = replace(intent.plan, decision_id=decision_label(allocated))
    staged = cas.issue(db, binding, tick, key, replace(intent, plan=plan), generation_label(allocated))
    if staged != plan or db.execute("UPDATE fixture_issuance_serial SET allocated=? "
                                    "WHERE singleton=1 AND version=? AND allocated=?",
                                    (allocated, VERSION, serial)).rowcount != 1:
        raise f.store._StoreUnavailable("fixture_serial_invalid")
    # A successful plan, pending generation and serial are still provisional.
    # Ordinary CAS refusals above never advance the serial; unexpected failure
    # here rolls all three back through the existing outer transaction owner.
    try:
        fault()
    except OutcomeLedgerError:
        # This injection is after all three writes, not a real admission
        # refusal. Do not let f.tx commit its maintenance-only refusal path.
        raise f.store._StoreUnavailable("fixture_serial_poststage_failure") from None
    return staged


def counts(db):
    return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
        "receipt_decisions", "receipt_attempts", "fixture_pending", "fixture_sessions", "fixture_finals"))


def worker(path, request, read_tick, issue_tick, gate, reached, pipe, pause, session):
    try:
        with fixture(session=session) as config:
            binding, key, _, _ = config
            db = f.connect(path)
            try:
                intent, _ = cas.prepare(db, config, read_tick, request)
                # No provisional allocated decision ID is ever sent.
                pipe.send(("scored", intent.capture.incarnation))
                if not gate.wait(30):
                    os._exit(85)

                def stop_without_ack():
                    reached.set()
                    if pipe.poll(30):
                        pipe.recv()
                    os._exit(86)

                def before_commit():
                    if pause == "before_commit":
                        stop_without_ack()

                result = f.tx(db, issue, binding, issue_tick, key, intent, before_commit)
                if pause == "after_commit":
                    stop_without_ack()
                pipe.send(("result", result))
            finally:
                db.close()
    except BaseException as exc:
        pipe.send(("error", repr(exc)))
        raise
    finally:
        pipe.close()


class Worker:
    def __init__(self, ctx, path, request, read_tick, issue_tick, pause=None, session=None):
        self.gate, self.reached = ctx.Event(), ctx.Event()
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(target=worker, args=(path, request, read_tick, issue_tick,
                                                        self.gate, self.reached, child, pause, session))
        self.process.start()
        child.close()

    def receive(self, label):
        assert self.pipe.poll(30), "worker did not report"
        result = self.pipe.recv()
        assert result[0] == label, result
        return result[1]

    def ack(self):
        self.gate.set()
        result = self.receive("result")
        self.process.join(10)
        assert self.process.exitcode == 0
        return result

    def kill_before_reply(self):
        self.process.kill()
        self.process.join(10)
        assert self.process.exitcode is not None and self.process.exitcode != 0
        # Process is joined and no acknowledgement was received. EOF is fine;
        # an already-buffered plan response would invalidate this witness.
        if self.pipe.poll():
            try:
                unexpected = self.pipe.recv()
            except EOFError:
                pass
            else:
                raise AssertionError(f"unexpected fixture response: {unexpected!r}")

    def close(self):
        if self.process.is_alive():
            self.process.kill()
        self.process.join(10)
        self.pipe.close()


class PrivateIssuanceSerial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="llmrouter-issuance-serial-")
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.ctx = mp.get_context("spawn")

    def fresh(self, name):
        path = str(self.folder / (name + ".sqlite"))
        db = self.reopen(path)
        f.tx(db, initialize)
        return path, db

    def reopen(self, path):
        db = f.connect(path)
        self.addCleanup(db.close)
        return db

    def start(self, path, request, read_tick, issue_tick, pause=None, session=None):
        child = Worker(self.ctx, path, request, read_tick, issue_tick, pause, session)
        self.addCleanup(child.close)
        self.assertIsNone(child.receive("scored"))
        return child

    def assert_issued(self, db, plan, serial):
        self.assertEqual(plan.decision_id, decision_label(serial))
        self.assertEqual(read_serial(db), serial)
        self.assertEqual(db.execute("SELECT did,generation FROM fixture_pending").fetchone(),
                         (decision_label(serial), generation_label(serial)))

    def test_distinct_committed_ids_after_restart_and_exact_retention(self):
        with fixture() as config:
            binding, key, _, _ = config
            path, db = self.fresh("retention")
            first = self.start(path, REQUEST, 0, 0).ack()
            self.assert_issued(db, first, 1)
            self.assertIn(f.B, first.authorized_pairs)
            old_attempt = f.attempt(first, f.B, ATTEMPT)
            old_attempt["usage"].update(input_tokens=0, cache_read_tokens=1000, cache_miss_tokens=0)
            self.assertFalse(f.tx(db, f.stage_attempt, binding, 1, old_attempt).replayed)
            old_final = f.final(first, ATTEMPT, FINAL)
            self.assertEqual(f.tx(db, f.stage_final, binding, 1, old_final)[0]["status"], "bootstrapped")
            self.assertEqual(f.image(db, key).observed_cache_hit_rate, 1.0)
            self.assertEqual(counts(db), (1, 1, 0, 1, 1))

            # A distinct spawned process initializes nothing. Its capture at
            # the exact decision deadline commits expiry of ALL retained rows.
            deadline = binding.ttl_ticks
            second_worker = self.start(path, REQUEST, deadline, deadline)
            self.assertEqual(counts(db), (0, 0, 0, 0, 0))
            self.assertEqual(read_serial(db), 1)
            second = second_worker.ack()
            self.assert_issued(db, second, 2)
            self.assertNotEqual(first.decision_id, second.decision_id)
            self.assertEqual(first.request_id, second.request_id)
            before = f.authority_state(db)
            self.assertEqual(f.tx(db, f.stage_attempt, binding, deadline + 1, old_attempt),
                             (404, "decision_not_found"))
            self.assertEqual(f.tx(db, f.stage_final, binding, deadline + 1, old_final),
                             (404, "decision_not_found"))
            self.assertEqual(f.authority_state(db), before)
            self.assertEqual(read_serial(db), 2)
            self.assertIsNone(f.image(db, key))
            # Retention is not forever: valid new exact decision receipts may
            # use the same symbolic event/attempt/final IDs and learn once.
            fresh_attempt = f.attempt(second, second.planned, ATTEMPT)
            fresh_final = f.final(second, ATTEMPT, FINAL)
            self.assertFalse(f.tx(db, f.stage_attempt, binding, deadline + 1, fresh_attempt).replayed)
            self.assertEqual(f.tx(db, f.stage_final, binding, deadline + 1, fresh_final)[0]["status"],
                             "bootstrapped")
            state = f.image(db, key)
            self.assertEqual((state.pinned_model, state.pinned_backend),
                             (second.planned.model_id, second.planned.backend_id))
            self.assertEqual((state.turns_seen, state.observed_cache_hit_rate), (1, 0.0))
            self.assertEqual(db.execute("SELECT incarnation,revision FROM fixture_sessions").fetchone(),
                             (generation_label(2), 1))
            before = f.authority_state(db)
            # Delayed old receipts still cannot bind after the new decision
            # has itself used the same symbolic event/attempt/final IDs.
            self.assertEqual(f.tx(db, f.stage_attempt, binding, deadline + 2, old_attempt),
                             (404, "decision_not_found"))
            self.assertEqual(f.tx(db, f.stage_final, binding, deadline + 2, old_final),
                             (404, "decision_not_found"))
            self.assertEqual(f.authority_state(db), before)
            self.assertTrue(f.tx(db, f.stage_final, binding, deadline + 2, fresh_final)[0]["replayed"])
            self.assertEqual(f.authority_state(db), before)
            self.assertEqual(read_serial(db), 2)

    def test_independently_admitted_sessions_serialize_distinct_ids(self):
        # Two genuinely eligible requests, not just one same-session winner.
        # Both score outside the write lock before either is allowed to issue.
        with fixture():
            path, db = self.fresh("two-sessions")
            a = self.start(path, "request-a", 0, 1, session="session-a")
            b = self.start(path, "request-b", 0, 1, session="session-b")
            self.assertEqual(read_serial(db), 0)
            self.assertEqual(counts(db), (0, 0, 0, 0, 0))
            a.gate.set()
            b.gate.set()
            plans = (a.ack(), b.ack())
            self.assertEqual({p.decision_id for p in plans}, {decision_label(1), decision_label(2)})
            self.assertEqual({p.request_id for p in plans}, {"request-a", "request-b"})
            self.assertEqual(read_serial(db), 2)
            self.assertEqual(counts(db), (2, 0, 2, 0, 0))
            expected_pending = set()
            for name, plan in zip(("session-a", "session-b"), plans):
                serial = 1 if plan.decision_id == decision_label(1) else 2
                expected_pending.add((f.sid(name), plan.decision_id, generation_label(serial)))
            self.assertEqual(set(db.execute("SELECT sid,did,generation FROM fixture_pending")), expected_pending)
            self.assertEqual(set(db.execute("SELECT request_id,decision_id FROM receipt_decisions")),
                             {(p.request_id, p.decision_id) for p in plans})

    def test_serial_plan_pending_share_precommit_rollback_and_lost_ack_boundary(self):
        for pause in ("before_commit", "after_commit"):
            with self.subTest(pause=pause), fixture() as config:
                binding, key, _, _ = config
                path, db = self.fresh(pause)
                outstanding, _ = cas.prepare(db, config, 0, REQUEST)
                child = self.start(path, REQUEST, 0, 1, pause)
                child.gate.set()
                self.assertTrue(child.reached.wait(30))
                committed = int(pause == "after_commit")
                self.assertEqual(read_serial(db), committed)
                self.assertEqual(counts(db), (committed, 0, committed, 0, 0))
                child.kill_before_reply()
                reopened = self.reopen(path)
                self.assertEqual(read_serial(reopened), committed)
                self.assertEqual(counts(reopened), (committed, 0, committed, 0, 0))
                if not committed:
                    # Reusing a rolled-back serial is safe in this witness:
                    # no provisional ID was ever acknowledged or dispatched.
                    fresh, _ = cas.prepare(reopened, config, 2, REQUEST)
                    self.assert_issued(reopened, f.tx(reopened, issue, binding, 2, key, fresh), 1)
                else:
                    before = f.authority_state(reopened)
                    self.assertEqual(f.tx(reopened, issue, binding, 2, key, outstanding),
                                     (409, "request_already_issued"))
                    self.assertEqual(f.authority_state(reopened), before)
                    self.assertEqual(read_serial(reopened), 1)
                    self.assertEqual(reopened.execute("SELECT watermark FROM receipt_meta").fetchone(), (2,))
                    # No attempt is fabricated for the lost plan ACK. After
                    # exact decision expiry the next committed ID is distinct.
                    deadline = 1 + binding.ttl_ticks
                    next_intent, _ = cas.prepare(reopened, config, deadline, REQUEST)
                    self.assertEqual(counts(reopened), (0, 0, 0, 0, 0))
                    self.assert_issued(reopened, f.tx(reopened, issue, binding, deadline, key, next_intent), 2)

    def test_poststage_fault_is_not_a_committable_policy_refusal(self):
        with fixture() as config:
            binding, key, _, _ = config
            _, db = self.fresh("poststage-fault")
            intent, _ = cas.prepare(db, config, 0, REQUEST)
            before = f.snapshot(db)
            for error, expected, message in (
                    (OutcomeLedgerError(409, "fixture-injected-refusal"),
                     f.store._StoreUnavailable, "fixture_serial_poststage_failure"),
                    (RuntimeError("fixture-injected-failure"), RuntimeError, "fixture-injected-failure")):
                with self.subTest(error=type(error).__name__):
                    def fault():
                        # The serial, decision and reservation actually exist
                        # provisionally when the synthetic exception is raised.
                        self.assertTrue(db.in_transaction)
                        self.assertEqual(read_serial(db), 1)
                        self.assertEqual(counts(db), (1, 0, 1, 0, 0))
                        raise error
                    with self.assertRaisesRegex(expected, message):
                        f.tx(db, issue, binding, 1, key, intent, fault)
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(f.snapshot(db), before)
                    self.assertEqual(read_serial(db), 0)
            # A fresh retry can safely mint the never-committed serial.
            fresh, _ = cas.prepare(db, config, 1, REQUEST)
            self.assert_issued(db, f.tx(db, issue, binding, 1, key, fresh), 1)

    def test_exhaustion_survives_retention_and_reopen(self):
        with fixture() as config:
            binding, key, _, _ = config
            path, db = self.fresh("exhaustion")
            for serial in range(1, SERIAL_CAP + 1):
                now = (serial - 1) * binding.ttl_ticks
                intent, _ = cas.prepare(db, config, now, REQUEST)
                self.assertEqual(counts(db), (0, 0, 0, 0, 0))
                self.assert_issued(db, f.tx(db, issue, binding, now, key, intent), serial)
            now = SERIAL_CAP * binding.ttl_ticks
            intent, _ = cas.prepare(db, config, now, REQUEST)
            self.assertEqual(counts(db), (0, 0, 0, 0, 0))
            for connection in (db, self.reopen(path)):
                before = f.snapshot(connection)
                with self.assertRaisesRegex(f.store._StoreUnavailable, "fixture_serial_exhausted"):
                    f.tx(connection, issue, binding, now, key, intent)
                self.assertEqual(f.snapshot(connection), before)
                self.assertEqual(read_serial(connection), SERIAL_CAP)

    def test_invalid_serial_binding_or_old_schema_fail_closed(self):
        with fixture() as config:
            binding, key, _, _ = config
            for label, mutation in (("missing-table", "DROP TABLE fixture_issuance_serial"),
                    ("missing-row", "DELETE FROM fixture_issuance_serial"),
                    ("version", "UPDATE fixture_issuance_serial SET version=2"),
                    ("type", "UPDATE fixture_issuance_serial SET allocated='not-an-integer'"),
                    ("underflow", "UPDATE fixture_issuance_serial SET allocated=-1"),
                    ("overflow", "UPDATE fixture_issuance_serial SET allocated=4"),
                    ("extra", "INSERT INTO fixture_issuance_serial VALUES(2,1,0)")):
                with self.subTest(label=label):
                    _, db = self.fresh(label)
                    intent, _ = cas.prepare(db, config, 0, REQUEST)
                    # Deliberate inconsistent test metadata, not a supported
                    # repair or general database tamper-detection procedure.
                    db.execute(mutation)
                    before = f.snapshot(db)
                    with self.assertRaisesRegex(f.store._StoreUnavailable, "fixture_serial_invalid"):
                        f.tx(db, issue, binding, 1, key, intent)
                    self.assertEqual(f.snapshot(db), before)
            _, db = self.fresh("binding")
            intent, _ = cas.prepare(db, config, 0, REQUEST)
            before = f.snapshot(db)
            for wrong in (replace(binding, scope_tag=f.tag("other-scope")),
                          replace(binding, epoch_tag=f.tag("other-epoch")),
                          replace(binding, config_tag=f.tag("other-config"))):
                altered = replace(intent, capture=replace(intent.capture, binding=wrong))
                with patch.object(f, "BIND", wrong), self.assertRaises(f.store._StoreUnavailable):
                    f.tx(db, issue, wrong, 1, key, altered)
                self.assertEqual(f.snapshot(db), before)

        # A previous #208 fixture is deliberately never upgraded in place.
        with cas.fixture():
            old = self.reopen(str(self.folder / "old.sqlite"))
            f.tx(old, f.initialize)
            before = f.snapshot(old)
        with fixture():
            with self.assertRaises(f.store._StoreUnavailable):
                f.tx(old, initialize)
            self.assertEqual(f.snapshot(old), before)

    def test_older_consistent_copy_can_reuse_serial_not_rollback_detection(self):
        with fixture() as config:
            binding, key, _, _ = config
            _, db = self.fresh("original")
            initial, _ = cas.prepare(db, config, 0, "initial")
            self.assert_issued(db, f.tx(db, issue, binding, 0, key, initial), 1)
            now = binding.ttl_ticks
            next_intent, _ = cas.prepare(db, config, now, REQUEST)
            self.assertEqual(counts(db), (0, 0, 0, 0, 0))
            # Deliberately take one consistent older *disposable* snapshot.
            # This models the unsupported same-binding rollback boundary, not
            # instructions to restore an operational authority database.
            path = str(self.folder / "older-copy.sqlite")
            copy = self.reopen(path)
            self.assertFalse(db.in_transaction)
            db.backup(copy)
            self.assertEqual(read_serial(copy), 1)
            acknowledged = f.tx(db, issue, binding, now, key, next_intent)
            self.assert_issued(db, acknowledged, 2)
            before = f.authority_state(db)
            # A later synthetic tick and internally consistent older file
            # cannot establish anti-rollback. The serial repeats under the
            # same binding. Do not mistake this negative control for recovery.
            reopened = self.reopen(path)
            restored, _ = cas.prepare(reopened, config, now + binding.ttl_ticks, REQUEST)
            repeated = f.tx(reopened, issue, binding, now + binding.ttl_ticks, key, restored)
            self.assert_issued(reopened, repeated, 2)
            self.assertEqual(repeated.decision_id, acknowledged.decision_id)
            self.assertEqual(db.execute("SELECT generation FROM fixture_pending").fetchone(),
                             reopened.execute("SELECT generation FROM fixture_pending").fetchone())
            self.assertEqual(f.authority_state(db), before)


if __name__ == "__main__":
    unittest.main()
