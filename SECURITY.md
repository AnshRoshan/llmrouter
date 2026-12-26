# Security reporting

Please do not post exploitable details, provider keys, prompts, affected tenant data, or private logs in a public issue or pull request.

Use GitHub's [Security tab](https://github.com/AnshRoshan/llmrouter/security) and select **Report a vulnerability** if private vulnerability reporting is available. If it is not available, open a non-sensitive issue requesting a private reporting channel; omit exploit details and identifying information until a private channel is established.

A useful private report includes the affected package/runtime and version or commit, a minimal sanitized reproduction, the expected versus actual security boundary, impact, and any proposed mitigation. Use local mock providers and data you own; do not test against someone else's deployment or disclose real credentials.

The router is normally a private loopback sidecar or library. The gateway must independently enforce authentication, eligible deployments, retries, and authoritative execution/billing. See [wire contract](docs/sidecar-wire-contract.md) and adapter-specific deployment limitations. Public exposure is not a supported substitute for secure transport or gateway authorization.

Maintainers will triage reports and coordinate remediation where possible. Fixes and advisories depend on impact and verification; no response-time or supported-version guarantee is implied. Keep vulnerability details private while remediation is coordinated.
