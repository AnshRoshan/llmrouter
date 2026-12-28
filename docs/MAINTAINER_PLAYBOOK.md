# Maintainer playbook

This is the review and merge checklist for LLM Router. Keep small contributions
easy to make while protecting upstream users, gateway boundaries and release
credentials. Contributors can use the [contributing guide](../CONTRIBUTING.md)
to find tasks and reproduce the tests.

## Maintainer desk

Bookmark this section for a live overview. These native GitHub links show
current repository state; access to security findings requires appropriate
repository permissions.

| View | Use it to |
| --- | --- |
| [Open pull requests](https://github.com/AnshRoshan/llmrouter/pulls?q=is%3Aopen+is%3Apr) | Review current heads, changes and CI; includes drafts. |
| [Assigned open community issues](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aopen+is%3Aissue+assignee%3A%2A+label%3A%22priority%3A+community%22) | See contributor ownership and coordinate progress. |
| [Unassigned major roadmap issues](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aopen+is%3Aissue+no%3Aassignee+label%3Aroadmap+label%3A%22help+wanted%22) | Find major feature workstreams needing an owner or design plan. |
| [Unassigned starter issues](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aopen+is%3Aissue+no%3Aassignee+label%3A%22good+first+issue%22+label%3A%22help+wanted%22+label%3A%22priority%3A+community%22) | Find bounded newcomer tasks; confirm claim eligibility. |
| [Recent Actions runs](https://github.com/AnshRoshan/llmrouter/actions) | Check queued, awaiting-approval, failed and completed workflows. |
| [Code scanning alerts](https://github.com/AnshRoshan/llmrouter/security/code-scanning) | Review security findings in the authorized GitHub Security and quality view. |

For a visual queue, set up an optional native
[GitHub Projects board](https://docs.github.com/en/issues/planning-and-tracking-with-projects/learning-about-projects/quickstart-for-projects)
with a Status field: **Backlog → In progress → In review → Done**.

- In the project's [Auto-add workflow](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/adding-items-automatically),
  select `AnshRoshan/llmrouter` and filter `is:open is:issue,pr` to add
  matching new or updated issues and pull requests. Seed existing open work
  once manually; enabling auto-add does not import existing items immediately.
- Enable the built-in [item closed and pull request merged automations](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-built-in-automations)
  to set Status to Done. Keep the intermediate status updates and assignments
  aligned with actual ownership and review; moving a card does not authorize
  a PR merge or issue closure.

This is a suggested board configuration, not a claim that a project has
already been created. Keep private vulnerability details in the restricted
security view rather than a public project board.

## Community issue ownership

The [self-claim workflow](../.github/workflows/issue-claim.yml) handles only
new, exact `/assign me` comments from human contributors on ordinary open,
unassigned community issues (see [claim eligibility](../CONTRIBUTING.md#claim-a-task)).
It runs from the default branch and rechecks the live comment, GitHub
assignability and the current issue immediately before adding the commenter.
Its token has only issue-write permission; it never checks out or executes
contributor code, invites collaborators, replaces assignees or posts public
bot replies. Roadmap, advanced, design, critical, security and maintainer-owned
work stays with the plan-and-review process. Do not relax fork CI approval
to automate ownership.

Check the issue's Assignees field and the workflow run log for a skipped or
unconfirmed assignment. If GitHub cannot assign the user, coordinate via
the issue rather than granting repository access. Automated claims are
serialized per issue; an independent manual assignment may race the API
write. Review any warning from the post-write check, and never remove an
existing assignee automatically. Reassign only after coordinating with the
current owner.

To test workflow changes locally, run
`node --test scripts/issue-claim.test.mjs` from the repository root. It
exercises the actual script against mocked GitHub APIs without a token or
network. The regular Node 24 CI lane runs these same mock contracts. The
live `issue_comment` workflow is activated only once its
definition is on the default branch; a draft PR cannot demonstrate a live
claim. Review the script and pinned official action before merging.

## Review before running or merging

1. **Triage.** Check the linked issue, scope, contribution license/attribution
   and any duplicate work. Welcome first-time contributors. Ask for focused
   changes rather than expanding the task. Use [the security policy](../SECURITY.md)
   for vulnerability reports, never public proofs containing private data.
2. **Identify the revision.** Record the PR number, exact head commit SHA and
   current target branch. Inspect the actual changed files and diff, not just
   the PR description. Check whether the change touches runtime contracts,
   gateway authorization, pricing, learning, workflows or dependency manifests
   and lockfiles. Review these areas closely; do not approve an opaque change.
3. **Review and reproduce independently.** Use a separate clean checkout and
   the project's existing tests with synthetic data or loopback mock providers.
   Inspect executable changes and build/install scripts before running them.
   For fork code, use a disposable, least-privilege environment without
   credentials, sensitive files or access to private services; restrict external
   network access for tests that do not need it. Record the tested SHA,
   commands, results and any limitations. A contributor's reported result or a
   green check alone is not an independent review.
4. **Approve fork CI if required.** GitHub may hold workflows for outside
   contributors, especially first-time contributors. After inspecting the exact
   revision and scripts, a maintainer with write access can approve the
   applicable runs in the PR's merge status panel. This is permission to run
   tests, not approval to merge. Reinspect any new head before approving again.
   See [GitHub's fork workflow approval guide](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/approve-runs-from-forks).

## Checks and merge

The ordinary PR pipelines are [test](../.github/workflows/test.yml) and
[gateway observation eval](../.github/workflows/gateway-eval.yml). Confirm all
of their check jobs finish successfully on the reviewed revision:

| Workflow | Stable gate / check names |
| --- | --- |
| test | `core-ci` (stable aggregate of all Python, Node and parity jobs) |
| gateway observation eval | `gateway-observation-report (3.10)`, `gateway-observation-report (3.13)`, `gateway-observation-report (3.14)` |

The `core-ci` job always evaluates the results of its core dependencies, so
a failure, skip or cancellation is not mistaken for a successful gate.
It also requires distinct completion witnesses from every expected matrix
leg and from parity, produced only after the required test steps succeed.
The matrix witnesses include the actual matrix size to catch missing or
unsynchronized version lanes. The individual checks (five Python versions,
three Node versions and parity) remain visible for diagnostics.
The aggregate runs without repository permissions, checkout or secrets.
It works in the normal PR/push pipeline and in the existing reusable test
workflow for manual package validation and tag-only publishing. A held,
cancelled or missing workflow is not evidence of successful testing.

These are independent Linux version lanes, not a Cartesian matrix. The Python
versions match the package's declared classifiers; Node 20 remains the package
minimum and 22/24 are additional tested lines. Every core lane runs its full
unit suite and the default and learned offline CLI baseline gates. The single
parity lane checks cross-runtime decisions/eval reports, an actually trained
portable v2 checkpoint loaded by both CLIs and loopback sidecars, and the
generated browser engine without repeating full unit suites. The portable
checkpoint check compares selected routes and learned quality on the shared
synthetic fixtures, not the legacy modeled prompt-cost differences.
The gateway reporter uses standard-library synthetic fixtures, not realized
provider quality, billing or savings evidence.

Also require every applicable path-filtered check to succeed:
[LiteLLM SDK](../.github/workflows/litellm-integration.yml),
[LiteLLM tariff replay](../.github/workflows/litellm-tariff-replay.yml),
[Bifrost plugin](../.github/workflows/bifrost-integration.yml),
[Bifrost full host](../.github/workflows/bifrost-host-smoke.yml),
[Agentgateway](../.github/workflows/agentgateway-integration.yml) and
[no-publish release validation](../.github/workflows/release-validation.yml).
The no-publish artifact validation runs for relevant packaging/test-workflow
changes or on explicit manual dispatch. It builds a wheel from its sdist and
packs npm artifacts, then installs both locally without dependencies or a
registry and tests offline CLI stdin and authenticated loopback outcome receipts
outside the checkout. Its four OS/version pairs are Linux 3.10/20 and 3.14/24,
Windows 3.12/22 and macOS 3.13/24. On Windows the expected npm shim must exist;
the installed CLI JS entry runs directly through Node for process cleanup.
This does not exercise live providers or imply every OS/version combination
has been tested. Inspect the workflow path filters and the change itself. If a
relevant integration was not covered by CI, run the documented validation separately.
An absent, skipped, cancelled or awaiting-approval check is not a successful
test. Rerun transient infrastructure failures; investigate regressions rather
than waiving the gate.

Before merging, refresh the PR and verify the current head matches the
reviewed, tested SHA, discussion blockers are resolved and the PR is
mergeable against current `main`. If the author pushes more changes or the
base advances in a way that affects validation, inspect the updated diff and
repeat the applicable tests. Resolve conflicts with the contributor; do not
force-push their branch or replace their work arbitrarily.

Prefer GitHub's normal PR merge or squash merge, preserving contributor
authorship and co-author attribution. Do not copy the change into an unrelated
maintainer commit. Once merged, verify the PR is marked merged, its intended
changes are present in `main`, and its linked issue is resolved as appropriate.
Watch the resulting `main` CI and investigate failures. Merge approval is not
authorization to publish a package or deploy a site.

## Native security scanning and dependency review

The [CodeQL security-scanning workflow](../.github/workflows/codeql.yml)
analyzes Python and JavaScript/TypeScript source on pull requests to `main` and
pushes to `main`, including the adapters, tests, scripts and handwritten web
code. The [configuration](../.github/codeql/codeql-config.yml) excludes only
generated website engine/demo/hero bundles; their handwritten project sources
remain in scope. Review generated changes and regenerate them from source;
CodeQL does not independently scan the bundled upstream library or certify
the generated bytes.
It runs on GitHub-hosted runners with pinned official action revisions, no
dependency install or project build, no persisted checkout credentials, and
only the permissions needed to read source and upload code-scanning results.
Go's CodeQL extractor does not offer no-build analysis; retain the existing
Bifrost Go and ABI-host validation rather than running unreviewed build
commands as part of security scanning. This does not claim CodeQL Go coverage.

Inspect the `CodeQL (python)` and `CodeQL (javascript-typescript)` jobs,
and review any new or baseline findings in GitHub's code-scanning results.
A completed analysis job is not proof of no vulnerabilities, or an
independent PR approval. An absent, skipped or failed scan is not evidence of
a clean scan. For a vulnerability or potentially sensitive finding, use
[the private reporting policy](../SECURITY.md). Never bypass fork review
or grant a fork write tokens to make a scan succeed. GitHub's
[pull request SARIF upload exception](https://docs.github.com/en/code-security/reference/code-scanning/workflow-configuration-options)
allows code-scanning results uploads for ordinary `pull_request` workflows
without giving forks general write permissions.

This is advanced CodeQL setup. Confirm both jobs successfully analyze and
upload results on a reviewed PR and on `main`, with GitHub displaying the
expected tool/alerts, before considering required checks. Do not enable
default setup at the same time: it can block advanced workflow uploads.
If an existing default setup or repository configuration prevents analysis,
leave the rollout unverified, report the conflict and resolve the configuration
deliberately; do not disable settings or switch to privileged fork workflows
to bypass the error. See GitHub's [setup options](https://docs.github.com/en/code-security/concepts/code-scanning/setup-types)
and [compiled-language build modes](https://docs.github.com/en/code-security/reference/code-scanning/codeql/build-options-for-compiled-languages).

Manually review every dependency-manifest, lockfile, action pin and build-
script change. Compare the new direct/transitive versions and provenance
against the baseline; check advisories for newly introduced dependencies
and track existing baseline vulnerabilities separately. The native
[dependency review action](https://docs.github.com/en/code-security/concepts/supply-chain-security/dependency-review)
is available for public repositories with dependency graph support, but the
graph and comparison API have not been verified for this repository. There
is no automated dependency-review check yet. Do not infer a clean dependency
review from its absence. After confirming the graph works and coverage of the
tracked manifests, consider an ordinary PR-only, pinned dependency review
action that fails on high/critical newly introduced vulnerabilities. A missing
or unsupported dependency graph is an explicit limitation, not a bypass or
a passing review.

## Recommended one-time repository settings

The following is a proposed configuration for the repository owner to review;
this document does not activate or assert any settings.

- Protect `main` using a ruleset or branch protection rule. Require a pull
  request, an independent approving review of the latest changes, stale-review
  dismissal on new commits, and successful status checks. Require branches
  to be up to date before merging. Block force pushes and branch deletion.
  Avoid broad bypass privileges. A maintainer cannot approve their own PR;
  a single-owner project needs a second trusted reviewer for owner-authored
  changes if independent reviews are mandatory.
- After the new `core-ci` check has been emitted successfully on an ordinary
  PR, a repository administrator can select that stable check name from the
  `test` workflow as the required core status, selecting GitHub Actions as
  its expected source where available. There is no need to separately
  require each core runtime-version name. Keep the always-running gateway
  observation report jobs above as separate required checks. When changing
  a matrix, update the matching completion witnesses and expectations in
  the workflow together; the required core check name stays unchanged.
  This documentation does not activate branch protection.
  Do not make path-filtered integrations or package validation unconditional
  required checks: an irrelevant path filter can leave them indefinitely
  pending. Keep relevant integration, security scanning and package smoke
  checks as maintainer gates; don't arm automatic merging until all
  applicable ones have succeeded.
- Enable the repository's **Allow auto-merge** option only after establishing
  the branch rules. Opt in per reviewed PR; it is not blanket permission to
  merge arbitrary contributions. If the head changes, repeat review and
  validation before re-enabling auto-merge. See [branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
  and [auto-merge settings](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-auto-merge-for-pull-requests-in-your-repository).
- Preserve the existing fork workflow-approval protection. Keep CI on
  GitHub-hosted runners rather than exposing trusted infrastructure to forks.
  Use least-privilege read-only CI tokens and never expose secrets or write
  tokens to fork jobs. Keep automatic workflow PR approval disabled.
  Never use `pull_request_target` to check out, build or execute untrusted
  pull request code to bypass approval. Review workflow permissions, dependency
  changes and release triggers separately. See [Actions settings](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository).

If a required gate cannot be verified, leave the PR open and explain what is
missing. A quick, specific review is more helpful than an unsafe merge.
