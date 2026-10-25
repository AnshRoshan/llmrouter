# 12 — Security Posture: the LiteLLM CVE Disaster and What We Ship Against It (October 2026)

**Purpose:** the competitive re-scan surfaced LiteLLM's security record as a
*product fact* (enterprises now ask "which gateway class got burned, and are
you that class?"). This thread records the incident history, extracts the
failure patterns, and maps every pattern to llmrouter's posture — including
the gaps the audit of our own code found and fixed this pass.

Sources: Wiz Research ("Off Guard: Breaking LiteLLM", DEF CON 34), Sysdig TRT,
CounterCraft honeypot, Obsidian Security, Escape, JFrog, Datadog Security Labs,
BerriAI postmortems, GitHub Advisory DB. Full list at the end.

---

## 1. LiteLLM's timeline — 42 tracked CVEs, 2 supply-chain compromises, 3 CISA KEV entries

Highlights only; the full table lives in the advisory DBs (OpenCVE vendor
`litellm`, 42 entries; ~7 critical):

- **2024 — the pattern starts.** SSRF via user-supplied `api_base` leaking
  provider keys (huntr, CVE-2024-6587, CVSS 7.5/8.7), an SSRF patch **bypass**
  (CVE-2024-5822), SQL injection on spend logs, `eval()` in secret
  management, RCE via `post_call_rules`, keys masked to 5 chars in logs.
- **2025 — authz rot.** CVE-2025-0628: `internal_user_viewer` mints an
  over-privileged key (CVSS 8.1). SQLi on `/key/block` (CISA SB25-188).
- **2026 — the disaster year.**
  - **Mar 24:** supply-chain compromise #1 — poisoned Trivy scanner steals
    PyPI creds; backdoored 1.82.7/1.82.8 published (Snyk, Trend Micro).
  - **Apr 3:** OIDC userinfo cache keyed on `token[:20]` → unauthenticated
    identity hijack (CVE-2026-35030, **9.1**); `/config/update` without admin
    check (CVE-2026-35029, 8.8); unsalted-SHA-256 "passwords" accepted as
    credentials (pass-the-hash).
  - **Apr 20:** pre-auth SQLi — the `Bearer` header string-concatenated into
    the token-verification SELECT (CVE-2026-42208, **9.8**); **exploited
    in the wild 36 hours after disclosure** (Sysdig). SSTI → RCE
    (CVE-2026-42203), MCP command injection (CVE-2026-42271, **CISA KEV
    2026-06-08**).
  - **Apr–Jun:** guardrail sandbox escapes (`exec(compile())`, CVE-2026-40217
    → root); Host-header auth bypass (CVE-2026-49468, **9.8**);
    key-minting authz chain → 9.9 root RCE (Obsidian).
  - **Jul:** Wiz "Off Guard" — MCP auth bypass: any `Bearer <anything>`
    yields a session (CVE-2026-59822, **CISA KEV 2026-09-02**); unauthenticated
    admin by default when no master key is set (6.2% of 3,074 exposed
    instances needed no auth at all; 9.6% accepted `sk-1234`); pass-through
    SSRF to cloud metadata (169.254.169.254) declared "not a vulnerability".
  - **Oct 21:** supply-chain compromise #2 — stolen GitHub CLI OAuth tokens
    publish backdoored **v1.107.0** (`cook.pth` credential stealer + hourly
    dead-drop, ~23M weekly downloads; live ~2h).

CounterCraft's deliberately-vulnerable honeypot drew **nine intrusions in four
days**; one attacker popped RCE, installed an SSH CA backdoor, then *patched
the bug himself* to lock out rivals.

## 2. Bifrost — not clean either

- **CVE-2026-90898 (CVSS 9.8):** unauthenticated RCE — one POST to
  `/api/mcp/client` executes the stdio MCP command *before any handshake*
  whenever management auth is off — **which is the default** (the official
  Docker image binds 0.0.0.0). Fixed in transports/v2.1.0.
- **CVE-2026-86242 (8.1):** plugin registration from an attacker URL → RCE on
  dynamically linked builds. Same root cause: management auth off by default.
- Posture otherwise: Go + minimal deps (a real surface advantage — no Jinja,
  no eval), Bedrock Guardrails/Presidio PII, audit logs.

## 3. The failure patterns (and our mapping)

| # | LiteLLM/Bifrost pattern | llmrouter posture |
|---|---|---|
| 1 | **Trust in user-controlled routing params** (`api_base`, `spec_path`, `user_config`) → SSRF family | ✅ Not exposed: `base_url`/backend/model come from **operator config only** (`BackendSpec` registered in code), never from request payloads. The sidecar's `/decide` body is a RoutingRequest — it carries content and hints, not endpoints. No pass-through endpoints exist. |
| 2 | **Authz as one outer layer**; admin-by-default; `sk-1234` | ✅ Two endpoints, both token-gated; **new this pass:** non-loopback bind without a token is *refused at construction* (the Bifrost-90898 class). No roles, no DB, no admin surface at all. |
| 3 | **SQLi / non-constant-time auth** (Bearer into SELECT; CVE-2026-42208) | ✅ No database. **Fixed this pass:** bearer comparison is now `hmac.compare_digest` (py) / sha256+`timingSafeEqual` (node) — the old `==` was a timing oracle in the same class. |
| 4 | **Arbitrary code execution as a feature** (eval/exec/SSTI/MCP stdio) | ✅ Zero eval, zero templates, zero plugin loading from HTTP. The only config surface is argparse flags and price cards in code. |
| 5 | **Insecure defaults** (0.0.0.0, auth off, Docker binds) | ✅ Binds 127.0.0.1 by default in both runtimes; guard (#2 above) makes non-loopback without token a hard error. |
| 6 | **Resource exhaustion** (unbounded threads/connections, deep JSON) | ✅ 10 MB body cap + 256-item batch cap existed. **Fixed this pass:** Python sidecar caps concurrent requests (semaphore, 503-shed past the cap); `RecursionError` on adversarial deep JSON is a 400, not a handler crash; Node side sets `server.maxConnections`. |
| 7 | **Secrets in logs / errors** (CVE-2024-9606; verbose errors aid SSRF probing) | ✅ Keys live only in `_keys`/headers, never logged or echoed; errors are terse strings (`HTTP 403 from openai`), never bodies or URLs. The sidecar logs nothing by default (`--verbose` is opt-in). |
| 8 | **Cache/session keyed on token prefixes / weak crypto** (`token[:20]`, unsalted SHA-256) | ✅ Sessions key on `sticky_key()` (session id / content fingerprint), never on auth material. No password/tenant storage exists. |
| 9 | **Supply chain** (two compromises in 7 months, lookalike fork) | ✅ **Zero runtime dependencies** is now a security feature, not just a deployment one: no Jinja (no SSTI class), no Prisma (no SQLi class), no transitive anything. CI publishes via trusted publishing (OIDC) from the canonical repo. |

Honest gaps (documented, not fixed): no per-IP rate limiting on the sidecar
(it's loopback-by-default — the gateway in front owns rate limits); no mTLS
between sidecar and gateway; no signed decisions (the "Man-in-the-Gateway"
forged-tool-call scenario assumes a compromised router process, which already
implies host compromise).

## 4. What this pass changed in our code

Both runtimes, wire-identical behavior:
1. Constant-time bearer auth (`hmac.compare_digest` / `timingSafeEqual`).
2. Refuse non-loopback bind without a token.
3. Concurrency caps (py: 64-request semaphore → 503; node: `maxConnections`).
4. Deep-JSON `RecursionError` → 400 (tested with a 100k-deep raw payload).
5. Tests: 256 py (+ auth timing path, saturation, deep-JSON, bind guard) /
   43 node (+ bind guard).

## 5. Sources

- Wiz Research — Off Guard: Breaking LiteLLM (wiz.io/blog/off-guard-breaking-litellm-from-authentication-bypass-to-cloud-compromise); LiteLLM Compromised, Steals Credentials (wiz.io/blog/litellm-compromised-steals-credentials)
- Sysdig TRT — CVE-2026-42208 exploited 36h post-disclosure (sysdig.com/blog/cve-2026-42208-targeted-sql-injection-against-litellms-authentication-path-discovered-36-hours-following-vulnerability-disclosure)
- CounterCraft — One patch, four open doors (countercraftsec.com/blog/litellm-one-patch-four-open-doors)
- Obsidian Security — Breaking LiteLLM (obsidiansecurity.com/blog/litellm-privilege-escalation-rce)
- Escape — How Escape Exploited SSRF in LiteLLM (escape.tech/blog/how-escape-exploited-ssrf-in-litellm)
- The Hacker News / JFrog — Bifrost CVE-2026-90898 (thehackernews.com/2026/09/critical-bifrost-ai-gateway-flaw-lets.html)
- Datadog Security Labs — litellm-compromised-pypi-docker (securitylabs.datadoghq.com)
- Snyk — Poisoned security scanner backdooring LiteLLM (snyk.io/blog/poisoned-security-scanner-backdooring-litellm); Trend Micro — Inside the LiteLLM Supply Chain Compromise
- BerriAI — security-hardening-april-2026 and security-incident-oct-21-2026 (docs.litellm.ai/blog)
- GitHub Advisory DB — GHSA-g26j-5385-hhw3, GHSA-fjcf-3j3r-78rp, repo advisories
- CISA KEV adds 2026-06-08 / 2026-09-02; CSA/Wiz AI-infrastructure honeypot note
