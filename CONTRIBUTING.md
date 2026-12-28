# Contributing to LLM Router

Welcome! LLM Router is an independent cache-aware routing engine with optional gateway integrations. You do not need paid provider access to contribute.

Maintaining the project? Open the [Maintainer desk](docs/MAINTAINER_PLAYBOOK.md#maintainer-desk) for the live review, ownership, CI and security queues.

## Find a task

- [Own a major feature](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3Aroadmap+label%3A%22help+wanted%22): multi-PR workstreams with defined milestones; see the [feature roadmap](ROADMAP.md#own-a-major-feature).
- [Good first issues](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22): small, bounded starter tasks.
- [Help wanted](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22): community contributions.
- [Roadmap](ROADMAP.md): product stages, priorities and design proposals.

## Claim a task

- For an open, unlocked, unassigned ordinary community issue labeled both
  `help wanted` and `priority: community`, add a new issue comment containing
  exactly `/assign me` (no other text or trailing whitespace). The self-claim
  workflow attempts to assign that issue only to you. Check the issue's
  **Assignees** field before starting; GitHub may not allow an assignment.
- Major roadmap or advanced issues, design proposals, and maintainer-owned,
  critical or security work are not self-claimable. Comment with the slice
  you want to own, your approach and tests, and coordinate with a maintainer
  before implementation. Discuss architecture/security-sensitive changes
  before coding; use [SECURITY.md](SECURITY.md) for private reports.
- If the assignment does not appear, ask a maintainer on the issue rather
  than repeating the command. Issues already assigned to someone remain
  theirs; coordinate with them. Assignment is not repository write access,
  approval of a PR or permission to run held fork CI. Small fixes remain
  welcome without an advance assignment.


## Develop and test locally

Before implementing a feature, agree on a user-visible pass condition and failure case. Start with the [feature verification map](docs/verification.md) to pick a public entry point, a regression test and a real journey. For a recurring defect, demonstrate the regression test fails on the affected revision and passes after the fix. If only docs changed, run the documented example or describe the link/content check instead.

Fork this repository in GitHub, clone your fork, and create a descriptive branch off current upstream main. Open a pull request back to this project's main branch. Contributors do not need direct repository write access.

Python 3.10+ and Node.js 20+ are supported. From the repository root, create and activate a Python virtual environment (on Windows use the platform-specific activation command), then run:

```bash
python -m venv .venv
# Activate .venv in your shell before installing.
python -m pip install -e "llmrouter[dev]"
(cd llmrouter && python -m pytest)
(cd npm/llmrouter && npm install --no-audit --no-fund && npm test)
```

The parenthesized commands use a POSIX shell; alternatively enter each directory and run its command, then return to the repository root. For shared engine changes, run both runtimes and parity:

```bash
(cd llmrouter && python scripts/parity_bundle.py)
(cd npm/llmrouter && node scripts/parity.mjs)
python llmrouter/scripts/sidecar_http_parity.py
python llmrouter/scripts/sidecar_outcomes_http.py
python llmrouter/scripts/sidecar_final_http.py
python llmrouter/scripts/sidecar_canonical_identity.py
python llmrouter/scripts/sidecar_transport.py
python llmrouter/scripts/sidecar_cost_coverage.py
```

For website navigation, visual assets, local preview and Pages deployment, see the [website contributor notes](docs/website.md). For playground changes, rebuild and verify generated assets:

```bash
(cd npm/llmrouter && npm run build && node scripts/sync-engine.mjs && npm run build:demo)
node --test website/tests/*.test.mjs
```

For evaluation changes, run the existing regression gates and offline report:

```bash
(cd llmrouter && python -m llmrouter eval --data eval/v0/cases.jsonl --ci --json --baseline eval/v0/baseline.json)
(cd llmrouter && python -m llmrouter eval --data eval/v0/cases-learned.jsonl --quality-model eval/v0/quality-checkpoint.json --ci --json --baseline eval/v0/baseline-learned.json)
python -B -m unittest discover -s llmrouter/eval/gateway -p 'test_*.py' -v
python -B llmrouter/eval/gateway/report.py llmrouter/eval/gateway/example.synthetic.jsonl
```

See [CI](.github/workflows/test.yml) and the relevant integration README for the current complete test matrix. Use loopback mock providers or synthetic fixtures, not actual provider keys or paid requests.

## Pull requests and review

- Keep changes focused; link the issue and describe the user-facing behavior, tradeoffs, and limitations.
- Preserve Python/Node contract parity where applicable, backward compatibility, and explicit gateway authorization/eligibility. Do not add mandatory core dependencies without design review.
- Add regression tests; report actual commands/results and any tests not run. Do not weaken evaluation gates merely to make tests pass.
- Keep passwords, keys, prompts, tenant identifiers, private traces, and proprietary data out of public issues, fixtures, code and logs. Synthetic examples must be clearly marked; estimated or synthetic savings are not real-world measurements.
- Maintain safe fork-based CI: don't expose credentials to untrusted contributions. Maintainers review before merging, especially changes to workflow permissions, authentication, billing and learning.
- Follow the [Code of Conduct](CODE_OF_CONDUCT.md).

First-time contributors may see GitHub Actions waiting for maintainer approval.
Maintainers use the [review and merge checklist](docs/MAINTAINER_PLAYBOOK.md)
to review the exact revision, approve safe CI runs and merge tested changes.

## Licensing

This repository uses the [Apache License 2.0](LICENSE), consistent with both packages. Submit only material you have the right to contribute under it; preserve applicable copyright, attribution and third-party license notices. Section 5 of Apache 2.0 explains the default terms for intentionally submitted contributions. Identify third-party material and its license in your pull request. If licensing is unclear, open a discussion in an issue before adding it. No separate CLA is required by this contribution guide.

Thanks for helping make routing more reliable and useful.
