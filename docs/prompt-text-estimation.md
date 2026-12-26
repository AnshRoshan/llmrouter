# Prompt estimates are text heuristics, not provider tokenization

The router estimates known textual input using the configured character/token
ratio, including the newest input, prior message text, tool schemas and
retrieval text. The reusable-prefix estimate is a separate subset used when
modeling possible cache reads; it is not evidence of an actual cache hit.
Actual provider/gateway counters are authoritative for charges.

Textual content blocks (including input/output text), tool-call names and
arguments are included. Known typed content arrays inside tool results are
traversed for textual content; recognized native image, audio, video, file
and other non-text content block representations are not counted as ordinary
text. Unrecognized blocks in a recognized provider content array are skipped.
Plain structured tool output (including application records with unfamiliar
`type` fields) and tool-call argument JSON are approximated as compact text.
If a gateway sends encoded media as literal textual JSON or a string, rather
than recognized native modality blocks, that is counted as supplied text;
the scorer cannot infer an unknown provider's binary/media schema from
arbitrary JSON.
If a gateway strips fields from the canonical messages (e.g. separate
top-level provider `tool_calls` fields), the estimator cannot recover that
missing content. Compact structured JSON lengths are a heuristic, including
numeric formatting differences between runtimes. Unsupported modality accounting and provider message
rendering require the actual provider tokenizer/usage. The character estimate
is neither a complete modality cost, a context-window guarantee nor an
invoice. Gateways retain responsibility for provider-side constraints.

The reusable-message boundary is deliberately conservative and contiguous:
leading system/developer instructions can form part of the reusable prefix;
the newest user/tool input group and its appended or interleaved control
messages are full ordinary input, not guaranteed reusable cache. Only
messages before that boundary contribute to reusable system/history TTL
segment estimates. The separate tools/retrieval prefix estimate continues to
assume those fields are stable and consistently placed by the executing
gateway. A changed prompt/cache identity may still invalidate any preceding
prefix; exact execution/cache mapping belongs to the gateway.
