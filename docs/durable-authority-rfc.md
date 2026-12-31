# Durable authoritative affinity: transaction contract (proposal)

Scope: [#121](https://github.com/AnshRoshan/llmrouter/issues/121). Design proposal and bounded private proofs: optional storage for the existing trusted authoritative-affinity coordinator, not a gateway, generic learning database or implementation of session re-entry. Current in-memory defaults, v1, stateless v2, routing policies, gateway ownership and `--state` semantics remain unchanged.

## Why a snapshot is not enough

The prototype intentionally has process-local authority. Both [coordinators](../llmrouter/src/llmrouter/affinity_outcomes.py) and their [ledgers](../llmrouter/src/llmrouter/outcomes.py) use process-local random secrets and indexes. The ledger commits a final receipt before the coordinator releases its reservation and updates the live session; those actions are not a durable transaction. The [Node coordinator](../npm/llmrouter/src/affinity_outcomes.ts) follows the same order. The [private HTTP mode](authoritative-affinity-http.md) already forbids `--state`; [canonical identity](canonical-identity.md) specifies separate, same-runtime, single-writer snapshots with no authoritative ledger.

A keyless SDK diagnostic on base `e773b992` confirmed two independent coordinators accepted the same scoped session/request, returned different decision and internal session keys, and rejected cross-instance feedback with 404. Injecting a failure in Python's usage-application step **after** ledger final acceptance left bootstrap absent; repeating the exact final returned `replayed` with no mutation. A new coordinator could not recognize that decision. These reproduce documented limits, not a guarantee the existing prototype should already survive failure.

## Minimum transaction contract

- **Ownership and identity.** A dedicated operator-configured authenticated tenant/gateway/pool boundary selects storage. The gateway still verifies stable explicit session ownership, current exact model/backend allowlist, dispatch and actual final delivery. Use durable domain-separated HMAC scope/session keys, scoped logical request/decision/event identifiers, and a versioned identity/configuration envelope bound to an operator-provided stable secret/key ID. Durable rows may contain validated opaque host-generated or router-issued wire IDs and exact model/backend route IDs, but not raw user/client/session IDs, supplied session references, prompts, provider cache keys or credentials. Never use the caller's request fields to select a storage scope. Separate session incarnation/version from pending request generation. A matching ID alone cannot establish authorization or cache warmth.
- **Bounded records.** Persist only validated normalized plan metadata (exact authorized pairs, identity fingerprints, generation, expiry), immutable attempt/final records and indexes, pending reservation, committed receipt/result and session pin/recorded turns/allowed EWMA state. Use per-scope unique constraints and compare-and-set on generation/incarnation, with finite caps for decisions, pending, sessions, pairs, attempts and bytes. No eviction of live authority for capacity. Retain deduplication for the complete decision window, including completed finals and failed/cancelled outcomes; expiry removes dependent indexes together. Idempotence is bounded by that window, not forever.
- **One transaction per accepted transition.** Read a detached snapshot to score outside storage locks; then atomically revalidate its generation/absence, unexpired state, request uniqueness, capacity, app/invalidator identity and reservation, and commit issuance plus fixed deadlines together. If the snapshot changed, retry only safe detached calculation or reject; never dispatch or execute a selector/provider call inside a write transaction. Revalidate actual eligible pairs at the host immediately before dispatch. Lost plan acknowledgement remains fail-closed, not safe replay of a plan for execution.
- **Attempt acceptance.** Under the same scoped transaction boundary, validate the exact issued request/decision and immutable actual authorized pair; an identical normalized event is a no-op replay. Attempt-event IDs are unique per authenticated scope across live decisions; attempt IDs are unique within a decision. Reject conflicting event reuse or a new event reusing an attempt ID in that decision. Final-event IDs occupy a separate scope-level namespace, with one final per scoped logical request. Late valid attempts after final acceptance remain immutable attempt evidence and cannot alter the final or count a turn. Attempts alone never create/learn a pin or refresh expiry. No external side effects inside a transaction.
- **Final acceptance and application.** In a single transaction validate the final against an already accepted successful actual attempt, or a valid no-winner failure/cancellation; reject unknown/wrong-scope/conflicting/invalid finals before authority or receipt mutations (valid-clock expiry maintenance is described below). Atomically commit the final, immutable result, the matching pending generation release and, only if permitted by the existing coordinator policy, bootstrap or same-exact-pair pin/turn/EWMA/idle-expiry changes. An absent-session bootstrap pins the actual authorized delivered pair, even if different from the planned pair; an existing-pin mismatch cannot repin, learn or refresh TTL. A valid stale final can remain ledger evidence but cannot consume a newer pending generation, update an expired/recreated session, or refresh learning. Only an accepted successful final on the relevant unchanged pin (or initial bootstrap on actual served route) updates state. Missing observations are not zero; keep existing learning-status semantics.
- **Crash and retry.** Before commit, none of that transition is visible to another process; rollback permits the same verified event to be accepted later. After commit but before acknowledgement, retry reads the durable immutable result and returns the existing replay/no-new-mutation semantics, never increments the turn or extends TTL again. An uncertain commit is not permission to apply again or reroute: only reconcile by the same scoped immutable IDs while retained. Store the original result atomically even if the current replay response continues to report no new mutations; do not pretend a replay proves the client saw the original acknowledgement. This is atomic, at-most-once application of each accepted eligible transition while retained: a valid ineligible final may apply zero session changes. It guarantees neither availability nor exactly-once provider execution, payment, or client delivery.

## Clock, outage and migration

Current coordinator time is monotonic and process-relative. Do not serialize or compare its raw values across replicas/restarts. Use one explicitly trusted storage time domain, one finite, representable clock reading per transaction and finite, representable forward deadlines. Fix pending/decision deadlines at issuance (`pendingTTL <= decisionTTL`); session expiry is independent, including a session expiring while its pending generation remains. Reject invalid clock/deadline arithmetic, and use conservative expiry at `now >= deadline`. Commit the persisted nondecreasing clock watermark, expiry pruning and accepted transition atomically. On a normal policy refusal after a valid clock observation (for example, an expired decision, stale snapshot or capacity refusal), commit only the watermark and due expiry maintenance; roll back the rejected operation's writes, for example with a transaction savepoint. Otherwise an expired receipt could be refused, the pruning rolled back, and an older-clock retry could resurrect it. Invalid/backward clocks and unexpected failing transactions abort fail-closed; an uncommitted or uncertain clock observation is not grounds to restore authority. A local fixture may inject a deterministic clock. Production must document a trustworthy elapsed-time source across restarts; if clock/epoch continuity cannot be established, refuse to restore warm authority or unexpired reservations from uncertain time. A forward jump can conservatively expire early; a backward jump must not renew or resurrect. Never use replay/lookup time as a fresh observation.

Use bounded transaction/lock timeouts; return unavailable (503) rather than bypass authority, infer a warm pin, erase state, or issue a second plan under a silent in-memory fallback. Any separate explicitly stateless deployment must have different negotiated capability/namespace and cannot consume these receipts. Reject unsupported version/key/scope/config on startup before overwriting data; the operator must explicitly choose a new empty durable store and stop/reconcile outstanding work before switching modes. Preserve existing JSON files and never import ambiguous legacy/canonical local digests, learned predictions or partial ledgers. Rollback after draining/reconciling outstanding requests starts a cold authority boundary with a distinct namespace and path; preserve rather than reset the old DB and original local files. It is not a seamless shared-state migration. Retain existing provider-cache uncertainty and privacy restrictions.

## Smallest next implementation and acceptance

Choose a **Python-only opt-in local SQLite reference** first: the standard-library `sqlite3` can test transactional uniqueness, CAS, rollback and restart without adding mandatory dependencies or another service. A private database per configured trust boundary on a local filesystem, finite lock wait, explicitly tested journal/synchronous settings and atomic transactions (e.g. `BEGIN IMMEDIATE`) simplify the first proof. Do not hold write locks during scoring or provider calls. Test process-crash recovery separately from power-loss claims; do not share a local SQLite file over a distributed filesystem. Node's supported 20/22/24 matrix makes a matching built-in SQLite driver across all versions a separate compatibility decision. Do not advertise cross-runtime or horizontal deployment yet. An eventual shared PostgreSQL/Redis adapter may provide remote transactions/CAS, common time and retention, but adds availability, operational, security and dependency costs; choose after the local proof and review the same invariants, not a new state platform.

### Test-only transaction evidence

The standalone [SQLite transaction proof](../llmrouter/tests/test_durable_authority_reference.py) is automatically discoverable by the Python test suite. Run only this dependency-free fixture from the repository root:

```sh
python -B -m unittest discover -s llmrouter/tests -p test_durable_authority_reference.py -v
```

Eleven synthetic tests passed locally on Linux with Python 3.12.16 and SQLite 3.55.0. Two actual spawned Python worker processes share a disposable local SQLite database (rollback journal, FULL synchronous); deterministic barriers coordinate competing issuance/receipts and process kills before commit or after commit but before the receipt response. The tests cover immutable replay, scope separation, conditional generation/CAS application, independent expiry boundaries, stale receipts, valid-clock refusal maintenance, backward-clock rejection across a new process, bounded retention, lock failure and process cleanup. The exact-deadline refusal regression prevents resurrection on a backward-clock retry.

This fixture models only a generic, already-validated synthetic receipt and state counter. It is **not** two actual sidecars, a gateway attempt ledger, delivery attestation, real affinity/learning, production authentication or clock support, a runtime storage adapter, or a power-loss/remote/multi-runtime durability proof. The synthetic IDs, fixed fixture key and injected integer clock are not production inputs. Its database and journal live in per-test temporary directories; no provider calls, network, runtime integration or new package dependency is involved. The complete implementation and acceptance below remain open under #121.

### Private normalized decision/attempt/final storage prototype

The next isolated component is [`_receipt_store.py`](../llmrouter/src/llmrouter/_receipt_store.py), a **private, unexported Python storage experiment**, not a supported durable ledger or a CLI/HTTP option. It is not wired to any coordinator or existing routing mode. Unlike the generic Boolean receipt/turn fixture above, it stages real validated `IssuedDecision`, `FeedbackEvent` and `FinalOutcome` records using the existing in-memory ledger's normalization. It has no final application, reservation, session, dispatch, learning, billing or production clock implementation. In particular it refuses a decision carrying a `learning_ref`; do not replace the live ledger with it or forward a staged receipt to the coordinator.

Only a trusted local owner initializes a deliberately empty dedicated SQLite database inside an explicit `BEGIN IMMEDIATE` transaction on a caller-owned connection with foreign keys enabled. The new private schema version 2 adds final evidence; it refuses the version-1 binding on every access and never upgrades or overwrites an older or nonempty database. There is no migration or supported persistent format. An opaque prederived scope/epoch/config binding and bounded configuration must match on every operation; no raw scope, secret, session reference or prompt is stored. Validated opaque wire IDs, normalized attempt fields and exact model/backend pairs may be retained. The binding describes a test epoch, not authenticated ownership or proof of OS clock continuity. Use one injected integer-tick observation for the entire outer transaction; the prototype has no boot/reboot, host/namespace or wall-clock recovery mechanism. It never starts or commits a transaction, and cannot certify the caller's lock mode or clock provenance. Every returned record is provisional until that caller commits; do not issue an acknowledgement or dispatch on a provisional result. An ordinary `OutcomeLedgerError` after a valid tick does not stage the rejected transition but may stage due expiry/watermark maintenance. In a single-operation transaction, commit that maintenance before reporting the refusal. If the owner deliberately groups operations at one clock sample, commit the entire staged successful set and its maintenance before acknowledging any outcome, or roll back the whole group and acknowledge none of its provisional outcomes as committed. An unexpected `_StoreUnavailable` requires rolling back the whole transaction, not a retry with a stale/unverified clock or a silent in-memory fallback.

A fixed deadline removes the decision, dependent attempt and final-event indexes together, at equality; a committed expiry refusal rejects older-clock retries. The trusted owner must mint a fresh unique decision ID for every issuance and never intentionally restage any old ID, including across restart/retention. The component rejects conflicting live request/decision IDs (one live decision per request, unlike the legacy stateless ledger), but does not mint IDs or retain indefinite tombstones. An old receipt naming the expired decision cannot bind to a genuinely fresh decision even if its logical request/attempt/event IDs are reused after retention. Restaging an expired decision ID is unsupported and can allow an old receipt to be accepted as fresh: this prototype cannot certify global ID non-reuse.

The store never evicts live records for capacity. It enforces max 1,024 decisions per dedicated store, 64 pairs per decision, 16 attempts per decision (lower explicit limits are allowed), one final per decision and bounded 128 KiB/4 KiB/2 KiB plan/attempt/final payloads, strict bounded reads of accessed records and integer ticks within safe representable bounds. A bounded scalar preflight checks existing decision/attempt/final IDs, deadlines, per-decision/global counts, orphans and payload type/size before watermark or expiry writes, even at the deadline. Oversized rows or impossible counts fail closed, not silent garbage collection. Due rows with structurally bounded but invalid JSON contents may be discarded without decoding; accessed live payloads must revalidate before acceptance. This is a trusted local-file component, not cryptographic database tamper detection or a limit on SQLite's physical journal/database size. Do not edit or import a database as a recovery procedure. Reordered fields, integral latency spelling and signed zero replay through real typed semantic equality; omitted versus explicit zero optional counters and changed exact route strings conflict. No raw JSON-byte or reserialization-hash replay test is used.

Run the actual component and differential in-memory oracle, including two spawned processes racing exact/conflicting normalized attempts and finals and killed before/after commit, with synthetic data only:

```sh
python -B -m unittest discover -s llmrouter/tests -p test_normalized_receipt_store.py -v
```

The same private store now stages real `FinalOutcome` and `FinalReceipt`
values. It accepts only a known successful recorded attempt for a successful
final, otherwise a valid failure/cancellation with no winner; a final before
its named attempt does not reserve an event ID. It persists a single immutable
normalized final per decision, with a scope-wide final-event namespace
separate from attempt events. The private store already permits only one
live decision per request. An exact final replay reconstructs the original
normalized successful attempt from the retained attempt row, rather than
replacing its usage with new data. Accessed malformed final payloads,
inconsistent IDs, missing or unsuccessful previously accepted winners are
unavailable storage, never authorization to choose another winner. Late
valid attempts are accepted as separate evidence and never alter the saved
final. Expiry removes all three row types together; no live final is evicted.

Actual tests compare normalized fresh/replayed receipts and policy refusals
with the existing in-memory ledger, exercise separately initialized scopes,
reject the old private schema without converting it, and spawn two local
processes racing exact finals and conflicting successful winners. Deterministic
process-kill barriers before commit and after commit before reply distinguish
absent final acceptance from a retained immutable replay. They use disposable
local SQLite transactions with foreign keys and FULL synchronous settings.
This is not a real host delivery attestation or a guarantee of acknowledgement.

The whole authority transition is still not implemented: final evidence here
has no reservation release, generation check, pin/turn/EWMA mutation, original
applied-state result or learning callback. A final receipt is provisional while
its transaction is open; even after commit it is only accepted evidence, not
a permission to call `should_forward`, dispatch, or apply learning. A future
coordinator must stage its immutable application result and matching release
and eligible state update atomically. No live provider, two-sidecar,
production-clock, cross-reboot, backup restoration or durable application claim
follows from this component.

### Private detached issuance compare-and-set proof

The [issuance fixture](../llmrouter/tests/test_private_authority_issuance_cas.py)
extends the separate test-only #199 final-transaction model, not the runtime
coordinator. It captures a scoped session incarnation/revision or absence
and identity metadata at one injected integer tick, commits due maintenance,
releases the transaction, scores with the actual detached Python SDK and
revalidates the exact captured image at a fresh tick inside a new explicit
write transaction. The complete bounded, validated policy image is captured
as immutable canonical bytes; scoring reconstructs a fresh detached state.
Issuance revalidates the full capture and compares the normalized image,
including measured cache history, not merely its version or deadline. Invalid
images and valid-but-different images at the same version are refused. The
injected same-version storage mismatch is a defensive consistency test, not
proof against tampering or a recovery procedure. A peer's valid final can
change both the stored revision and actual SDK score between the two
transactions. The stale plan must never be rebound to that new image. The
fixture checks natural absence-to-present,
exact expiry, and expiry/recreation with the same numeric revision but a new
incarnation, alongside a freshly rescored positive control. These are
synthetic exact-pair grants and a private typed capture, not a signed client
token or a real gateway admission check.

Two spawned processes race the same logical request and distinct requests for
one session. Another connection and a freshly opened connection observe
either both the committed decision/pending records or neither after process
death between their inserts or after commit before the plan acknowledgement.
Duplicate lost-ack requests remain refused while retained, not reissued for
execution. Scope/epoch/config/key mismatch and malformed captures cannot
write authority. Ordinary stale refusals may commit due expiry/watermark
maintenance only. The short-lived absence witness is a fixture bound, not a
tombstone or general absence-to-present-to-expired-to-absence ABA protocol.

```sh
python -B -m unittest discover -s llmrouter/tests -p test_private_authority_issuance_cas.py -v
```

This demonstrates only a private synthetic transaction pattern on a fresh
explicitly initialized local file with injected test ticks. It does not
migrate #198, #199, or JSON stores, establish a trustworthy clock across
reboots/namespaces, mint production IDs, authenticate a tenant, prove
end-to-end delivery or provide a supported durable sidecar capability.

### Synthetic committed issuance identity across retention

The separate [issuance-serial fixture](../llmrouter/tests/test_private_authority_issuance_serial.py)
exercises the owner responsibility left open by the earlier fixtures. In the
read/score/CAS fixture, the synthetic proposal's decision ID was derived from
the logical request. After a restart at exact decision expiry and pruning all
retained rows, repeating that logical request can produce the same expired
ID. A delayed exact old attempt/final can then bind to the new pending
reservation, even with a different generation. This is an explicitly
unsupported owner behavior, not a vulnerability claim about a deployed
coordinator.

The new fixture uses a deliberately distinct configuration and an empty
local file with one bounded synthetic issuance serial. It gives accepted
issuance distinct test-only decision and generation labels and stages the
serial in the **same** transaction as CAS/decision/pending insertion. Two
independently admitted sessions in competing spawned processes commit distinct
serials and their matching generations. Separate spawned processes exercise
exact retention and reject the old immutable
attempt/final before admitting fresh synthetic evidence on a new decision;
no pin, turns or cache usage are inferred from the expired receipt. Process
death after staging but before commit leaves none of the three records
visible. An unexpected post-stage injected fault, even one shaped like an
ordinary policy refusal, rolls back the whole transaction rather than
committing rejected authority. A rolled-back, never-acknowledged serial is
reusable only because no provisional plan left the transaction. Process death
after commit but before
the reply leaves all three visible; duplicates remain refused while retained
and the next accepted issuance after expiry has a different serial. A
single retained scalar avoids indefinite receipt tombstones; exhaustion
fails closed instead of wrapping/resetting it. Issuance refuses malformed or
missing serial metadata and mismatched binding, and no prior fixture database
is upgraded. All attempts
and clock ticks are invented; a lost plan acknowledgement is never treated as
a dispatch permit.

A deliberate negative control opens an older consistent disposable SQLite
copy with the **same** test binding and a later injected tick: the counter
can repeat an ID previously acknowledged on the newer file. This proves the
local serial is **not** rollback detection. The demonstrated invariant is
limited to one never-restored database under the unchanged synthetic binding,
not global or cryptographic ID uniqueness, safe backup restore, power-loss
durability, trusted epoch/key/clock selection, or a production decision-ID
format. A real owner must independently resolve those design requirements.
No public API, storage migration, sidecar capability or runtime ID minting
changes follow from this fixture.

```sh
python -B -m unittest discover -s llmrouter/tests -p test_private_authority_issuance_serial.py -v
```

### Future implementation acceptance (synthetic data, no provider credentials/calls):
1. **Two real local authoritative sidecar processes** under the opt-in mode share the reference DB; either can accept known valid attempts/finals. Race identical scoped request IDs and distinct requests for one session: exactly one reservation, other duplicate/busy; restart and retain only verified, unexpired state. A lost plan ack must never authorize another dispatch.
2. Race matching and conflicting attempt/final receipts; reject cross-decision attempt-event reuse in one scope but allow the same attempt ID in different decisions and the same symbolic attempt-event/final-event ID in separate namespaces. Late valid hedges cannot alter one immutable final winner, count another turn or renew TTL. Failure/cancellation never bootstrap. An absent session bootstraps on its actual authorized delivered winner even when alternate to the plan; an existing-pin mismatch never repins, learns or refreshes. A final before its named successful attempt is rejected but may be retried after the attempt arrives.

   After storage/reload, revalidate bounded normalized event payloads and preserve the same runtime's [Python](../llmrouter/src/llmrouter/outcomes.py) or [Node](../npm/llmrouter/src/outcomes.ts) replay comparison semantics, not raw request bytes or a naive reserialization hash. Reordered fields and equivalent latency numbers (`1`/`1.0`, `-0.0`/`0`) must replay. Valid omitted versus explicitly zero cache-miss counts or changed exact route strings (including NFC/NFD variants if both are authorized) must conflict; explicit null numeric fields remain invalid. Preserve the authenticated scope, separate event namespaces and original accepted final winner despite late valid attempts. This is a semantic comparison contract, not a shared cross-runtime byte encoding.

3. Kill a sidecar before the final transaction commits and immediately after commit but before response. Another process/restart recovers all-or-none receipt/reservation/pin/turn/EWMA changes. Replay the same final, including representation-equivalent payloads, and compare exact state and stored original result; rejected/uncertain commit never triggers provider calls. Use deterministic barriers, not sleeps to simulate transaction/crash ordering.
4. Expire session/pending/decision independently at the boundary; stale final may not resurrect session, clear a newer reservation or reapply a turn. Advance clock across downtime; detect rollback/unknown/nonfinite clock, unrepresentable deadline and invalid pending/decision TTL configuration. Exercise atomic expiry pruning/watermark and retention/capacity without live eviction. Test same symbolic IDs across isolated scopes; wrong scope indistinguishable from unknown, scope/key/version mismatch refuses without modifying DB.
5. Exercise lock timeout/unavailable/corruption fail-closed behavior and verify unchanged v1/stateless/current authoritative in-memory CLI and package behavior. Check identifiers in storage/logs are permitted opaque wire or exact route IDs, never raw user/client/session IDs or original references; raw content and credentials are also prohibited. Run the same acceptance contract in both runtime implementations before declaring any cross-runtime shared backend; each host independently needs trusted final-delivery attestation. [#73](https://github.com/AnshRoshan/llmrouter/issues/73) specifically remains Bifrost's final-delivery proof boundary.

No supported production storage backend, new runtime capability, distributed durability guarantee, invoice accuracy or provider-cache savings is shipped by this note, its test-only proof or the unconnected private prototype.
