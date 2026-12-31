"""Private #121 SQLite decision/attempt/final storage experiment. Not a ledger API.

The caller owns a local connection, BEGIN IMMEDIATE and commit/rollback. Each
successful return is provisional until the caller commits; no dispatch, final
application, learning, session state, migration, authentication or production clock is here.
Never swap this component for the authoritative or stateless OutcomeLedger.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
import hmac
import json
import math
import sqlite3
from typing import Any, Mapping

from .outcomes import (
    FeedbackEvent, FeedbackReceipt, FinalOutcome, FinalReceipt, IssuedDecision, MAX_SAFE_INTEGER,
    OutcomeLedgerError, RoutePair, _bad, _normalize_feedback, _normalize_pairs,
    _opaque, _shape,
)

_VERSION = 2  # Fresh private experiment only; never upgrade version 1 files.
_MAX_PLAN_BYTES = 128 * 1024
_MAX_ATTEMPT_BYTES = 4096
_MAX_FINAL_BYTES = 2048


class _StoreUnavailable(RuntimeError):
    """Unexpected/binding/clock error: abort the outer transaction, no replay."""


@dataclass(frozen=True)
class _Binding:
    # These are prederived, opaque trusted operator tags, not keys or auth.
    # One dedicated store per scope; no request field selects this binding.
    scope_tag: bytes
    epoch_tag: bytes
    config_tag: bytes
    ttl_ticks: int
    max_decisions: int = 1024
    max_pairs: int = 64
    max_attempts: int = 16

    def __post_init__(self) -> None:
        if (any(type(v) is not bytes or len(v) != 32 for v in
                (self.scope_tag, self.epoch_tag, self.config_tag))
                or any(type(v) is not int or not 1 <= v <= limit for v, limit in (
                    (self.ttl_ticks, MAX_SAFE_INTEGER), (self.max_decisions, 1024),
                    (self.max_pairs, 64), (self.max_attempts, 16)))):
            raise ValueError("invalid receipt store binding")

    def _values(self) -> tuple:
        return (_VERSION, self.scope_tag, self.epoch_tag, self.config_tag,
                self.ttl_ticks, self.max_decisions, self.max_pairs, self.max_attempts)


# Every receipt belongs to this database's one configured scope. No request
# payload or raw scope/session ID becomes a database key. SQLite BINARY text
# equality matches the exact validated strings (no Unicode normalization).
_SCHEMA = (
    """CREATE TABLE main.receipt_meta (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        version INTEGER NOT NULL,
        scope_tag BLOB NOT NULL CHECK(typeof(scope_tag)='blob' AND length(scope_tag)=32),
        epoch_tag BLOB NOT NULL CHECK(typeof(epoch_tag)='blob' AND length(epoch_tag)=32),
        config_tag BLOB NOT NULL CHECK(typeof(config_tag)='blob' AND length(config_tag)=32),
        ttl_ticks INTEGER NOT NULL, max_decisions INTEGER NOT NULL,
        max_pairs INTEGER NOT NULL, max_attempts INTEGER NOT NULL,
        watermark INTEGER NOT NULL CHECK(typeof(watermark)='integer' AND watermark>=-1))""",
    f"""CREATE TABLE main.receipt_decisions (
        decision_id TEXT NOT NULL PRIMARY KEY COLLATE BINARY,
        request_id TEXT NOT NULL UNIQUE COLLATE BINARY,
        deadline INTEGER NOT NULL CHECK(typeof(deadline)='integer' AND deadline>0),
        payload BLOB NOT NULL CHECK(typeof(payload)='blob' AND length(payload) BETWEEN 1 AND {_MAX_PLAN_BYTES}))""",
    "CREATE INDEX main.receipt_deadline ON receipt_decisions(deadline)",
    f"""CREATE TABLE main.receipt_attempts (
        event_id TEXT NOT NULL PRIMARY KEY COLLATE BINARY,
        decision_id TEXT NOT NULL COLLATE BINARY REFERENCES receipt_decisions(decision_id) ON DELETE CASCADE,
        attempt_id TEXT NOT NULL COLLATE BINARY,
        payload BLOB NOT NULL CHECK(typeof(payload)='blob' AND length(payload) BETWEEN 1 AND {_MAX_ATTEMPT_BYTES}),
        UNIQUE(decision_id,attempt_id))""",
    f"""CREATE TABLE main.receipt_finals (
        final_event_id TEXT NOT NULL PRIMARY KEY COLLATE BINARY,
        decision_id TEXT NOT NULL UNIQUE COLLATE BINARY REFERENCES receipt_decisions(decision_id) ON DELETE CASCADE,
        payload BLOB NOT NULL CHECK(typeof(payload)='blob' AND length(payload) BETWEEN 1 AND {_MAX_FINAL_BYTES}))""",
)


def _database_errors(fn):
    @wraps(fn)
    def guarded(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except sqlite3.Error:
            # Never echo paths, raw SQLite errors or untrusted row content.
            raise _StoreUnavailable("receipt_store_unavailable") from None
    return guarded


def _require_transaction(db: sqlite3.Connection) -> None:
    # in_transaction cannot certify IMMEDIATE vs DEFERRED; the trusted owner
    # must BEGIN IMMEDIATE. Foreign keys must be enabled before BEGIN.
    if not db.in_transaction or db.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise _StoreUnavailable("receipt_store_requires_transaction")


@_database_errors
def _initialize(db: sqlite3.Connection, binding: _Binding) -> None:
    """Explicitly stage a new empty store, never migrate/overwrite an old DB."""
    _require_transaction(db)
    if (db.execute("SELECT 1 FROM main.sqlite_master LIMIT 1").fetchone() is not None
            or db.execute("PRAGMA main.user_version").fetchone() != (0,)):
        raise _StoreUnavailable("receipt_store_not_empty")
    # executescript would implicitly commit the caller's transaction.
    for statement in _SCHEMA:
        db.execute(statement)
    db.execute("INSERT INTO main.receipt_meta VALUES(1,?,?,?,?,?,?,?,?,-1)", binding._values())


def _stored_id(value: Any) -> str:
    try:
        return _opaque(value)
    except OutcomeLedgerError:
        raise _StoreUnavailable("receipt_store_invalid_row") from None


def _bounded_rows(db: sqlite3.Connection, binding: _Binding, watermark: int) -> dict[str, int]:
    # Preflight the structural bounds *before* any expiry cascade. LIMIT on
    # the decision table and the (decision_id, attempt_id) index order stop at
    # the configured bounds plus one, even if a malformed store is too large.
    # Return only bounded IDs/scalars; do not materialize or decode payloads
    # for this scan. Expired bounded JSON contents are not authority.
    deadlines: dict[str, int] = {}
    requests: set[str] = set()
    for did, rid, deadline, size_ok in db.execute("""SELECT
        CASE WHEN typeof(decision_id)='text' AND length(CAST(decision_id AS BLOB))<=128 THEN decision_id END,
        CASE WHEN typeof(request_id)='text' AND length(CAST(request_id AS BLOB))<=128 THEN request_id END,
        CASE WHEN typeof(deadline)='integer' THEN deadline END,
        CASE WHEN typeof(payload)='blob' AND length(payload) BETWEEN 1 AND ? THEN 1 ELSE 0 END
        FROM main.receipt_decisions LIMIT ?""", (_MAX_PLAN_BYTES, binding.max_decisions + 1)):
        did, rid = _stored_id(did), _stored_id(rid)
        if (len(deadlines) >= binding.max_decisions or watermark == -1
                or did in deadlines or rid in requests or size_ok != 1
                or type(deadline) is not int or not watermark < deadline <= min(
                    MAX_SAFE_INTEGER, watermark + binding.ttl_ticks)):
            raise _StoreUnavailable("receipt_store_invalid_row")
        deadlines[did] = deadline
        requests.add(rid)
    attempts: dict[str, int] = {}
    events: set[str] = set()
    seen_attempts: set[tuple[str, str]] = set()
    for did, aid, eid, size_ok in db.execute("""SELECT
        CASE WHEN typeof(decision_id)='text' AND length(CAST(decision_id AS BLOB))<=128 THEN decision_id END,
        CASE WHEN typeof(attempt_id)='text' AND length(CAST(attempt_id AS BLOB))<=128 THEN attempt_id END,
        CASE WHEN typeof(event_id)='text' AND length(CAST(event_id AS BLOB))<=128 THEN event_id END,
        CASE WHEN typeof(payload)='blob' AND length(payload) BETWEEN 1 AND ? THEN 1 ELSE 0 END
        FROM main.receipt_attempts ORDER BY decision_id,attempt_id LIMIT ?""",
                     (_MAX_ATTEMPT_BYTES, len(deadlines) * binding.max_attempts + 1)):
        did, aid, eid = _stored_id(did), _stored_id(aid), _stored_id(eid)
        if (did not in deadlines or size_ok != 1 or eid in events
                or (did, aid) in seen_attempts or attempts.get(did, 0) >= binding.max_attempts):
            raise _StoreUnavailable("receipt_store_invalid_row")
        attempts[did] = attempts.get(did, 0) + 1
        events.add(eid)
        seen_attempts.add((did, aid))
    finals: set[str] = set()
    final_events: set[str] = set()
    for did, eid, size_ok in db.execute("""SELECT
        CASE WHEN typeof(decision_id)='text' AND length(CAST(decision_id AS BLOB))<=128 THEN decision_id END,
        CASE WHEN typeof(final_event_id)='text' AND length(CAST(final_event_id AS BLOB))<=128 THEN final_event_id END,
        CASE WHEN typeof(payload)='blob' AND length(payload) BETWEEN 1 AND ? THEN 1 ELSE 0 END
        FROM main.receipt_finals LIMIT ?""", (_MAX_FINAL_BYTES, len(deadlines) + 1)):
        did, eid = _stored_id(did), _stored_id(eid)
        if did not in deadlines or did in finals or eid in final_events or size_ok != 1:
            raise _StoreUnavailable("receipt_store_invalid_row")
        finals.add(did)
        final_events.add(eid)
    return deadlines


def _prepare(db: sqlite3.Connection, binding: _Binding, now: int) -> int:
    """Maintenance for one injected trusted integer-tick observation.

    A valid-clock policy refusal after this step must commit maintenance (not
    acknowledge until commit succeeds). An unexpected error requires rollback.
    Use one fixed clock sample per outer transaction, not per staged record.
    """
    _require_transaction(db)
    if type(now) is not int or not 0 <= now <= MAX_SAFE_INTEGER - binding.ttl_ticks:
        raise _StoreUnavailable("receipt_store_clock_invalid")
    # Never materialize oversized BLOBs from a malformed accessed row.
    meta = db.execute("""SELECT CASE WHEN typeof(version)='integer' THEN version END,
        CASE WHEN typeof(scope_tag)='blob' AND length(scope_tag)=32 THEN scope_tag END,
        CASE WHEN typeof(epoch_tag)='blob' AND length(epoch_tag)=32 THEN epoch_tag END,
        CASE WHEN typeof(config_tag)='blob' AND length(config_tag)=32 THEN config_tag END,
        CASE WHEN typeof(ttl_ticks)='integer' THEN ttl_ticks END,
        CASE WHEN typeof(max_decisions)='integer' THEN max_decisions END,
        CASE WHEN typeof(max_pairs)='integer' THEN max_pairs END,
        CASE WHEN typeof(max_attempts)='integer' THEN max_attempts END,
        CASE WHEN typeof(watermark)='integer' THEN watermark END
        FROM main.receipt_meta WHERE singleton=1""").fetchone()
    expected = binding._values()
    if (meta is None or type(meta[0]) is not int or meta[0] != expected[0]
            or any(type(meta[i]) is not bytes or not hmac.compare_digest(meta[i], expected[i])
                   for i in (1, 2, 3))
            or any(type(meta[i]) is not int or meta[i] != expected[i] for i in (4, 5, 6, 7))):
        raise _StoreUnavailable("receipt_store_binding_mismatch")
    watermark = meta[8]
    if type(watermark) is not int or not -1 <= watermark <= MAX_SAFE_INTEGER or now < watermark:
        raise _StoreUnavailable("receipt_store_clock_invalid")
    deadlines = _bounded_rows(db, binding, watermark)
    db.execute("UPDATE main.receipt_meta SET watermark=? WHERE singleton=1", (now,))
    # FK cascade releases all of the decision's attempt/final/event uniqueness at
    # exact expiry, never on lookup, replay or admission pressure.
    db.execute("DELETE FROM main.receipt_decisions WHERE deadline<=?", (now,))
    return sum(d > now for d in deadlines.values())


def _encode(obj: dict, limit: int) -> bytes:
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if not 0 < len(data) <= limit:
        raise _bad()
    return data


def _decode(data: Any, limit: int) -> dict:
    def unique(pairs):
        if len({key for key, _ in pairs}) != len(pairs):
            raise ValueError
        return dict(pairs)

    def integer(value):
        if len(value) > 20:
            raise ValueError
        return int(value)

    def finite(value):
        if len(value) > 64:
            raise ValueError
        number = float(value)
        if not math.isfinite(number):
            raise ValueError
        return number

    def constant(_):
        raise ValueError

    if type(data) is not bytes or not 0 < len(data) <= limit:
        raise _StoreUnavailable("receipt_store_invalid_row")
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                     parse_int=integer, parse_float=finite, parse_constant=constant)
    if type(obj) is not dict:
        raise ValueError
    return obj


def _normalized_decision(issued: IssuedDecision, binding: _Binding) -> IssuedDecision:
    # No learning_ref/session generation in this limited experiment.
    if type(issued) is not IssuedDecision or issued.learning_ref is not None:
        raise _bad("invalid_plan")
    did, rid = _opaque(issued.decision_id), _opaque(issued.request_id)
    planned, allowed = _normalize_pairs(issued.planned, issued.authorized_pairs, binding.max_pairs)
    return IssuedDecision(did, rid, planned, allowed)


def _plan_payload(issued: IssuedDecision) -> dict:
    return {"decision_id": issued.decision_id, "request_id": issued.request_id,
            "planned": issued.planned.to_payload(),
            "authorized_pairs": [pair.to_payload() for pair in issued.authorized_pairs]}


def _load_decision(db: sqlite3.Connection, binding: _Binding, decision_id: str,
                   now: int) -> IssuedDecision:
    row = db.execute("""SELECT CASE WHEN typeof(request_id)='text' AND
            length(CAST(request_id AS BLOB))<=128 THEN request_id END,
            CASE WHEN typeof(deadline)='integer' THEN deadline END,
            CASE WHEN typeof(payload)='blob' AND length(payload)<=? THEN payload END
            FROM main.receipt_decisions WHERE decision_id=?""",
                     (_MAX_PLAN_BYTES, decision_id)).fetchone()
    if row is None:
        raise OutcomeLedgerError(404, "decision_not_found")
    try:
        rid, deadline, data = row
        obj = _shape(_decode(data, _MAX_PLAN_BYTES),
                     ("decision_id", "request_id", "planned", "authorized_pairs"))
        pairs = obj["authorized_pairs"]
        if type(pairs) is not list or not 0 < len(pairs) <= binding.max_pairs:
            raise ValueError
        issued = _normalized_decision(IssuedDecision(obj["decision_id"], obj["request_id"],
                    RoutePair.from_payload(obj["planned"]), tuple(RoutePair.from_payload(p) for p in pairs)), binding)
        if (issued.decision_id != decision_id or issued.request_id != rid
                or len(issued.authorized_pairs) != len(pairs)
                or type(deadline) is not int or not now < deadline <= now + binding.ttl_ticks):
            raise ValueError
        return issued
    except (TypeError, ValueError, RecursionError, OverflowError, UnicodeError):
        raise _StoreUnavailable("receipt_store_invalid_row") from None


@_database_errors
def _stage_decision(db: sqlite3.Connection, binding: _Binding, now: int,
                    issued: IssuedDecision) -> IssuedDecision:
    """Stage an already-normalized decision, not a plan issued for execution.

    The trusted owner must generate a fresh decision_id and never restage any
    previously issued ID, even after expiry/restart. Live uniqueness is bounded
    by retention; this component neither mints IDs nor retains tombstones.
    """
    _require_transaction(db)
    plan = _normalized_decision(issued, binding)
    data = _encode(_plan_payload(plan), _MAX_PLAN_BYTES)
    count = _prepare(db, binding, now)
    if db.execute("SELECT 1 FROM main.receipt_decisions WHERE request_id=?",
                  (plan.request_id,)).fetchone():
        raise OutcomeLedgerError(409, "request_already_issued")
    if db.execute("SELECT 1 FROM main.receipt_decisions WHERE decision_id=?",
                  (plan.decision_id,)).fetchone():
        raise OutcomeLedgerError(409, "decision_conflict")
    if count >= binding.max_decisions:
        raise OutcomeLedgerError(503, "ledger_capacity")
    db.execute("INSERT INTO main.receipt_decisions VALUES(?,?,?,?)",
               (plan.decision_id, plan.request_id, now + binding.ttl_ticks, data))
    return plan


@_database_errors
def _stage_attempt(db: sqlite3.Connection, binding: _Binding, now: int,
                   feedback: FeedbackEvent | Mapping[str, Any]) -> FeedbackReceipt:
    """Stage real normalized terminal attempt evidence; no final application or learning."""
    _require_transaction(db)
    event = _normalize_feedback(feedback)
    data = _encode(event.to_payload(), _MAX_ATTEMPT_BYTES)
    _prepare(db, binding, now)
    issued = _load_decision(db, binding, event.decision_id, now)
    if event.request_id != issued.request_id:
        raise OutcomeLedgerError(409, "request_conflict")
    if event.actual not in issued.authorized_pairs:
        raise OutcomeLedgerError(409, "unauthorized_pair")
    count = db.execute("SELECT count(*) FROM (SELECT 1 FROM main.receipt_attempts WHERE decision_id=? LIMIT ?)",
                       (event.decision_id, binding.max_attempts + 1)).fetchone()[0]
    if count > binding.max_attempts:
        raise _StoreUnavailable("receipt_store_invalid_row")
    prior = db.execute("""SELECT CASE WHEN typeof(decision_id)='text' AND
             length(CAST(decision_id AS BLOB))<=128 THEN decision_id END,
             CASE WHEN typeof(attempt_id)='text' AND length(CAST(attempt_id AS BLOB))<=128 THEN attempt_id END,
             CASE WHEN typeof(payload)='blob' AND length(payload)<=? THEN payload END
             FROM main.receipt_attempts WHERE event_id=?""",
                       (_MAX_ATTEMPT_BYTES, event.event_id)).fetchone()
    if prior is not None:
        try:
            did, aid, raw = prior
            saved = _normalize_feedback(_decode(raw, _MAX_ATTEMPT_BYTES))
            if (saved.event_id != event.event_id or saved.decision_id != _opaque(did)
                    or saved.attempt_id != _opaque(aid)):
                raise ValueError
            original = issued if did == event.decision_id else _load_decision(db, binding, did, now)
            if saved.request_id != original.request_id or saved.actual not in original.authorized_pairs:
                raise ValueError
        except (TypeError, ValueError, RecursionError, OverflowError, UnicodeError):
            raise _StoreUnavailable("receipt_store_invalid_row") from None
        # Compare real normalized typed events, NOT JSON bytes or hashes.
        if saved != event or did != event.decision_id:
            raise OutcomeLedgerError(409, "event_conflict")
        return FeedbackReceipt(issued, saved, replayed=True)
    if db.execute("SELECT 1 FROM main.receipt_attempts WHERE decision_id=? AND attempt_id=?",
                  (event.decision_id, event.attempt_id)).fetchone():
        raise OutcomeLedgerError(409, "attempt_conflict")
    if count == binding.max_attempts:
        raise OutcomeLedgerError(409, "attempt_capacity")
    db.execute("INSERT INTO main.receipt_attempts VALUES(?,?,?,?)",
               (event.event_id, event.decision_id, event.attempt_id, data))
    return FeedbackReceipt(issued, event, replayed=False)



def _load_served_attempt(db: sqlite3.Connection, issued: IssuedDecision,
                         attempt_id: str) -> FeedbackEvent | None:
    # The lookup is always scoped by the exact already validated decision.
    row = db.execute("""SELECT
        CASE WHEN typeof(event_id)='text' AND length(CAST(event_id AS BLOB))<=128 THEN event_id END,
        CASE WHEN typeof(payload)='blob' AND length(payload)<=? THEN payload END
        FROM main.receipt_attempts WHERE decision_id=? AND attempt_id=?""",
                     (_MAX_ATTEMPT_BYTES, issued.decision_id, attempt_id)).fetchone()
    if row is None:
        return None
    try:
        eid, raw = row
        saved = _normalize_feedback(_decode(raw, _MAX_ATTEMPT_BYTES))
        if (saved.event_id != _opaque(eid) or saved.decision_id != issued.decision_id
                or saved.attempt_id != attempt_id or saved.request_id != issued.request_id
                or saved.actual not in issued.authorized_pairs):
            raise ValueError
        return saved
    except (TypeError, ValueError, RecursionError, OverflowError, UnicodeError):
        raise _StoreUnavailable("receipt_store_invalid_row") from None


def _load_final_row(db: sqlite3.Connection, binding: _Binding, now: int,
                     row: tuple) -> FinalReceipt:
    try:
        did, eid, raw = row
        saved = FinalOutcome.from_payload(_decode(raw, _MAX_FINAL_BYTES))
        if saved.decision_id != _opaque(did) or saved.final_event_id != _opaque(eid):
            raise ValueError
        issued = _load_decision(db, binding, did, now)
        if saved.request_id != issued.request_id:
            raise ValueError
        served = None
        if saved.served_attempt_id is not None:
            served = _load_served_attempt(db, issued, saved.served_attempt_id)
            # Previously accepted final must never lose its immutable winner.
            # Missing/failed winner on replay denotes inconsistent storage,
            # not a regular fresh-event refusal or permission to select a hedge.
            if served is None or served.outcome != "succeeded":
                raise ValueError
        return FinalReceipt(issued, saved, served, replayed=True)
    except (TypeError, ValueError, RecursionError, OverflowError, UnicodeError):
        raise _StoreUnavailable("receipt_store_invalid_row") from None


@_database_errors
def _stage_final(db: sqlite3.Connection, binding: _Binding, now: int,
                 final: FinalOutcome | Mapping[str, Any]) -> FinalReceipt:
    """Stage terminal final *evidence*, never an applied authority transition.

    One final per live decision (one decision per request in this private
    store). The scope-wide final-event namespace is independent of attempt
    events. The winner is the original accepted attempt, not fresh usage.
    Return is provisional; no callback, acknowledgement or learning here.
    """
    _require_transaction(db)
    obj = final.to_payload() if isinstance(final, FinalOutcome) else final
    result = FinalOutcome.from_payload(obj)
    data = _encode(result.to_payload(), _MAX_FINAL_BYTES)
    _prepare(db, binding, now)
    issued = _load_decision(db, binding, result.decision_id, now)
    if result.request_id != issued.request_id:
        raise OutcomeLedgerError(409, "request_conflict")
    # Both lookup columns are indexed and the bounded structural scan ran
    # before any expiry mutation. Validate any accessed saved receipt.
    query = """SELECT
        CASE WHEN typeof(decision_id)='text' AND length(CAST(decision_id AS BLOB))<=128 THEN decision_id END,
        CASE WHEN typeof(final_event_id)='text' AND length(CAST(final_event_id AS BLOB))<=128 THEN final_event_id END,
        CASE WHEN typeof(payload)='blob' AND length(payload)<=? THEN payload END
        FROM main.receipt_finals WHERE """
    prior = db.execute(query + "final_event_id=?", (_MAX_FINAL_BYTES, result.final_event_id)).fetchone()
    if prior is not None:
        saved = _load_final_row(db, binding, now, prior)
        if saved.final != result:
            raise OutcomeLedgerError(409, "final_event_conflict")
        return saved
    prior = db.execute(query + "decision_id=?", (_MAX_FINAL_BYTES, result.decision_id)).fetchone()
    if prior is not None:
        _load_final_row(db, binding, now, prior)
        raise OutcomeLedgerError(409, "request_final_conflict")
    served = None
    if result.served_attempt_id is not None:
        served = _load_served_attempt(db, issued, result.served_attempt_id)
        if served is None:
            raise OutcomeLedgerError(409, "served_attempt_not_found")
        if served.outcome != "succeeded":
            raise OutcomeLedgerError(409, "served_attempt_not_successful")
    db.execute("INSERT INTO main.receipt_finals VALUES(?,?,?)",
               (result.final_event_id, result.decision_id, data))
    return FinalReceipt(issued, result, served, replayed=False)
