# Canonical identity v2 (operator opt-in)

The existing Python and Node identity algorithms differ. Changing their
default hashes would destroy learned session affinity and fingerprint lookup.
Canonical-v2 is a **new namespace**, not a migration of old digests.

Use the same trusted, non-secret namespace in independently deployed sidecars
which need compatible **new** derived IDs:

```bash
python -m llmrouter serve --port 8787 \
  --identity-scheme canonical-v2 --identity-namespace tenant-a/router-pool \
  --state ./python-tenant-a-v2.json
npx llmprism serve --port 8788 \
  --identity-scheme canonical-v2 --identity-namespace tenant-a/router-pool \
  --state ./node-tenant-a-v2.json
```

Do not reuse the old state file. The default is still `legacy-v1` (no namespace).
Canonical-v2 requires an explicit nonempty operator namespace (up to 128
Unicode scalar characters, no controls). Never take it from a client request.
The namespace is not secret and is stored in the state header. The existing
gateway authentication, allowlist and policy boundaries still apply: **an
identity digest is not authorization**. Use tenant-scoped opaque explicit
`session_id` values from the gateway for real conversation isolation. Implicit
identity may group distinct conversations with identical first content;
restrict the process to its trusted tenant/pool. Caller-selected client and
profile IDs are advisory, not a security boundary. The router does not become
a new multitenant state service.

Opted-in sidecars advertise `canonical_identity_v2` on `/healthz` and successful
decision response capability headers. The operator's config, never an HTTP
body field, selects the scheme. On canonical-v2, `/decide` also uses the strict
JSON parser (duplicate keys, invalid Unicode and nonfinite numbers rejected);
semantic error responses are sanitized in this opt-in mode.
V2 outcome endpoints remain stateless and their feedback semantics unchanged.

## Exact encoding and digest

Canonical bytes are not canonical JSON text. Each value has a one-byte ASCII
tag:

- `n` null; `t` true; `f` false.
- `d` then an eight-byte IEEE-754 binary64 in network byte order. Negative zero
  normalizes to positive zero. All numbers must be finite and integer-valued
  numbers must be within ±(2^53−1); decimal numbers have binary64 semantics.
- `s`, then an unsigned 32-bit big-endian length in **bytes**, then strict UTF-8.
  No Unicode normalization or replacement of unpaired surrogates.
- `a`, then a 32-bit big-endian element count, then encoded values in order.
- `o`, then a 32-bit big-endian member count, then encoded string keys and
  values. Keys are sorted lexicographically by their raw UTF-8 bytes, not
  JavaScript property enumeration order, locale, or UTF-16 code units.

Only JSON values are accepted (Python tuples are arrays); custom objects,
non-string keys, sparse arrays, cycles, nonfinite values and unsupported
numbers fail. Input encoding is bounded to depth 64 and 16 MiB of encoded
bytes. The digest takes the first 16 bytes of:

`SHA-256(UTF8("llmrouter-identity-v2") || 00 || encode([domain,value]))`.

Lowercase hexadecimal gives a 32-character digest. Domains:

| Identity | Domain, value |
|---|---|
| `pf2:` application fingerprint | `prompt`, application |
| `ctx2:` implicit first-user session | `context`, [application, client_id, raw first user content] |
| `fp2:` fallback when no first-user content | `fallback`, [application, client_id] |
| `iv2:` cache invalidators | `invalidators`, [application, image-presence boolean] |
| Rendezvous/HRW score (when used) | `rendezvous`, [namespace, sticky_key, backend_id], interpreted as an unsigned integer |

Application is [namespace, agent_profile, ordered [role, raw content] pairs
for system/developer messages, ordered tools]. Absent client/profile identifiers are null. Raw
structured blocks, including image URLs and tool-result JSON, participate in
the hash, rather than relying on divergent text projection or JSON object key
ordering. The first user turn plus application remain stable as ordinary
conversation turns append. Changes to application tools/control messages
can intentionally start a new implicit session. Ordered arrays are not sorted.
Explicit nonempty IDs remain exactly `sid:<opaque-id>` under both schemes.
Canonical-v2 also invalidates explicit sessions when control role/content,
profile or tool schemas change, and retains image-presence coverage. These
identities do not assert provider cache hits or cover every provider-specific
cache parameter. Scoring/telemetry parity is a separate concern.

Pure APIs: Python `IdentityConfig`, `canonical_encode`, `canonical_digest`;
Node `identityConfig`, `canonicalEncode`, `canonicalDigest`. Library callers
construct the router/engine and its request with the same operator config
(`Router.pure(identity=config)` and
`RoutingRequest.from_payload(payload, identity=config)`; Node
`buildEngine(null, undefined, null, config)` and
`RoutingRequest.fromPayload(payload, config)`). The engine rejects mismatched
request configs; the deciding runtime also attaches local, non-wire decision
provenance to prevent recording a decision from another identity config. The request wire roundtrip does not carry the operator config.
Treat request data as immutable while routing. Canonical mode starts with an
engine-owned fresh in-memory session store (custom shared stores are rejected);
its matching state file is the supported restart path. Do not share resolver
or mutable learning registries across operator namespaces.

## State safety, rollback and handoff

- The legacy snapshot format `llmrouter-state-v1` is unchanged by this identity opt-in. Canonical-v2
  uses `llmrouter-state-canonical-v2`, version 2, an `identity_namespace`
  and `writer_runtime` header. State is explicitly single-writer.
- A sidecar refuses startup if the path holds a snapshot with another scheme,
  namespace or runtime. Duplicate JSON object keys are ambiguous and rejected
  by both loaders, including differently escaped spellings; canonical snapshots
  also require strict UTF-8, Unicode scalars and finite numeric values. A direct file-store save also checks compatibility
  before first use of a destination. Choose a fresh state path; never edit
  the headers to relabel legacy learned state. Changing namespace requires
  another new file. Roll back by using the old config **and original file**.
- Old implicit digest-only session keys cannot recover source prompt/context.
  No automatic import, translation, repinning or overwrite is attempted,
  including existing explicit IDs; their strings are stable but their legacy
  learned cache data stays in the legacy store.
- Same-runtime restart is tested with actual CLI and usage feedback. Complete
  Python↔Node snapshot transfer is deliberately **rejected** because mutable
  state surfaces (e.g. Python pair economics/counters) differ. Matching
  canonical identities do not imply a shared/durable/distributed affinity
  store, perfect scoring equality or cross-provider KV cache portability.

Identical raw vectors and actual CLI tests are in
`llmrouter/tests/fixtures/canonical-identity.json`,
`canonical-request-identity.json` and
`llmrouter/scripts/sidecar_canonical_identity.py`.

See the offline [legacy explicit-session migration limits](legacy-explicit-migration-rfc.md)
for concrete counterexamples and conditions a future opt-in import would need,
including the [read-only source inventory](legacy-explicit-migration-rfc.md#read-only-source-inventory-for-an-operator)
for legacy snapshot planning.
