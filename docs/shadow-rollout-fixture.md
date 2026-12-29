# Offline shadow and canary cohort acceptance

Partial [#128](https://github.com/AnshRoshan/llmrouter/issues/128) evidence only.
The [detached SDK scorer](detached-affinity-scoring.md) already supports pure
private previews: no pin/usage/health/reservation writes, classifier call, or
provider operation. The ordinary HTTP decide endpoint is not that pure seam.
Authoritative affinity HTTP plan issuance creates a reservation and must not
be used merely for shadow scoring.

## Explicit operator contract under test

Use a trusted, authenticated tenant and verified explicit conversation/session
identity from the host, not raw prompt, client-supplied tenancy, a hash of the
first user text, deployment name or a per-request UUID. No explicit authorized
session means use the native path. Isolate tenant state and eligibility in the
host before evaluating a cohort.

The proposed test encoding uses a purpose-separated secret HMAC-SHA256:

- Input: ASCII `llmrouter-rollout-v1`, NUL, then the existing
  [canonical encoding](canonical-identity.md) of the ordered tuple
  `[rollout_epoch, tenant, session]`.
- Interpret the first eight MAC bytes as an unsigned big-endian integer.
  Enroll when it is less than `floor(2^64 × basis_points / 10000)` for
  an operator-validated integer percentage in basis points, 0–10000.
- The same host secret and epoch give identical membership after restart;
  the epoch identifies the rollout cohort, not every policy revision.
  Increasing a threshold expands the same cohort monotonically. Key/epoch
  rotation is an explicit new cohort, never a hidden config change.
- The local operator kill switch supersedes cohort membership and bypasses
  preview; it changes the next proposal only, not in-flight attempts, cache
  warmth or earlier receipts. Never auto-promote.

A real host must provision durable operator configuration and a separate
secret key. The shared fixture key/identifiers are invented public test
values, **not** deployable secrets. Do not emit real HMACs, raw tenant/session
IDs, prompts, authorization pools or hidden provider metadata to user-visible
traces.

## Reproduce bounded evidence

From the repository root without live calls:

```sh
python -m pytest -q llmrouter/tests/test_shadow_rollout_fixture.py
(cd npm/llmrouter && npm run build && node --test test/shadow-rollout-fixture.test.mjs)
```

Both independent runtime tests use the same
[fixture](../llmrouter/tests/fixtures/shadow-rollout-v1.json) with six fixed
hash anchors, including same session text in distinct tenants, Unicode and
separator-like text. Fixed key/epoch and integer comparisons agree across
independent processes; this is not proof of persisted config. Two tenant
scopes have different authorized exact pairs. The registry deliberately
also contains a much cheaper unauthorized model at the same backend and
other-tenant routes. Both actual detached engines produce a different
eligible proposal from the predeclared synthetic native route. Scope A
enters a 50% canary cohort; scope B does not. The fixture checks:

- Intersect registered exact pairs with the trusted grant **before** preview.
  Empty grants and nonempty grants excluding the native intent both decline
  without preview, including when the kill switch is active; no unrestricted
  fallback.
- Shadow keeps the authorized native proposal; a sampled canary only proposes
  the eligible alternative. Kill/rollback/missing session skips preview and
  returns the authorized native proposal.
- A manufactured pre-dispatch failure/timeout signal or unauthorized candidate
  returns the native proposal. The SDK has seeded live session/health state;
  actual detached scoring, failure and rollback preserve snapshots and health
  fields, including transient admission counters. Fresh `None`/null detached
  session state is deliberately used, not a fabricated learned cache hit.

The native proposal is an invented oracle, **not an actual native pick or
provider request**. The tests execute no provider, network request or extra
native selection and do not implement timeout scheduling. They emit no
production evidence, measured savings, learning, billing, final receipt
or durable rollout service.

## Pinned SDK selector witness (still mock-only)

With `integrations/litellm/requirements.txt` installed in a disposable test
environment, the existing LiteLLM integration suite also runs:

```sh
python -B -m unittest discover -s integrations/litellm/tests -p test_shadow_native_selection.py -v
```

A separate clean child runs the actual pinned SDK 1.115.1 native
`mock_response` selector, using the shared cohort fixture and actual detached
scorer. The three registrations have distinct provider strings and exact
pairs. The independently supplied synthetic grant permits A and B; C is a
unblocked foreign model at A's backend. The preview recommends B yet the
fixture plugin passes **both** granted candidates to native filtering. With B
blocked, native selects A in shadow, killed (no preview) and manufactured
pre-preview failure cases. When A and B are both blocked, all three modes
refuse, not C. Controls reverse the block to select B and, in a separate
no-grant counterfactual, establish that C really is selectable when A and B
are blocked and nothing narrows the registered list. The actual mock response
role and content, and the SDK's synthetic deployment ID, must agree with the
fixture. The seeded router snapshot, feedback/debug context, raw health,
process-local priced/unpriced usage coverage and feedback outbox remain
unchanged. Their initial values use invented counters and feedback, not
provider observations. No guarded Python DNS/connect calls are made
(including during SDK import).

This tests selection mechanics, not HTTP gateway authorization, real provider
dispatch, actual request timeout/cancellation, in-flight rollback, latency,
learning or outcome receipts. The failed preview is a synthetic raised signal,
and the killed branch is the next proposal's fixed operator switch. The
unfiltered case is strictly a separate negative-control witness, never a
fallback. No new product plugin, policy default or permissions are introduced.

## Pinned SDK synthetic native dispatch and child deadline witness

A separate optional integration test advances the actual wire/timeout boundary
without replacing the preceding mock selector evidence:

```sh
python -B -m unittest discover -s integrations/litellm/tests -p test_shadow_deadline_native.py -v
```

The test uses pinned LiteLLM 1.115.1 in a disposable process. A fixed synthetic
host grant permits A/B; the unblocked foreign model C is in the fixture inventory
but excluded before constructing the native SDK Router. Native rules block B,
so the authorized native A route remains authoritative even though a separate
real detached preview recommends B. The configured endpoints are literal
loopback mocks, with native/transport retries and fallbacks disabled and no
`mock_response`. Count **every raw HTTP POST** independently of whether the mock
accepts its body, and verify the actual native SDK deployment ID and response:

- Completed preview: a separate process enters the real detached scorer and
  pauses at a deterministic pipe gate. Native A actually reaches its mock
  endpoint while the scorer is still blocked. Release the gate, reap the
  child, and ignore the eligible B recommendation. Exactly one A POST, no B/C.
- Real deadline: with the same entered barrier, the native task starts
  independently. Deliberately withhold the gate; an actual bounded process
  completion wait expires. Terminate/reap the child and verify no late result.
  Native A still completes with exactly one POST, no B/C. This is a deliberately
  blocked fixture process, not a benchmark of an unconstrained scorer or a
  production deadline/latency promise.
- Kill switch skips the child entirely on the next synthetic proposal; native
  A again makes one POST, no B/C. With both granted native registrations blocked,
  the SDK refuses (native selector error with status 429), makes zero POSTs,
  and cannot substitute C despite an eligible B preview. Wrong requested group,
  empty grant or grant including foreign C declines before creating the SDK
  Router or preview child, with zero POSTs. These preflight checks operate only
  on independently supplied fixture constants, not real authenticated scope.

Both the parent and the completed child seed invented live routing state and
check that session pins/turns, fingerprints, raw health/canaries, feedback/debug
context, priced/unpriced cost coverage and the feedback outbox remain unchanged.
The child uses fresh detached null-session state in its own synthetic engine,
not a real host's persisted session, a production IPC contract or a stateful
preview. Bounded waits, child termination/reaping and mock-server teardown
cover each branch; no raw prompt, credentials or deployment records are emitted.
The actual local test was exercised with only loopback interfaces/routes and a
sanitized environment. Python DNS/connect guards are additional fixture checks,
not a general sandbox (the normal hosted integration test does not provision an
OS network namespace). There is no external collector or live model request.

This closes a **synthetic SDK** wire/child-deadline evidence gap, not authenticated
native Proxy eligibility, dynamic cohort persistence, active canary rollout,
real latency improvement, in-flight rollback, native retry attribution or final
client delivery. The host still needs authenticated exact-pair grant and native
admission proof on every real attempt; we do not install a production shadow
plugin or change the earlier pure detached API.

## Remaining host proof

The pinned [LiteLLM 1.115.1 plugin pipeline](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/router_rust/steps/plugins.py)
starts from registered models, and preserves narrowing/metadata for later
native processing. This is not proof of the actual final attempt's eligibility.
The existing [bridge](../integrations/litellm/bridge.py) always selects and
narrows; reusing its active plugin as shadow, or returning the unfiltered
registered list on a preview error, would be wrong.

A future adapter must independently obtain the authentic exact-pair grant,
keep authorization narrowing enforced even on kill/error, and leave all
native filters/admission/retry accounting intact. A bounded isolated pure
preview must not block or outlive the trusted request scope; simply wrapping
synchronous scoring in an async timeout is not sufficient. Verify the actual
native gateway with local fake providers, including filtering after preview,
timeout/cancellation, exactly one configured dispatch in ordinary shadow
mode (count independent native retries separately), and rollback. Native
receipts alone establish actual attempts; #121 limits private state/recall
across replicas. Until demonstrated, leave live shadow/canary disabled.
