# Local snapshot health deadlines

The in-process circuit breaker and Retry-After gate protect backend eligibility.
Session lifetime restoration has a separate [session deadline contract](session-snapshot-deadlines.md).
The existing local snapshot fields `open_until_age` and `rate_limited_until_age`
are **signed ages**, computed as save monotonic clock minus a nonzero deadline:

- Negative age: the gate was active at save. Restore its remaining duration as
  the new monotonic clock minus that signed age. It remains unavailable until
  that deadline, not merely lower ranked.
- Positive rate-limit age: the gate was already due. Clear it, never make the
  elapsed limit future again.
- Positive circuit age: the circuit had reached HALF_OPEN, where admission
  still requires a free canary slot until a real success. Rebase the elapsed
  deadline; if the new monotonic origin is too young, use the current positive
  clock as its due deadline. Do not make it future again or silently close it.
- Zero was historically the closed/unset sentinel. When a nonzero circuit
  deadline exactly equals the save clock, new writers include the optional
  `open_until_set: true` marker beside its zero age. New readers interpret
  that exact case as due HALF_OPEN. Absent-marker zero remains closed (old
  data cannot distinguish equality). Older readers tolerate the added field
  but retain their old restoration limitations.

Both the legacy-v1 and canonical-v2 snapshot formats retain their existing
identity/version and runtime boundaries. Missing/null deadline ages retain
the old zero default. Explicit ages must be finite numbers; the optional
marker is only valid as literal true with an explicit numeric zero circuit
age. Invalid age/marker or impossible clock arithmetic refuses restore before
sessions or backend health are changed. At monotonic zero a due circuit
cannot be represented by the existing positive-deadline HALF_OPEN state, so
restore refuses rather than closing it or inventing a future delay.
Programmatically configured SDK backend IDs are own serialized health keys,
including JavaScript's special property name `__proto__`; a snapshot must not
lose a backend's cooldown/circuit merely because of its name. The stricter
fleet-file ID grammar is unchanged.

The existing local snapshot clock contract is unchanged: remaining duration
is rebased, **not** reduced for wall-clock downtime. This is not evidence
of provider cache lifetime, actual provider availability, or a distributed
gateway signal. In-flight attempts and occupied canary slots still reset on
restore because the old execution ended. Only a real subsequent success
closes an elapsed circuit. The existing exponential circuit backoff remains
capped at 60 seconds, including after a restart with prolonged failure history.

## Offline verification

Both SDK suites share the fixed-clock
[fixture](../llmrouter/tests/fixtures/health-snapshot-deadlines.json).
They exercise real snapshot writer/restore and exact-pair decisions, including
active circuit and cooldown, expired/due gates, younger clocks, exact equality,
zero sentinel, one-canary admission, malformed-field nonmutation and clock
overflow, and repeated failed recovery probes after more than a thousand
consecutive failures. The Python execution regression also verifies buffered
and streaming fallback through canned transports. Test without a provider:

```sh
(cd llmrouter && python -m pytest -q tests/test_health_snapshot_deadlines.py)
(cd npm/llmrouter && npm run build && node --test test/health-snapshot-deadlines.test.mjs)
python -IB llmrouter/scripts/health_snapshot_parity.py
```

The last diagnostic exchanges actual legacy snapshots in both directions and
checks health fields and routing eligibility only. It does not establish
complete Python↔Node snapshot portability or relax canonical mismatch refusal.
