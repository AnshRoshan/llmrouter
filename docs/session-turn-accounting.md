# Logical turn accounting and the migration horizon

The migration guard and budget pacing interpret the expected turn horizon as
the estimated **total** logical turns in the current session, including the
request being scored. They use `max(1, expected_turns - turns_seen)` as the
estimated inclusive remaining horizon. The SDK precedence is:

1. The request's `expected_turns` (Node `expectedTurns`), when not absent/null;
2. the selected, configured `AgentProfile.expected_turns` (Node
   `expectedTurns`), when a nonnegative safe integer and the workload
   resolver selected that agent profile as its source;
3. the workload prior.

A profile horizon is a soft planning hint, not a grant or a budget limit.
A decision explains when it uses a profile hint, or falls back to the workload
prior because the selected profile's hint is invalid. Unknown or unselected
profiles do not contribute a horizon. This does not change the existing
workload resolver precedence when both a profile and a workload are supplied.
An explicit zero is a valid numeric
hint at either level and is clamped to the minimum horizon of one, rather
than replaced by the prior. For a new session,
the first recorded turn sets
`turns_seen = 1`; the next decision sees that one turn already recorded.
Inspection and feedback cannot consume the horizon.

| Operation | Activity / expiry | Turn count |
| --- | --- | --- |
| `SessionStore.get` or `touch` | Check expiry, update last-seen LRU; do not extend expiry | No |
| `peek` | No expiry sweep or LRU update | No |
| Ordinary decision with explicit empty `allowed_pairs` | Deny before session lookup (no expiry sweep or LRU update) | No |
| `SessionStore.put` | Refresh expiry as before | No |
| Python `Router.acomplete` / `astream` successfully completes | Record/pin as before | +1 |
| Python `note_decision` / TypeScript `recordDecision` | Explicitly record/pin as before | +1 per call |
| Legacy `note_usage` / cache feedback | Existing usage-learning path | No |
| Failed calls / partial failed streams | Existing activity/health behavior | No |
| Stateless v2 sidecar decision, attempt or final feedback | No session access or mutation | No |

A v1 sidecar prediction is recorded when it responds with a decision. It is
not evidence that a provider actually executed that decision; retries of the
v1 request and repeated explicit SDK record calls count as separate records.
The router's Python execution path records a turn only after a successful
completion, even when multiple upstream attempts were needed. This change does
not make v1 idempotent or introduce a session finalization endpoint. Nor does
it make stateful decision previews entirely mutation-free: pre-existing
fingerprint, invalidator, switching, or stranded metrics remain separate.

## Existing snapshots

Both runtimes continue to read/write `llmrouter-state-v1`. The existing
numeric `sessions[key].turns_seen` is unchanged as a wire field. A new
additive field `turns_seen_semantics` identifies the provenance:

- `recorded`: the new session's count advances once per explicit logical record.
- `legacy_lookup_baseline`: loaded from an older snapshot without a
  recognized recorded marker. The old numeric value is preserved exactly and
  incremented once for each subsequently recorded turn; it is **not** an exact
  count of historical successful completions. Older code started sessions at
  zero and incremented on lookup; no exact turn count can be recovered by
  halving/resetting it because previews and failed calls also counted.

After restart, new units of recorded turns accrue on the unchanged starting
value. The marker survives new-version Python/Node round trips; old-version
readers ignore the additive field and may themselves increment on lookup and
discard the marker on save. Re-upgrading such a snapshot classifies the count
as a legacy baseline, not exact history. Use consistent runtime versions for
a fleet; no silent migration or rewriting of historical numeric counts is
performed. A naturally expired/new session begins a fresh recorded count.
