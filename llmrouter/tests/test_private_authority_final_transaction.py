"""Disposable, test-only #121 final + session transaction proof.

Real normalized #198 decisions/attempts and SessionPolicy arithmetic, never a
coordinator, store migration, provider, production clock, or storage API.
Fixture owners mint fresh never-restaged decision/generation IDs and inject
test ticks; neither issuance parity nor cross-retention identity is proven.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import math
import multiprocessing as mp
from pathlib import Path
import sqlite3
import tempfile
import unittest

from llmrouter import _receipt_store as store
from llmrouter.affinity import SessionPolicy
from llmrouter.affinity_outcomes import (
    AffinityFinalReceipt, AffinityOutcomeCoordinator, AffinityPlan, _learn_usage,
)
from llmrouter.outcomes import (
    FeedbackEvent, FinalOutcome, FinalReceipt, IssuedDecision,
    OutcomeLedgerError, RoutePair, MAX_SAFE_INTEGER,
)
from llmrouter.types import WorkloadClass, WorkloadSource


def tag(value):
    return hashlib.sha256(("private-authority-fixture:" + value).encode()).digest()


BIND = store._Binding(tag("scope"), tag("epoch"), tag("config-final-fixture"),
                      ttl_ticks=20, max_decisions=8, max_pairs=3, max_attempts=4)
PENDING_TTL, SESSION_TTL, CAP = 5, 8, 3
LIMIT = 4096
A = RoutePair("model-a", "a")
B = RoutePair("model-a", "b")  # same model, different exact deployment
C = RoutePair("model-c", "c")
PAIRS = (A, B, C)
META = {"prompt_fp": "pf2:" + "1" * 32, "invalidators_hash": "iv2:" + "2" * 32,
        "workload": "chat", "source": "explicit_tag", "confidence": .8, "prefix_tokens": 1000}
STATE_FIELDS = ("session_key", "workload", "source", "confidence", "pinned_model",
                "pinned_backend", "pinned_at", "switched_at", "expires_at", "turns_seen",
                "prefix_tokens", "observed_cache_hit_rate", "ewma_hits", "ewma_total",
                "stranded_count", "invalidators_hash", "last_seen", "turns_seen_semantics")
LEARNING = {"missing_usage", "missing_cache_misses", "no_cache_observation", "applied"}


def sid(name):
    return "sid:aff2:" + tag("session-key-" + name).hex()


def check(condition):
    if not condition:
        raise store._StoreUnavailable("fixture_invalid_row")


def idcol(name, optional=False):
    # Column names are fixed test schema identifiers, never user data. Limit
    # returned bytes even when constraints were deliberately bypassed.
    null = f"WHEN {name} IS NULL THEN 0 " if optional else ""
    return (f"CASE {null}WHEN typeof({name})='text' AND "
            f"length(CAST({name} AS BLOB))<=128 THEN {name} END")


def intcol(name, optional=False):
    null = f"WHEN {name} IS NULL THEN '' " if optional else ""
    return f"CASE {null}WHEN typeof({name})='integer' THEN {name} END"


def blobcol(name):
    return f"CASE WHEN typeof({name})='blob' AND length({name}) BETWEEN 1 AND {LIMIT} THEN {name} END"


def validid(value):
    return store._stored_id(value)


def deadline(value, watermark, ttl):
    return type(value) is int and watermark < value <= min(MAX_SAFE_INTEGER, watermark + ttl)


def countint(value, minimum=0):
    return type(value) is int and minimum <= value <= MAX_SAFE_INTEGER


def unit(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def checked_decode(raw):
    try:
        return store._decode(raw, LIMIT)
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        raise store._StoreUnavailable("fixture_invalid_row") from None


def encode(obj):
    # Encode before any authority writes; the outer savepoint also protects
    # ordinary policy refusals if a later fixture operation is rejected.
    return store._encode(obj, LIMIT)


def connect(path, timeout=2):
    db = sqlite3.connect(path, isolation_level=None, timeout=timeout)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


def initialize(db):
    # This is intentionally NOT an upgrade of any already initialized store.
    # One fresh test DB with a distinct config and fixture marker, no migration.
    store._initialize(db, BIND)
    db.execute("CREATE TABLE fixture_marker(version INTEGER PRIMARY KEY, config BLOB NOT NULL)")
    db.execute("INSERT INTO fixture_marker VALUES(1,?)", (BIND.config_tag,))
    db.execute("""CREATE TABLE fixture_pending (
        sid TEXT PRIMARY KEY, did TEXT NOT NULL UNIQUE REFERENCES receipt_decisions(decision_id) ON DELETE CASCADE,
        generation TEXT NOT NULL UNIQUE, deadline INTEGER NOT NULL, expected_inc TEXT, expected_rev INTEGER,
        metadata BLOB NOT NULL)""")
    db.execute("""CREATE TABLE fixture_sessions (
        sid TEXT PRIMARY KEY, incarnation TEXT NOT NULL, revision INTEGER NOT NULL,
        deadline INTEGER NOT NULL, payload BLOB NOT NULL)""")
    db.execute("""CREATE TABLE fixture_finals (
        event_id TEXT PRIMARY KEY, did TEXT NOT NULL UNIQUE REFERENCES receipt_decisions(decision_id) ON DELETE CASCADE,
        winner_event TEXT, payload BLOB NOT NULL, result BLOB NOT NULL)""")


@dataclass(frozen=True)
class Pending:
    sid: str
    did: str
    generation: str
    deadline: int
    expected_inc: str | None
    expected_rev: int | None


@dataclass(frozen=True)
class Image:
    incarnation: str
    revision: int
    policy: SessionPolicy


def policy_payload(policy):
    return {**{name: getattr(policy, name) for name in STATE_FIELDS}, "prompt_fp": META["prompt_fp"]}


def session_image(key, incarnation, revision, expires, raw):
    data = checked_decode(raw)
    check(set(data) == set(STATE_FIELDS) | {"prompt_fp"} and data["session_key"] == key
          and data.pop("prompt_fp") == META["prompt_fp"])
    try:
        data["workload"] = WorkloadClass(data["workload"])
        data["source"] = WorkloadSource(data["source"])
        p = SessionPolicy(**data)
        check(RoutePair(p.pinned_model, p.pinned_backend) in PAIRS)
    except (TypeError, ValueError):
        raise store._StoreUnavailable("fixture_invalid_row") from None
    check(validid(incarnation) and countint(revision, 1)
          and p.workload is WorkloadClass.CHAT and p.source is WorkloadSource.EXPLICIT_TAG
          and p.confidence == META["confidence"] and p.invalidators_hash == META["invalidators_hash"]
          and countint(p.prefix_tokens) and p.prefix_tokens == META["prefix_tokens"] and p.switched_at is None
          and countint(p.stranded_count) and p.stranded_count == 0
          and p.turns_seen_semantics == "recorded" and countint(p.turns_seen, 1)
          and p.turns_seen == revision and p.expires_at == expires
          and all(type(x) in (int, float) and math.isfinite(x) and int(x) == x and
                  0 <= x <= MAX_SAFE_INTEGER for x in (p.pinned_at, p.last_seen, p.expires_at))
          and p.pinned_at <= p.last_seen < p.expires_at
          and p.last_seen + SESSION_TTL == p.expires_at
          and unit(p.ewma_hits) and unit(p.ewma_total)
          and p.ewma_hits <= p.ewma_total
          and ((p.observed_cache_hit_rate is None and p.ewma_hits == p.ewma_total == 0)
               or (p.ewma_total > 0 and unit(p.observed_cache_hit_rate)
                   and p.observed_cache_hit_rate == p.ewma_hits / p.ewma_total)))
    return Image(incarnation, revision, p)


def preflight(db, binding, now):
    """Validate fixture structural bounds before #198 clock/cascade writes."""
    store._require_transaction(db)
    if (type(now) is not int or not 0 <= now <= MAX_SAFE_INTEGER - max(
            binding.ttl_ticks, SESSION_TTL, PENDING_TTL)
            or PENDING_TTL > binding.ttl_ticks):
        raise store._StoreUnavailable("fixture_clock_invalid")
    marker = db.execute("""SELECT version, CASE WHEN typeof(config)='blob' AND
        length(config)=32 THEN config END FROM fixture_marker LIMIT 2""").fetchall()
    check(marker == [(1, BIND.config_tag)] and binding == BIND)
    meta = db.execute(f"SELECT {intcol('watermark')} FROM receipt_meta WHERE singleton=1").fetchone()
    check(meta is not None)
    w = meta[0]
    check(type(w) is int and -1 <= w <= now)
    deadlines = store._bounded_rows(db, binding, w)
    # The fixture deliberately validates its small bounded session images and
    # pending metadata before any expiry writes; these aren't trusted imports.
    sessions = {}
    for key, inc, rev, end, raw in db.execute(f"SELECT {idcol('sid')},{idcol('incarnation')},"
            f"{intcol('revision')},{intcol('deadline')},{blobcol('payload')} FROM fixture_sessions LIMIT ?", (CAP + 1,)):
        key = validid(key)
        check(len(sessions) < CAP and key not in sessions and deadline(end, w, SESSION_TTL))
        sessions[key] = session_image(key, inc, rev, end, raw)
    pending = {}
    seen_tokens = set()
    for key, did, gen, end, inc, rev, raw in db.execute(f"SELECT {idcol('sid')},{idcol('did')},"
            f"{idcol('generation')},{intcol('deadline')},{idcol('expected_inc', optional=True)},"
            f"{intcol('expected_rev', optional=True)},{blobcol('metadata')} FROM fixture_pending LIMIT ?", (CAP + 1,)):
        key, did, gen = validid(key), validid(did), validid(gen)
        check(len(pending) < CAP and did in deadlines and key not in pending and gen not in seen_tokens
              and deadline(end, w, PENDING_TTL) and end <= deadlines[did]
              and checked_decode(raw) == META)
        # SQL NULL only becomes the sentinel; malformed stored strings or
        # type-invalid columns cannot masquerade as expected absence.
        inc = None if inc == 0 else validid(inc)
        check((inc is None and rev == "") or (inc is not None and countint(rev, 1)))
        rev = None if inc is None else rev
        pending[key] = Pending(key, did, gen, end, inc, rev)
        seen_tokens.add(gen)
    finals = set()
    final_decisions = set()
    for eid, did, win, raw, result in db.execute(f"SELECT {idcol('event_id')},{idcol('did')},"
            f"{idcol('winner_event', optional=True)},{blobcol('payload')},{blobcol('result')}"
            " FROM fixture_finals LIMIT ?", (len(deadlines) + 1,)):
        eid, did = validid(eid), validid(did)
        check(len(finals) < len(deadlines) and did in deadlines and eid not in finals
              and did not in final_decisions and type(raw) is bytes and type(result) is bytes
              and (win == 0 or db.execute("SELECT 1 FROM receipt_attempts WHERE event_id=? AND decision_id=?",
                                           (validid(win), did)).fetchone() == (1,)))
        finals.add(eid)
        final_decisions.add(did)
    check(not (final_decisions & {p.did for p in pending.values()}))
    # Uses #198's actual fixed watermark, binding and decision/attempt expiry.
    store._prepare(db, binding, now)
    db.execute("DELETE FROM fixture_pending WHERE deadline<=?", (now,))
    db.execute("DELETE FROM fixture_sessions WHERE deadline<=?", (now,))
    return ({k: v for k, v in sessions.items() if v.policy.expires_at > now},
            {k: p for k, p in pending.items() if p.deadline > now and deadlines[p.did] > now})


@contextmanager
def transition(db):
    db.execute("SAVEPOINT fixture_transition")
    try:
        yield
    except OutcomeLedgerError:
        db.execute("ROLLBACK TO fixture_transition")
        db.execute("RELEASE fixture_transition")
        raise
    else:
        db.execute("RELEASE fixture_transition")
    # Unexpected exceptions deliberately leave rollback to the outer owner.


def stage_plan(db, binding, now, plan, key, generation):
    plan = store._normalized_decision(plan, binding)
    validid(key)
    validid(generation)  # synthetic owner-minted, distinct pending generation
    sessions, pending = preflight(db, binding, now)
    with transition(db):
        # This final-transaction fixture is not an admission-parity proof:
        # duplicate request plus pending session may return session_busy here
        # before #198's request check (the live coordinator orders them differently).
        if key in pending:
            raise OutcomeLedgerError(409, "session_busy")
        if len(pending) >= CAP:
            raise OutcomeLedgerError(503, "affinity_pending_capacity")
        old = sessions.get(key)
        if old is None and len(sessions) + sum(p.expected_inc is None for p in pending.values()) >= CAP:
            raise OutcomeLedgerError(503, "affinity_session_capacity")
        staged = store._stage_decision(db, binding, now, plan)
        db.execute("INSERT INTO fixture_pending VALUES(?,?,?,?,?,?,?)",
                   (key, plan.decision_id, generation, now + PENDING_TTL,
                    old.incarnation if old else None, old.revision if old else None, encode(META)))
        return staged


def stage_attempt(db, binding, now, event):
    event = store._normalize_feedback(event)
    preflight(db, binding, now)
    with transition(db):
        return store._stage_attempt(db, binding, now, event)


def load_winner(db, issued, final):
    if final.served_attempt_id is None:
        return None
    row = db.execute(f"SELECT {idcol('event_id')},{blobcol('payload')} FROM receipt_attempts"
                     " WHERE decision_id=? AND attempt_id=?",
                     (issued.decision_id, final.served_attempt_id)).fetchone()
    if row is None:
        raise OutcomeLedgerError(409, "served_attempt_not_found")
    try:
        event = store._normalize_feedback(checked_decode(row[1]))
    except (TypeError, ValueError, RecursionError, OverflowError, UnicodeError):
        raise store._StoreUnavailable("fixture_invalid_row") from None
    check(event.event_id == validid(row[0]) and event.attempt_id == final.served_attempt_id
          and event.decision_id == issued.decision_id and event.request_id == issued.request_id
          and event.actual in issued.authorized_pairs)
    if event.outcome != "succeeded":
        raise OutcomeLedgerError(409, "served_attempt_not_successful")
    return event


def original_result(receipt, raw):
    data = checked_decode(raw)
    status = data.get("status")
    created = status == "bootstrapped"
    recorded = created or status == "recorded"
    learning = data.get("learning_status")
    check((recorded and receipt.final.outcome == "succeeded" and learning in LEARNING)
          or (not recorded and learning == "not_applied" and
              (status == "stale_generation"
               or (status == "not_succeeded" and receipt.final.outcome != "succeeded")
               or (status in {"expired_session", "session_changed", "route_mismatch"}
                   and receipt.final.outcome == "succeeded"))))
    if recorded:
        # The learning-status classification is determined by the immutable
        # accepted winning usage, independent of any historical/current EWMA.
        # Run the real policy routine on a disposable detached scratch state;
        # never regenerate historical pin, turn, TTL, or mutation flags from
        # current storage. This is a consistency check, not authenticated
        # database integrity or a proof of historical state.
        winner = receipt.served_attempt
        check(winner is not None)
        scratch = SessionPolicy("fixture-result-probe", WorkloadClass.CHAT,
                                WorkloadSource.EXPLICIT_TAG, META["confidence"],
                                winner.actual.model_id, winner.actual.backend_id, 0.0,
                                last_seen=0.0)
        check(learning == _learn_usage(scratch, winner.usage))
    check(type(data.get("replayed")) is bool and type(data.get("turn_recorded")) is bool
          and type(data.get("session_created")) is bool and type(data.get("learning_applied")) is bool
          and data == AffinityFinalReceipt(receipt, status, recorded, created, learning).to_payload())
    return data


def stage_final(db, binding, now, final, fault=lambda phase: None):
    result = FinalOutcome.from_payload(final.to_payload() if isinstance(final, FinalOutcome) else final)
    sessions, pending = preflight(db, binding, now)
    with transition(db):
        issued = store._load_decision(db, binding, result.decision_id, now)
        if result.request_id != issued.request_id:
            raise OutcomeLedgerError(409, "request_conflict")
        existing = db.execute(f"SELECT {idcol('did')},{idcol('winner_event', optional=True)},"
                              f"{blobcol('payload')},{blobcol('result')} FROM fixture_finals WHERE event_id=?",
                              (result.final_event_id,)).fetchone()
        if existing:
            old_did, winner_id, raw, saved = existing
            if validid(old_did) != issued.decision_id:
                raise OutcomeLedgerError(409, "final_event_conflict")
            try:
                old_final = FinalOutcome.from_payload(checked_decode(raw))
                check(old_final.request_id == issued.request_id and old_final.decision_id == issued.decision_id
                      and old_final.final_event_id == result.final_event_id)
                winner = load_winner(db, issued, old_final)
                check(winner_id == (winner.event_id if winner else 0))
                old = original_result(FinalReceipt(issued, old_final, winner, False), saved)
            except (OutcomeLedgerError, TypeError, ValueError):
                raise store._StoreUnavailable("fixture_invalid_row") from None
            if old_final != result:
                raise OutcomeLedgerError(409, "final_event_conflict")
            replay = AffinityFinalReceipt(FinalReceipt(issued, old_final, winner, True), "replayed")
            return replay.to_payload(), old
        if db.execute("SELECT 1 FROM fixture_finals WHERE did=?", (issued.decision_id,)).fetchone():
            raise OutcomeLedgerError(409, "request_final_conflict")
        attempt = load_winner(db, issued, result)
        receipt = FinalReceipt(issued, result, attempt, False)
        p = next((v for v in pending.values() if v.did == issued.decision_id), None)
        update = None
        status, learning, created = "stale_generation", "not_applied", False
        if p is not None:
            current = sessions.get(p.sid)
            if result.outcome != "succeeded":
                status = "not_succeeded"
            elif p.expected_inc is None and current is not None:
                status = "session_changed"
            elif p.expected_inc is not None and current is None:
                status = "expired_session"
            elif current is not None and (p.expected_inc, p.expected_rev) != (current.incarnation, current.revision):
                status = "session_changed"
            elif current is not None and (current.policy.pinned_model, current.policy.pinned_backend) != (
                    attempt.actual.model_id, attempt.actual.backend_id):
                status = "route_mismatch"
            else:
                # Real detached SessionPolicy, no live coordinator or process
                # monotonic times; fixture tick values are representable.
                created = current is None
                policy = (SessionPolicy(p.sid, WorkloadClass.CHAT, WorkloadSource.EXPLICIT_TAG,
                            META["confidence"], attempt.actual.model_id, attempt.actual.backend_id,
                            float(now), prefix_tokens=META["prefix_tokens"],
                            invalidators_hash=META["invalidators_hash"], last_seen=float(now))
                          if created else replace(current.policy))
                learning = _learn_usage(policy, attempt.usage)
                fault("after_detached_learning")
                policy.record_turn()
                policy.last_seen = float(now)
                policy.expires_at = float(now + SESSION_TTL)
                new_inc = p.generation if created else current.incarnation
                new_rev = 1 if created else current.revision + 1
                state = encode(policy_payload(policy))
                session_image(p.sid, new_inc, new_rev, now + SESSION_TTL, state)
                update = (new_inc, new_rev, now + SESSION_TTL, state)
                status = "bootstrapped" if created else "recorded"
        original = AffinityFinalReceipt(receipt, status, update is not None, created, learning).to_payload()
        # Stage complete immutable final result in the same transaction as
        # pending-generation consumption, pin/turn/EWMA/CAS. No postcommit
        # result reconstruction from current mutable session state.
        db.execute("INSERT INTO fixture_finals VALUES(?,?,?,?,?)",
                   (result.final_event_id, issued.decision_id, attempt.event_id if attempt else None,
                    encode(result.to_payload()), encode(original)))
        fault("after_final_staged")
        if p is not None:
            check(db.execute("DELETE FROM fixture_pending WHERE sid=? AND did=? AND generation=?",
                             (p.sid, p.did, p.generation)).rowcount == 1)
            fault("after_pending_release")
            if update is not None:
                if created:
                    db.execute("INSERT INTO fixture_sessions VALUES(?,?,?,?,?)", (p.sid, *update))
                else:
                    check(db.execute("""UPDATE fixture_sessions SET incarnation=?,revision=?,deadline=?,payload=?
                            WHERE sid=? AND incarnation=? AND revision=?""",
                            (*update, p.sid, p.expected_inc, p.expected_rev)).rowcount == 1)
        fault("after_state_staged")
        return original, original


def tx(db, operation, *args):
    db.execute("BEGIN IMMEDIATE")
    try:
        try:
            result = operation(db, *args)
        except OutcomeLedgerError as error:
            # Transition savepoint was rolled back; commit valid maintenance
            # only. No acknowledgement until commit succeeds.
            result = error.status, error.code
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        # An uncertain commit is never permission to apply/dispatch again.
        raise
    return result


def image(db, key):
    row = db.execute("SELECT incarnation,revision,deadline,payload FROM fixture_sessions WHERE sid=?",
                     (key,)).fetchone()
    return session_image(key, *row).policy if row else None


def snapshot(db):
    return tuple(db.iterdump())


def authority_state(db):
    return tuple(tuple(db.execute(f"SELECT * FROM {table} ORDER BY 1")) for table in (
        "receipt_decisions", "receipt_attempts", "fixture_pending", "fixture_sessions", "fixture_finals"))


def attempt(plan, pair=A, name="attempt", outcome="succeeded", usage="zero"):
    payload = {"request_id": plan.request_id, "decision_id": plan.decision_id,
               "event_id": name + "-event", "attempt_id": name,
               "actual": pair.to_payload(), "outcome": outcome}
    if usage != "missing":
        payload["usage"] = {"input_tokens": 1000, "output_tokens": 1,
                            "cache_read_tokens": 0, "cache_write_tokens": 0}
        if usage != "no_misses":
            payload["usage"]["cache_miss_tokens"] = 0 if usage == "no_observation" else 1000
    return payload


def final(plan, winner="attempt", event="final-event", outcome="succeeded"):
    result = {"request_id": plan.request_id, "decision_id": plan.decision_id,
              "final_event_id": event, "outcome": outcome}
    if outcome == "succeeded":
        result["served_attempt_id"] = winner
    return result


def worker(path, now, result, pipe, barrier=None, pause=None):
    db = connect(path)
    try:
        if barrier:
            barrier.wait(20)

        def hook(phase):
            if phase == pause:
                pipe.send(("barrier", phase))  # fixture rendezvous, not delivery
                assert pipe.recv() == "continue"
        response = tx(db, stage_final, BIND, now, result, hook)
        hook("after_commit")
        pipe.send(("done", response))
    finally:
        pipe.close()
        db.close()


class Worker:
    def __init__(self, path, now, result, *, barrier=None, pause=None):
        self.pipe, child = mp.get_context("spawn").Pipe()
        self.process = mp.get_context("spawn").Process(
            target=worker, args=(path, now, result, child, barrier, pause))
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
        kind, result = self.receive()
        assert kind == "done"
        self.process.join(15)
        assert self.process.exitcode == 0
        return result

    def kill_at(self, phase):
        assert self.receive() == ("barrier", phase)
        self.process.kill()
        self.process.join(15)
        assert self.process.exitcode is not None and self.process.exitcode != 0

    def close(self):
        if self.process.is_alive():
            self.process.kill()
        self.process.join(10)
        self.pipe.close()
        assert not self.process.is_alive()


class PrivateFinalTransactionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="llmrouter-private-final-fixture-")
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path, self.db = self.fresh("main")
        self.clock = 0
        self.oracle = AffinityOutcomeCoordinator("fixture-scope", session_ttl_s=SESSION_TTL,
                    pending_ttl_s=PENDING_TTL, decision_ttl_s=BIND.ttl_ticks, max_sessions=CAP,
                    max_pending=CAP, max_decisions=BIND.max_decisions, max_attempts=BIND.max_attempts,
                    clock=lambda: self.clock)

    def fresh(self, name):
        path = str(self.folder / (name + ".sqlite"))
        db = connect(path)
        self.addCleanup(db.close)
        tx(db, initialize)
        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
        return path, db

    def issue(self, request, now, key=None, *, db=None, oracle=False):
        key = sid("main") if key is None else key
        db = self.db if db is None else db
        if oracle:
            self.clock = now
            decision = self.oracle.issue("fixture-scope", session_ref=tag("private-ref-" + key).hex(),
                request_id=request, prompt_fingerprint=META["prompt_fp"],
                invalidators_hash=META["invalidators_hash"], select=lambda _: AffinityPlan(
                    A, PAIRS, WorkloadClass.CHAT, WorkloadSource.EXPLICIT_TAG,
                    META["confidence"], META["prefix_tokens"])).decision
            plan = replace(decision, learning_ref=None)
        else:
            plan = IssuedDecision("decision-" + request, request, A, PAIRS)
        self.assertEqual(tx(db, stage_plan, BIND, now, plan, key, "generation-" + request), plan)
        return plan

    def record(self, now, payload, *, db=None, oracle=False):
        db = self.db if db is None else db
        r = tx(db, stage_attempt, BIND, now, payload)
        if oracle:
            self.clock = now
            reference = self.oracle.record("fixture-scope", payload)
            self.assertEqual((r.event, r.replayed), (reference.event, reference.replayed))
        return r

    def finish(self, now, payload, *, db=None, oracle=False):
        db = self.db if db is None else db
        actual = tx(db, stage_final, BIND, now, payload)
        if oracle:
            self.clock = now
            self.assertEqual(actual[0], self.oracle.finalize("fixture-scope", payload).to_payload())
        return actual

    def compare_oracle_state(self, key):
        actual = image(self.db, key)
        reference = self.oracle.snapshot("fixture-scope", tag("private-ref-" + key).hex())
        if reference is None:
            self.assertIsNone(actual)
        else:
            self.assertEqual(policy_payload(actual), policy_payload(replace(reference, session_key=key)))

    def start(self, path, now, payload, **kwargs):
        child = Worker(path, now, payload, **kwargs)
        self.addCleanup(child.close)
        return child

    def test_typed_winner_final_identity_and_late_attempt(self):
        key = sid("main")
        p = self.issue("one", 0)
        # Real final normalization, no provisional winner or pending mutation.
        f = final(p, "winner", event="winner-event")
        self.assertEqual(self.finish(1, f), (409, "served_attempt_not_found"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM fixture_pending").fetchone(), (1,))
        self.record(1, attempt(p, A, "failed", "failed"))
        self.assertEqual(self.finish(1, final(p, "failed", event="winner-event")),
                         (409, "served_attempt_not_successful"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM fixture_finals").fetchone(), (0,))
        self.record(2, FeedbackEvent.from_payload(attempt(p, B, "winner")))
        # The symbolic event ID deliberately overlaps the attempt namespace.
        original, saved = self.finish(2, FinalOutcome.from_payload(f))
        self.assertEqual(original, saved)
        self.assertEqual((original["status"], original["turn_recorded"], original["session_created"]),
                         ("bootstrapped", True, True))
        before = policy_payload(image(self.db, key))
        self.record(3, attempt(p, C, "late"))
        self.assertEqual(policy_payload(image(self.db, key)), before)
        state = authority_state(self.db)
        replay, saved = self.finish(3, dict(reversed(list(f.items()))))
        self.assertEqual((replay["status"], replay["replayed"], replay["turn_recorded"], saved),
                         ("replayed", True, False, original))
        self.assertEqual(authority_state(self.db), state)
        self.assertEqual(self.finish(3, {**f, "served_attempt_id": "late"}), (409, "final_event_conflict"))
        self.assertEqual(self.finish(3, {**f, "final_event_id": "new-final"}), (409, "request_final_conflict"))
        self.assertEqual(self.finish(3, final(p, event="winner-event", outcome="failed")),
                         (409, "final_event_conflict"))
        self.assertEqual(authority_state(self.db), state)
        other = self.issue("other", 3, sid("other"))
        self.record(3, attempt(other, A, "other"))
        self.assertEqual(self.finish(3, final(other, "other", "winner-event")), (409, "final_event_conflict"))

    def test_actual_policy_learning_and_missing_observation_oracle(self):
        key = sid("main")
        p = self.issue("one", 0, oracle=True)
        self.record(1, attempt(p, B, "won"), oracle=True)
        f = final(p, "won", "first-final")
        original, _ = self.finish(2, f, oracle=True)
        self.assertTrue(original["learning_applied"])
        s = image(self.db, key)
        self.assertEqual((s.pinned_model, s.pinned_backend, s.turns_seen, s.ewma_hits,
                          s.ewma_total, s.hit_rate(.55), s.expires_at),
                         (B.model_id, B.backend_id, 1, 0, .3, .55, 10))
        self.compare_oracle_state(key)
        state = authority_state(self.db)
        reply, saved = self.finish(3, f, oracle=True)
        self.assertTrue(reply["replayed"])
        self.assertEqual(saved, original)
        self.assertEqual(authority_state(self.db), state)
        p2 = self.issue("two", 3, oracle=True)
        self.record(4, attempt(p2, B, "won-two"), oracle=True)
        self.finish(5, final(p2, "won-two", "second-final"), oracle=True)
        s = image(self.db, key)
        self.assertEqual((s.turns_seen, s.ewma_total, s.hit_rate(.55), s.expires_at),
                         (2, .51, 0, 13))
        self.compare_oracle_state(key)
        for i, (usage, expected) in enumerate((("missing", "missing_usage"),
                ("no_misses", "missing_cache_misses"), ("no_observation", "no_cache_observation")), 3):
            with self.subTest(usage=usage):
                t = 2 * i
                plan = self.issue(f"r{i}", t, oracle=True)
                self.record(t, attempt(plan, B, f"try{i}", usage=usage), oracle=True)
                result, _ = self.finish(t + 1, final(plan, f"try{i}", f"final-{i}"), oracle=True)
                self.assertEqual(result["learning_status"], expected)
                s = image(self.db, key)
                self.assertEqual((s.turns_seen, s.ewma_total, s.hit_rate(.55), s.expires_at),
                                 (i, .51, 0, t + 1 + SESSION_TTL))
                self.compare_oracle_state(key)
                before = authority_state(self.db)
                replay, saved = self.finish(t + 1, final(plan, f"try{i}", f"final-{i}"), oracle=True)
                self.assertTrue(replay["replayed"])
                self.assertEqual(saved, result)
                self.assertEqual(authority_state(self.db), before)

        # A separate nonzero mixed-evidence session checks actual EWMA arithmetic
        # and immutable historical result after a *later* recorded turn.
        mixed = sid("mixed")
        p = self.issue("mixed-first", 12, mixed, oracle=True)
        payload = attempt(p, B, "mixed-first")
        payload["usage"].update(input_tokens=250, cache_read_tokens=750, cache_miss_tokens=250)
        self.record(12, payload, oracle=True)
        early_final = final(p, "mixed-first", "mixed-first-final")
        first, _ = self.finish(13, early_final, oracle=True)
        self.assertEqual(first["status"], "bootstrapped")
        self.compare_oracle_state(mixed)
        p = self.issue("mixed-second", 14, mixed, oracle=True)
        payload = attempt(p, B, "mixed-second")
        payload["usage"].update(input_tokens=800, cache_read_tokens=200, cache_miss_tokens=800)
        self.record(14, payload, oracle=True)
        self.finish(15, final(p, "mixed-second", "mixed-second-final"), oracle=True)
        policy = image(self.db, mixed)
        self.assertAlmostEqual(policy.ewma_hits, .2175)
        self.assertAlmostEqual(policy.ewma_total, .51)
        self.assertAlmostEqual(policy.hit_rate(.55), .2175 / .51)
        self.assertEqual(policy.turns_seen, 2)
        self.compare_oracle_state(mixed)
        before = authority_state(self.db)
        replay, saved = self.finish(15, early_final, oracle=True)
        self.assertTrue(replay["replayed"])
        self.assertEqual(saved, first)
        self.assertEqual(authority_state(self.db), before)

    def test_failure_cancellation_and_existing_exact_pair_mismatch(self):
        key = sid("main")
        for n, outcome in enumerate(("failed", "cancelled")):
            other = sid(outcome)
            p = self.issue(outcome, n, other, oracle=True)
            result, saved = self.finish(n, final(p, event=outcome, outcome=outcome), oracle=True)
            self.assertEqual((result["status"], result["turn_recorded"], saved), ("not_succeeded", False, result))
            self.compare_oracle_state(other)
        p = self.issue("initial", 2, oracle=True)
        self.record(2, attempt(p, B, "b"), oracle=True)
        self.finish(2, final(p, "b", "initial-final"), oracle=True)
        prior = policy_payload(image(self.db, key))
        p2 = self.issue("mismatch", 3, oracle=True)
        self.record(3, attempt(p2, A, "a"), oracle=True)
        reply, saved = self.finish(4, final(p2, "a", "mismatch-final"), oracle=True)
        self.assertEqual((reply["status"], reply["turn_recorded"], saved), ("route_mismatch", False, reply))
        self.assertEqual(policy_payload(image(self.db, key)), prior)
        self.compare_oracle_state(key)
        self.assertEqual(self.db.execute("SELECT count(*) FROM fixture_pending").fetchone(), (0,))

    def test_pending_session_and_decision_expiry_and_defensive_cas(self):
        key = sid("main")
        p = self.issue("old", 0)
        self.record(1, attempt(p, B, "old"))
        new = self.issue("new", 5)  # pending expired, decision retained
        reply, _ = self.finish(5, final(p, "old", "old-final"))
        self.assertEqual(reply["status"], "stale_generation")
        self.assertEqual(self.db.execute("SELECT did FROM fixture_pending").fetchone(), (new.decision_id,))
        self.assertIsNone(image(self.db, key))
        self.record(5, attempt(new, B, "new"))
        self.finish(6, final(new, "new", "new-final"))  # session expires exactly at 14
        live = self.issue("expiring", 13)
        self.record(13, attempt(live, B, "expiring"))
        result, _ = self.finish(14, final(live, "expiring", "expired-session-final"))
        self.assertEqual(result["status"], "expired_session")
        self.assertIsNone(image(self.db, key))
        self.assertEqual(self.db.execute("SELECT count(*) FROM fixture_pending").fetchone(), (0,))
        self.assertEqual(self.finish(20, final(p, "old", "old-final")), (404, "decision_not_found"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM fixture_finals WHERE did=?", (p.decision_id,)).fetchone())
        before = snapshot(self.db)
        with self.assertRaises(store._StoreUnavailable):
            self.finish(19, final(p, "old", "old-final"))
        self.assertEqual(snapshot(self.db), before)

        # Defensive CAS/absence substitutions cannot arise via the fixture's
        # valid one-pending flow. Inject them explicitly to exercise guard
        # branches; not a migration or actual multi-writer authority path.
        for scenario in ("absence", "revision", "incarnation"):
            with self.subTest(scenario=scenario):
                _, db = self.fresh(scenario)
                if scenario == "absence":
                    plan = self.issue("absent", 0, db=db)
                    s = SessionPolicy(key, WorkloadClass.CHAT, WorkloadSource.EXPLICIT_TAG,
                        META["confidence"], A.model_id, A.backend_id, 0., expires_at=8., turns_seen=1,
                        prefix_tokens=1000, invalidators_hash=META["invalidators_hash"], last_seen=0.)
                    db.execute("INSERT INTO fixture_sessions VALUES(?,?,?,?,?)",
                               (key, "injected-incarnation", 1, 8, encode(policy_payload(s))))
                else:
                    initial = self.issue("initial", 0, db=db)
                    self.record(0, attempt(initial, B, "initial"), db=db)
                    self.finish(0, final(initial, "initial", "initial-final"), db=db)
                    plan = self.issue("existing", 1, db=db)
                    if scenario == "revision":
                        s = image(db, key)
                        s.record_turn()
                        db.execute("UPDATE fixture_sessions SET revision=2,payload=?", (encode(policy_payload(s)),))
                    else:
                        db.execute("UPDATE fixture_sessions SET incarnation='injected-incarnation'")
                before = policy_payload(image(db, key))
                self.record(1, attempt(plan, B, "cas"), db=db)
                reply, _ = self.finish(1, final(plan, "cas", "cas-final"), db=db)
                self.assertEqual(reply["status"], "session_changed")
                self.assertEqual(policy_payload(image(db, key)), before)

    def test_two_spawned_workers_exact_replay_then_conflicting_winner(self):
        p = self.issue("one", 0)
        self.record(1, attempt(p, B, "winner"))
        f = final(p, "winner", "first")
        barrier = mp.get_context("spawn").Barrier(2)
        left = self.start(self.path, 2, f, barrier=barrier)
        right = self.start(self.path, 2, dict(reversed(list(f.items()))), barrier=barrier)
        replies = [left.result(), right.result()]
        self.assertEqual(sorted(r[0]["replayed"] for r in replies), [False, True])
        self.assertEqual(replies[0][1], replies[1][1])
        self.assertEqual((image(self.db, sid("main")).turns_seen, image(self.db, sid("main")).ewma_total), (1, .3))
        p2 = self.issue("two", 3)
        for name in ("x", "y"):
            self.record(3, attempt(p2, B, name))
        barrier = mp.get_context("spawn").Barrier(2)
        left = self.start(self.path, 4, final(p2, "x", "conflict"), barrier=barrier)
        right = self.start(self.path, 4, final(p2, "y", "conflict"), barrier=barrier)
        replies = [left.result(), right.result()]
        self.assertIn((409, "final_event_conflict"), replies)
        accepted = next(r for r in replies if isinstance(r[0], dict))
        self.assertEqual(accepted[0], accepted[1])
        self.assertEqual((image(self.db, sid("main")).turns_seen, image(self.db, sid("main")).ewma_total), (2, .51))
        self.assertEqual(self.db.execute("SELECT count(*) FROM fixture_finals").fetchone(), (2,))

    def test_spawned_process_death_around_each_transition_boundary(self):
        phases = ("after_detached_learning", "after_final_staged", "after_pending_release",
                  "after_state_staged", "after_commit")
        key = sid("main")
        for phase in phases:
            with self.subTest(phase=phase):
                path, db = self.fresh(phase)
                p = self.issue("first", 0, db=db)
                self.record(0, attempt(p, B, "one"), db=db)
                self.finish(1, final(p, "one", "first-final"), db=db)
                warm = self.issue("warm", 2, db=db)
                self.record(2, attempt(warm, B, "two"), db=db)
                f = final(warm, "two", "second-final")
                before = snapshot(db)
                child = self.start(path, 3, f, pause=phase)
                self.assertEqual(child.receive(), ("barrier", phase))
                observer = connect(path, timeout=.1)
                self.addCleanup(observer.close)
                if phase != "after_commit":
                    self.assertEqual(snapshot(observer), before)
                    if phase == "after_final_staged":
                        with self.assertRaises(sqlite3.OperationalError):
                            observer.execute("BEGIN IMMEDIATE")
                        self.assertFalse(observer.in_transaction)
                else:
                    self.assertEqual((image(observer, key).turns_seen, image(observer, key).ewma_total), (2, .51))
                    self.assertEqual(observer.execute("SELECT count(*) FROM fixture_pending").fetchone(), (0,))
                    committed = authority_state(observer)
                child.process.kill()
                child.process.join(15)
                self.assertIsNotNone(child.process.exitcode)
                self.assertNotEqual(child.process.exitcode, 0)
                # A different connection/process resolves the same synthetic
                # final; no process-local ledger or cached result can help.
                if phase != "after_commit":
                    self.assertEqual(snapshot(observer), before)
                retry = self.start(path, 3, f).result()
                self.assertEqual(retry[0]["replayed"], phase == "after_commit")
                self.assertEqual(retry[1], {"replayed": False, "status": "recorded",
                    "turn_recorded": True, "session_created": False,
                    "learning_status": "applied", "learning_applied": True})
                self.assertEqual((image(observer, key).turns_seen, image(observer, key).ewma_total), (2, .51))
                self.assertEqual(observer.execute("SELECT count(*) FROM fixture_pending").fetchone(), (0,))
                self.assertEqual(observer.execute("SELECT count(*) FROM fixture_finals").fetchone(), (2,))
                if phase == "after_commit":
                    self.assertEqual(authority_state(observer), committed)

        # A real SHARED reader permits BEGIN IMMEDIATE and staged mutation
        # but denies the commit. No provisional final is acknowledged.
        path, db = self.fresh("commit-lock")
        p = self.issue("lock", 0, db=db)
        self.record(1, attempt(p, B), db=db)
        f = final(p)
        before = snapshot(db)
        reader, writer = connect(path, timeout=.1), connect(path, timeout=.1)
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM receipt_decisions").fetchone()
        phases = []
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                tx(writer, stage_final, BIND, 2, f, phases.append)
            self.assertIn("after_state_staged", phases)
            self.assertFalse(writer.in_transaction)
        finally:
            reader.rollback()
        self.assertEqual(snapshot(db), before)
        result, _ = self.finish(2, f, db=writer)
        self.assertTrue(result["turn_recorded"])
        after = authority_state(db)
        replay, saved = self.finish(2, f, db=reader)
        self.assertTrue(replay["replayed"])
        self.assertEqual(saved, result)
        self.assertEqual(authority_state(db), after)

    def test_fixture_bounds_scope_clock_and_no_implicit_upgrade(self):
        p = self.issue("one", 0)
        self.record(1, attempt(p, A))
        before = snapshot(self.db)
        for binding in (replace(BIND, scope_tag=tag("wrong")), replace(BIND, epoch_tag=tag("wrong")),
                        replace(BIND, config_tag=tag("wrong"))):
            with self.assertRaises(store._StoreUnavailable):
                tx(self.db, stage_final, binding, 2, final(p))
            self.assertEqual(snapshot(self.db), before)
        for invalid in (True, -1, MAX_SAFE_INTEGER, 1.5, 0):
            with self.assertRaises(store._StoreUnavailable):
                self.finish(invalid, final(p))
            self.assertEqual(snapshot(self.db), before)
        old = connect(str(self.folder / "old.sqlite"))
        self.addCleanup(old.close)
        tx(old, store._initialize, BIND)
        before = snapshot(old)
        with self.assertRaises(sqlite3.OperationalError):
            tx(old, stage_final, BIND, 0, final(p))
        self.assertEqual(snapshot(old), before)
        for corruption in ("oversize", "orphan", "invalid-absence", "invalid-revision", "over-cap"):
            with self.subTest(corruption=corruption):
                _, db = self.fresh(corruption)
                plan = self.issue("valid", 0, db=db)
                if corruption == "oversize":
                    db.execute("UPDATE fixture_pending SET metadata=?", (b"x" * (LIMIT + 1),))
                elif corruption == "orphan":
                    db.execute("PRAGMA foreign_keys=OFF")
                    db.execute("UPDATE fixture_pending SET did='not-issued'")
                    db.execute("PRAGMA foreign_keys=ON")
                elif corruption == "invalid-absence":
                    db.execute("UPDATE fixture_pending SET expected_inc=''")
                elif corruption == "invalid-revision":
                    db.execute("UPDATE fixture_pending SET expected_rev=?", (b"x" * (LIMIT + 1),))
                else:
                    # Deliberately bypass the test fixture admission cap with
                    # structurally valid underlying typed decisions.
                    for n in range(CAP):
                        other = IssuedDecision(f"extra-{n}", f"extra-{n}", A, PAIRS)
                        tx(db, store._stage_decision, BIND, 0, other)
                        db.execute("INSERT INTO fixture_pending VALUES(?,?,?,?,?,?,?)",
                                   (sid(f"extra-{n}"), other.decision_id, f"extra-gen-{n}",
                                    PENDING_TTL, None, None, encode(META)))
                before = snapshot(db)
                with self.assertRaises(store._StoreUnavailable):
                    self.finish(BIND.ttl_ticks, final(plan), db=db)
                self.assertEqual(snapshot(db), before)
        for usage, expected, impossible in (("zero", "applied", "missing_usage"),
                                            ("missing", "missing_usage", "applied")):
            _, corrupt = self.fresh("saved-result-" + usage)
            q = self.issue("result", 0, db=corrupt)
            self.record(1, attempt(q, B, usage=usage), db=corrupt)
            accepted, _ = self.finish(2, final(q), db=corrupt)
            self.assertEqual(accepted["learning_status"], expected)
            for altered in ({**accepted, "turn_recorded": False},
                            # Structurally self-consistent, but impossible
                            # given immutable typed winner usage.
                            {**accepted, "learning_status": impossible,
                             "learning_applied": impossible == "applied"}):
                with self.subTest(original=expected, altered=altered["learning_status"]):
                    corrupt.execute("UPDATE fixture_finals SET result=?", (encode(altered),))
                    before = snapshot(corrupt)
                    with self.assertRaises(store._StoreUnavailable):
                        self.finish(3, final(q), db=corrupt)
                    self.assertEqual(snapshot(corrupt), before)

        _, db = self.fresh("capacity")
        for n in range(CAP):
            self.issue(f"c{n}", 0, sid(f"c{n}"), db=db)
        denied = IssuedDecision("denied", "denied", A, PAIRS)
        before = authority_state(db)
        self.assertEqual(tx(db, stage_plan, BIND, 0, denied, sid("denied"), "denied-gen"),
                         (503, "affinity_pending_capacity"))
        self.assertEqual(authority_state(db), before)


if __name__ == "__main__":
    unittest.main()
