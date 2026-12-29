"""TEST-ONLY #121 SQLite transaction experiment; not a router/storage adapter.

Synthetic, already-validated receipt input only: no provider, attempt ledger,
delivery attestation, HTTP, production key/clock/migration, or durability claim.
Atomic, at-most-once application of each accepted eligible receipt during its
retention window; zero state changes can be valid. Tests use local processes
and injected integer time.
"""
from __future__ import annotations

import hashlib
import hmac
import multiprocessing as mp
import os
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

PENDING, DECISION, SESSION = 3, 12, 5
CAP = 4
# Fixed test domain, not a production secret or an authentication mechanism.
FIXTURE_KEY = b"llmrouter-121-only-invented-fixture-key"
MAX_NOW = 10**9
SCHEMA = """
CREATE TABLE meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1), watermark INTEGER NOT NULL);
INSERT INTO meta VALUES (1,0);
CREATE TABLE states (
    scope TEXT NOT NULL, session TEXT NOT NULL, incarnation TEXT NOT NULL,
    version INTEGER NOT NULL, turns INTEGER NOT NULL, deadline INTEGER NOT NULL,
    PRIMARY KEY(scope,session));
CREATE TABLE decisions (
    scope TEXT NOT NULL, decision TEXT NOT NULL, request TEXT NOT NULL, session TEXT NOT NULL,
    basis_inc TEXT, basis_version INTEGER, deadline INTEGER NOT NULL,
    PRIMARY KEY(scope,decision), UNIQUE(scope,request));
CREATE TABLE pending (
    scope TEXT NOT NULL, session TEXT NOT NULL, decision TEXT NOT NULL, deadline INTEGER NOT NULL,
    PRIMARY KEY(scope,session), FOREIGN KEY(scope,decision)
    REFERENCES decisions(scope,decision) ON DELETE CASCADE);
CREATE TABLE receipts (
    scope TEXT NOT NULL, event TEXT NOT NULL, decision TEXT NOT NULL,
    succeeds INTEGER NOT NULL CHECK(succeeds IN (0,1)), result TEXT NOT NULL,
    PRIMARY KEY(scope,event), UNIQUE(scope,decision), FOREIGN KEY(scope,decision)
    REFERENCES decisions(scope,decision) ON DELETE CASCADE);
"""

class Refused(Exception):
    pass

def tag(domain: str, *values: str) -> str:
    # All fixture inputs are bounded ASCII; NUL framing cannot collide.
    for v in values:
        if type(v) is not str or not 1 <= len(v) <= 64 or not v.isascii() or not v.isalnum():
            raise Refused("invalid_fixture_id")
    return hmac.digest(FIXTURE_KEY, b"\0".join(x.encode("ascii") for x in (domain, *values)),
                       hashlib.sha256).hex()

def connect(path: str):
    # A local rollback journal and FULL synchronous are exercised below; no
    # power-loss, network filesystem, remote backend or cross-runtime claim.
    db = sqlite3.connect(path, isolation_level=None, timeout=1.0)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db

def initialize(path: str):
    db = connect(path)
    try:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        db.executescript(SCHEMA)
    finally:
        db.close()

def new_id():
    return uuid.uuid4().hex

def transaction(db, now, work, pause):
    if type(now) is not int or not 0 <= now <= MAX_NOW:
        raise Refused("invalid_clock")
    db.execute("BEGIN IMMEDIATE")
    try:
        if now < db.execute("SELECT watermark FROM meta").fetchone()[0]:
            raise Refused("clock_rollback")
        # Watermark, dependent expiry and accepted transition are atomic.
        db.execute("UPDATE meta SET watermark=?", (now,))
        for table in ("pending", "states", "decisions"):  # static table names
            db.execute("DELETE FROM " + table + " WHERE deadline<=?", (now,))
        # Valid-clock expiry/watermark maintenance must survive a normal policy
        # refusal. Rolling back the entire transaction on an expired receipt
        # would allow a later older clock to resurrect that decision.
        db.execute("SAVEPOINT transition_changes")
        try:
            result = work()
        except Refused:
            # Discard only unaccepted operation changes, including any partial
            # state/receipt writes. Do not report the refusal until maintenance
            # has committed. A failed commit remains an unavailable transition.
            db.execute("ROLLBACK TO transition_changes")
            db.execute("RELEASE transition_changes")
            db.commit()
            raise
        db.execute("RELEASE transition_changes")
        pause("before_commit")
        db.commit()
        pause("after_commit")
        return result
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise

def state(db, scope, session):
    return db.execute("SELECT incarnation,version,turns,deadline FROM states "
                      "WHERE scope=? AND session=?", (scope, session)).fetchone()

def basis(row):
    return row[:2] if row is not None else (None, None)

def issue(db, scope, now, logical_session, request, expected, pause):
    sk = tag("session", scope, logical_session)
    # The scoped request token is synthetic host-owned opaque material.
    tag("validate", request)
    def work():
        if db.execute("SELECT 1 FROM decisions WHERE scope=? AND request=?", (scope, request)).fetchone():
            raise Refused("duplicate_request")
        if db.execute("SELECT 1 FROM pending WHERE scope=? AND session=?", (scope, sk)).fetchone():
            raise Refused("busy_session")
        if db.execute("SELECT count(*) FROM decisions WHERE scope=?", (scope,)).fetchone()[0] >= CAP:
            raise Refused("capacity")
        if basis(state(db, scope, sk)) != expected:
            raise Refused("stale_snapshot")
        decision = new_id()
        db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
                   (scope, decision, request, sk, *expected, now + DECISION))
        db.execute("INSERT INTO pending VALUES(?,?,?,?)",
                   (scope, sk, decision, now + PENDING))
        return ("issued", decision)
    return transaction(db, now, work, pause)

def accept(db, scope, now, decision, request, event, succeeds, pause):
    # In this toy model the event is already trusted/validated by its caller.
    # In real architecture, this is not sufficient evidence of final delivery.
    for v in (decision, request, event):
        tag("validate", v)
    if type(succeeds) is not bool:
        raise Refused("invalid_receipt")
    def work():
        row = db.execute("SELECT request,session,basis_inc,basis_version FROM decisions "
                         "WHERE scope=? AND decision=?", (scope, decision)).fetchone()
        if row is None:
            raise Refused("unknown")
        if row[0] != request:
            raise Refused("request_conflict")
        prior = db.execute("SELECT decision,succeeds,result FROM receipts WHERE scope=? AND event=?",
                           (scope, event)).fetchone()
        if prior:
            if prior[:2] != (decision, int(succeeds)):
                raise Refused("event_conflict")
            return ("replayed", prior[2])
        if db.execute("SELECT 1 FROM receipts WHERE scope=? AND decision=?", (scope, decision)).fetchone():
            raise Refused("decision_final_conflict")
        _, sk, inc, version = row
        # Compare-and-delete this specific reservation; never consume a newer one.
        released = db.execute("DELETE FROM pending WHERE scope=? AND session=? AND decision=?",
                              (scope, sk, decision)).rowcount
        if released != 1:
            result = "stale_generation"
        elif not succeeds:
            result = "no_application"
        elif basis(state(db, scope, sk)) != (inc, version):
            result = "stale_basis"
        elif inc is None:
            db.execute("INSERT INTO states VALUES(?,?,?,?,?,?)",
                       (scope, sk, new_id(), 1, 1, now + SESSION))
            result = "applied"
        else:
            changed = db.execute("UPDATE states SET version=version+1,turns=turns+1,deadline=? "
                                 "WHERE scope=? AND session=? AND incarnation=? AND version=? AND deadline>?",
                                 (now + SESSION, scope, sk, inc, version, now)).rowcount
            if changed != 1:
                raise AssertionError("CAS under writer lock")
            result = "applied"
        # The receipt and conditional state result have one commit boundary.
        db.execute("INSERT INTO receipts VALUES(?,?,?,?,?)",
                   (scope, event, decision, int(succeeds), result))
        return ("accepted", result)
    return transaction(db, now, work, pause)

def inspect(db, scope, logical_session):
    sk = tag("session", scope, logical_session)
    row = state(db, scope, sk)
    counts = tuple(db.execute("SELECT count(*) FROM " + table + " WHERE scope=?",
                              (scope,)).fetchone()[0]
                   for table in ("decisions", "pending", "receipts"))
    # Raw database rows for this synthetic fixture, to prove rollback/TTL
    # effects; this is not a storage API or production read contract.
    return row, counts, db.execute("SELECT watermark FROM meta").fetchone()[0]

def worker(path, scope_name, pipe, barrier):
    scope = tag("scope", scope_name)
    db = connect(path)
    try:
        pipe.send(("ready", os.getpid()))
        while True:
            try:
                op, args, synchronize, pause_kind = pipe.recv()
            except EOFError:  # parent disconnected; no more fixture commands
                break
            if op == "stop":
                break
            if synchronize:
                barrier.wait(20)
            def pause(kind):
                if kind == pause_kind:
                    pipe.send(("barrier", kind))
                    if pipe.recv() != "continue":
                        raise AssertionError("bad fixture barrier")
            try:
                if op == "issue":
                    result = issue(db, scope, *args, pause)
                elif op == "accept":
                    result = accept(db, scope, *args, pause)
                elif op == "inspect":
                    result = inspect(db, scope, *args)
                elif op == "prune":
                    result = transaction(db, *args, lambda: "pruned", pause)
                else:
                    raise AssertionError("unknown fixture operation")
            except Refused as exc:
                result = ("refused", str(exc))
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise
                result = ("refused", "unavailable")
            pipe.send(("result", result))
    finally:
        db.close()
        pipe.close()

class LocalWorker:
    def __init__(self, ctx, path, scope, barrier):
        self.pipe, child = ctx.Pipe()
        self.process = None
        try:
            self.process = ctx.Process(target=worker, args=(path, scope, child, barrier))
            self.process.start()
            child.close()
            if self.receive() != ("ready", self.process.pid):
                raise AssertionError("worker readiness failed")
        except BaseException:
            # A failed constructor is never registered with addCleanup.
            # Stop/join its own child and close both pipe endpoints here.
            self._finish(force=True)
            raise
        finally:
            child.close()
    def receive(self):
        if not self.pipe.poll(30):
            raise AssertionError("worker did not respond")
        return self.pipe.recv()
    def send(self, op, *args, synchronize=False, pause=None):
        self.pipe.send((op, args, synchronize, pause))
    def result(self):
        kind, value = self.receive()
        if kind != "result":
            raise AssertionError((kind, value))
        return value
    def call(self, op, *args):
        self.send(op, *args)
        return self.result()
    def kill(self, pause_kind):
        assert self.receive() == ("barrier", pause_kind)
        self.process.kill()
        self.process.join(15)
        assert not self.process.is_alive() and self.process.exitcode != 0
        self.pipe.close()
    def _finish(self, *, force):
        try:
            process = self.process
            if process is None or process.pid is None:
                return  # constructor failed before start
            if process.is_alive():
                if force:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                else:
                    try:
                        self.send("stop")
                    except (OSError, EOFError):
                        pass  # pipe already broken/closed, still join or kill
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join(10)
            if process.is_alive():
                raise AssertionError("fixture child did not terminate")
        finally:
            self.pipe.close()
    def close(self):
        self._finish(force=False)

class TransactionProof(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="llmrouter-receipt-proof-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "proof.sqlite")
        initialize(self.path)
        self.ctx = mp.get_context("spawn")
        self.barrier = self.ctx.Barrier(3)
        self.a = self.start("A")
        self.b = self.start("A")
        self.assertNotEqual(self.a.process.pid, self.b.process.pid)
    def start(self, scope):
        w = LocalWorker(self.ctx, self.path, scope, self.barrier)
        # unittest runs registered cleanup even on setUp failure, LIFO:
        # all started workers join before the temporary DB is removed.
        self.addCleanup(w.close)
        return w
    def plan(self, w, now, req, session="S", expected=(None, None)):
        status, decision = w.call("issue", now, session, req, expected)
        self.assertEqual(status, "issued", decision)
        return decision
    def final(self, w, now, decision, req, event, succeeds=True):
        return w.call("accept", now, decision, req, event, succeeds)
    def test_worker_cleanup_after_closed_parent_pipe(self):
        self.a.pipe.close()
        self.a.close()
        self.assertFalse(self.a.process.is_alive())
        self.assertEqual(self.a.process.exitcode,0)
        # Closing one pipe does not disturb the other worker or database.
        self.assertEqual(self.b.call("inspect","S"), (None,(0,0,0),0))
    def test_concurrent_duplicate_busy_and_generation_cas(self):
        self.a.send("issue", 0, "S", "R", (None, None), synchronize=True)
        self.b.send("issue", 0, "S", "R", (None, None), synchronize=True)
        self.barrier.wait(20)
        results = (self.a.result(), self.b.result())
        self.assertEqual(sorted(x[0] for x in results), ["issued","refused"])
        self.assertIn(("refused","duplicate_request"), results)
        first = next(x[1] for x in results if x[0] == "issued")
        self.assertEqual(self.final(self.b, 0, first, "R", "E"), ("accepted","applied"))
        snapshot = self.a.call("inspect","S")[0]
        self.assertEqual(snapshot[1:], (1,1,SESSION))
        self.assertEqual(self.a.call("issue", 0,"S","STALE",(None,None)), ("refused","stale_snapshot"))
        for worker_, req in ((self.a,"R2"),(self.b,"R3")):
            worker_.send("issue", 1, "S", req, basis(snapshot), synchronize=True)
        self.barrier.wait(20)
        results = (self.a.result(), self.b.result())
        self.assertEqual(sorted(x[0] for x in results), ["issued","refused"])
        self.assertIn(("refused","busy_session"), results)
        self.assertEqual(self.b.call("inspect","S")[1], (2,1,1))
    def test_scope_isolation_and_conflicting_receipts(self):
        other = self.start("B")
        one = self.plan(self.a,0,"R")
        two = self.plan(other,0,"R")
        self.assertEqual(self.final(other,0,one,"R","E"), ("refused","unknown"))
        self.assertEqual(self.final(self.b,0,one,"R","E"), ("accepted","applied"))
        self.assertEqual(self.final(other,0,two,"R","E"), ("accepted","applied"))
        self.assertEqual(self.final(self.a,1,one,"R","E"), ("replayed","applied"))
        self.assertEqual(self.final(self.a,1,one,"R","E",False), ("refused","event_conflict"))
        self.assertEqual(self.final(self.a,1,one,"R","X"), ("refused","decision_final_conflict"))
        for w in (self.a,other):
            self.assertEqual(w.call("inspect","S")[0][1:], (1,1,SESSION))
        new = self.plan(self.a,1,"R2",expected=basis(self.a.call("inspect","S")[0]))
        self.assertEqual(self.final(self.a,1,new,"R2","E"), ("refused","event_conflict"))
        self.assertEqual(self.final(self.b,1,new,"R2","E2"), ("accepted","applied"))
        self.assertEqual(self.a.call("inspect","S")[0][1:], (2,2,1+SESSION))
        self.assertEqual(other.call("inspect","S")[0][1:], (1,1,SESSION))
    def test_concurrent_receipt_replay_and_conflict(self):
        decision = self.plan(self.a,0,"R")
        for w in (self.a,self.b):
            w.send("accept",1,decision,"R","E",True,synchronize=True)
        self.barrier.wait(20)
        self.assertEqual({self.a.result(),self.b.result()},
                         {("accepted","applied"),("replayed","applied")})
        snapshot = self.a.call("inspect","S")
        self.assertEqual(snapshot[0][1:], (1,1,1+SESSION))
        self.assertEqual(snapshot[1], (1,0,1))
        another = self.plan(self.b,2,"R2",expected=basis(snapshot[0]))
        for w, event in ((self.a,"E2"),(self.b,"E3")):
            w.send("accept",2,another,"R2",event,True,synchronize=True)
        self.barrier.wait(20)
        self.assertEqual({self.a.result(),self.b.result()},
                         {("accepted","applied"),("refused","decision_final_conflict")})
        self.assertEqual(self.a.call("inspect","S")[0][1:], (2,2,2+SESSION))
        self.assertEqual(self.b.call("inspect","S")[1], (2,0,2))
    def test_process_crash_before_commit_then_same_event(self):
        d = self.plan(self.a,0,"R")
        self.a.send("accept",1,d,"R","E",True,pause="before_commit")
        self.a.kill("before_commit")
        self.assertEqual(self.b.call("inspect","S"), (None,(1,1,0),0))
        self.assertEqual(self.final(self.b,1,d,"R","E"), ("accepted","applied"))
        snapshot = self.b.call("inspect","S")
        restarted = self.start("A")
        self.assertEqual(self.final(restarted,1,d,"R","E"), ("replayed","applied"))
        self.assertEqual(restarted.call("inspect","S"), snapshot)
    def test_process_crash_after_commit_before_ack_and_replay(self):
        d = self.plan(self.a,0,"R")
        self.a.send("accept",1,d,"R","E",True,pause="after_commit")
        self.a.kill("after_commit")
        snapshot = self.b.call("inspect","S")
        self.assertEqual(snapshot[0][1:], (1,1,1+SESSION))
        self.assertEqual(snapshot[1:], ((1,0,1),1))
        self.assertEqual(self.final(self.b,2,d,"R","E"), ("replayed","applied"))
        self.assertEqual(self.b.call("inspect","S")[:2], snapshot[:2])
        restarted = self.start("A")
        self.assertEqual(self.final(restarted,2,d,"R","E"), ("replayed","applied"))
        self.assertEqual(restarted.call("inspect","S")[:2], snapshot[:2])
    def test_stale_pending_and_session_expiry(self):
        old = self.plan(self.a,0,"OLD")
        new = self.plan(self.b,PENDING,"NEW")
        self.assertEqual(self.final(self.a,PENDING,old,"OLD","LATE"), ("accepted","stale_generation"))
        self.assertEqual(self.b.call("inspect","S")[1], (2,1,1))
        self.assertEqual(self.final(self.b,PENDING,new,"NEW","E"), ("accepted","applied"))
        expiry = PENDING+SESSION
        basis_ = basis(self.a.call("inspect","S")[0])
        active = self.plan(self.a,expiry-1,"ACTIVE",expected=basis_)
        self.assertEqual(self.final(self.b,expiry,active,"ACTIVE","E2"), ("accepted","stale_basis"))
        self.assertIsNone(self.a.call("inspect","S")[0])
        fresh = self.plan(self.b,expiry,"FRESH")
        self.assertEqual(self.final(self.a,expiry,fresh,"FRESH","E3",False), ("accepted","no_application"))
        self.assertIsNone(self.b.call("inspect","S")[0])
    def test_exact_decision_deadline_refusal_cannot_resurrect(self):
        decision = self.plan(self.a,0,"R")
        self.assertEqual(self.final(self.b,DECISION,decision,"R","E"), ("refused","unknown"))
        self.assertEqual(self.a.call("inspect","S"), (None,(0,0,0),DECISION))
        self.assertEqual(self.final(self.a,1,decision,"R","E"), ("refused","clock_rollback"))
        restarted = self.start("A")
        self.assertEqual(self.final(restarted,1,decision,"R","E"), ("refused","clock_rollback"))
        self.assertEqual(self.final(restarted,DECISION,decision,"R","E"), ("refused","unknown"))
        self.assertEqual(restarted.call("inspect","S"), (None,(0,0,0),DECISION))
    def test_stale_and_capacity_refusals_commit_clock_and_pruning(self):
        first = self.plan(self.a,0,"R")
        self.assertEqual(self.final(self.b,0,first,"R","E"), ("accepted","applied"))
        initial = self.a.call("inspect","S")
        # The session exists, so this intentionally stale absence is refused.
        self.assertEqual(self.b.call("issue",1,"S","STALE",(None,None)), ("refused","stale_snapshot"))
        self.assertEqual(self.a.call("inspect","S")[:2], initial[:2])
        self.assertEqual(self.a.call("inspect","S")[2], 1)
        self.assertEqual(self.final(self.a,0,first,"R","E"), ("refused","clock_rollback"))
        for i in range(1,CAP):
            d = self.plan(self.a,1,"F"+str(i),session="S"+str(i))
            self.assertEqual(self.final(self.b,1,d,"F"+str(i),"J"+str(i),False),
                             ("accepted","no_application"))
        # At the exact independent session boundary, capacity still refuses
        # the proposed new plan; expiry maintenance must nevertheless commit.
        self.assertEqual(self.a.call("issue",SESSION,"S","OVER",(None,None)), ("refused","capacity"))
        self.assertEqual(self.b.call("inspect","S"), (None,(CAP,0,CAP),SESSION))
        self.assertEqual(self.final(self.b,SESSION-1,first,"R","E"), ("refused","clock_rollback"))
        self.assertEqual(self.b.call("inspect","S"), (None,(CAP,0,CAP),SESSION))
    def test_refusal_savepoint_rolls_back_partial_operation_only(self):
        decision = self.plan(self.a,0,"R")
        self.assertEqual(self.final(self.b,0,decision,"R","E"), ("accepted","applied"))
        snapshot = self.a.call("inspect","S")
        db = connect(self.path)
        try:
            def refused_partial_write():
                db.execute("UPDATE states SET turns=999")
                raise Refused("synthetic_policy_refusal")
            with self.assertRaisesRegex(Refused,"synthetic_policy_refusal"):
                transaction(db,1,refused_partial_write,lambda _: None)
            self.assertEqual(self.b.call("inspect","S")[:2],snapshot[:2])
            self.assertEqual(self.b.call("inspect","S")[2],1)
            def unexpected_partial_write():
                db.execute("UPDATE states SET turns=888")
                raise RuntimeError("synthetic_unexpected")
            with self.assertRaisesRegex(RuntimeError,"synthetic_unexpected"):
                transaction(db,2,unexpected_partial_write,lambda _: None)
            # Unexpected faults do not report a normal refusal or accepted
            # observation; this test aborts that transaction completely.
            self.assertEqual(self.b.call("inspect","S")[:2],snapshot[:2])
            self.assertEqual(self.b.call("inspect","S")[2],1)
        finally:
            db.close()
    def test_bounded_retention_clock_and_busy_store(self):
        old_decisions = []
        for i in range(CAP):
            d = self.plan(self.a,0,"R"+str(i),session="S"+str(i))
            old_decisions.append(d)
            self.assertEqual(self.final(self.b,0,d,"R"+str(i),"E"+str(i),False),
                             ("accepted","no_application"))
        self.assertEqual(self.a.call("issue",DECISION-1,"S","OVER",(None,None)), ("refused","capacity"))
        self.assertEqual(self.a.call("inspect","S")[1], (CAP,0,CAP))
        self.assertEqual(self.a.call("prune",DECISION), "pruned")
        self.assertEqual(self.b.call("inspect","S")[1], (0,0,0))
        restarted = self.start("A")
        self.assertEqual(restarted.call("issue",DECISION-1,"S","ROLL",(None,None)), ("refused","clock_rollback"))
        for bad in (True,-1,MAX_NOW+1,1.5):
            self.assertEqual(self.b.call("issue",bad,"S","BAD",(None,None)), ("refused","invalid_clock"))
        self.a.send("issue",DECISION,"S","R0",(None,None),pause="before_commit")
        self.assertEqual(self.a.receive(), ("barrier","before_commit"))
        self.assertEqual(self.b.call("issue",DECISION,"T","LOCKED",(None,None)), ("refused","unavailable"))
        self.a.pipe.send("continue")
        status, generation = self.a.result()
        self.assertEqual(status, "issued")
        self.assertNotEqual(generation, old_decisions[0])
        self.assertEqual(self.final(self.b,DECISION,old_decisions[0],"R0","E0"), ("refused","unknown"))
        self.assertEqual(self.b.call("inspect","S")[1], (1,1,0))
        # Retention is finite: a fresh trusted issuance after expiry may use the
        # same symbolic request/event IDs, but an expired decision never replays.
        self.assertEqual(self.final(self.b,DECISION,generation,"R0","E0"), ("accepted","applied"))
        self.assertEqual(self.a.call("inspect","S")[0][1:], (1,1,DECISION+SESSION))

if __name__ == "__main__":
    unittest.main(verbosity=2)
