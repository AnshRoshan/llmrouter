# Local snapshot session deadlines

The existing local session snapshot field `expires_in` is a **signed age**,
not a remaining positive lifetime. It is the saved monotonic clock minus a
real nonzero session expiry. Session lookup and preceding-turn legacy feedback
use the existing strict `now > expires_at` expiry boundary.

- Negative age means a known future deadline when saved. Restore the remaining
  duration at the new monotonic origin. Refuse unrepresentable forward
  arithmetic instead of inventing a deadline at equality.
- Positive age means already expired. If rebasing at a younger clock gives a
  negative deadline, preserve it. If the arithmetic would instead yield the
  zero sentinel or round back to the restored clock, use a strictly earlier
  nonzero expired deadline. It must not become live or renew learning.
- Zero remains the historical **unset deadline** sentinel for old snapshots
  (including missing or null fields). Old data cannot distinguish that
  sentinel from a real nonzero deadline exactly at the saved clock.
  New writers include the optional `expires_at_set: true` marker only for a
  real nonzero deadline whose signed age is exactly zero. A new reader
  restores that equality as the restored clock, so it remains live *at*
  that boundary and expires on a later tick. At restore clock zero this
  cannot be represented without discarding the sentinel; refuse restoration
  rather than silently creating an immortal pin or adding a future delay.

The marker is valid only as literal true with an explicit numeric zero
`expires_in`. Explicit ages must be finite numbers. Invalid marker/age or
unrepresentable clock arithmetic refuses restore before any session or
backend health state is changed. The legacy-v1 and canonical-v2 format,
version, identity and runtime boundaries are unchanged. Older readers ignore
the new marker and retain their old restoration limitation.

The existing local clock contract remains unchanged: lifetimes are rebased,
**not** reduced for wall-clock downtime. Snapshot restoration is not evidence
of current physical provider cache residency, cross-replica session coherence
or safe migration between identity schemes. Legacy feedback must still be
an unambiguous report for the completed preceding turn, per the
[HTTP wire contract](sidecar-wire-contract.md). This expiry correction does
not identify a delayed old-frame receipt whose attribution is absent.

The shared offline tests exercise actual file export/import and feedback
(including disjoint cost coverage and trace) in both SDKs under both identity
schemes. Expired restored sessions yield fresh decisions and unpriced stale
feedback, not revived EWMA. The exchange diagnostic exercises only shared
legacy session expiry fields and touch semantics, not full snapshot
portability or cross-runtime cache learning.

```sh
(cd llmrouter && python -m pytest -q tests/test_session_snapshot_deadlines.py)
(cd npm/llmrouter && npm run build && node --test test/session-snapshot-deadlines.test.mjs)
python -IB llmrouter/scripts/session_snapshot_deadline_parity.py
```

See also [local health deadline snapshots](health-snapshot-deadlines.md).
