# Maintainer playbook

This is the review and merge checklist for LLM Router. Keep small contributions
easy to make while protecting upstream users, gateway boundaries and release
credentials. Contributors can use the [contributing guide](../CONTRIBUTING.md)
to find tasks and reproduce the tests.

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

| Workflow | Check names |
| --- | --- |
| test | `python (3.10)`, `python (3.13)`, `node (20)`, `node (24)`, `parity` |
| gateway observation eval | `gateway-observation-report (3.10)`, `gateway-observation-report (3.13)` |

Also require every applicable path-filtered check to succeed:
[LiteLLM SDK](../.github/workflows/litellm-integration.yml),
[Bifrost plugin](../.github/workflows/bifrost-integration.yml),
[Bifrost full host](../.github/workflows/bifrost-host-smoke.yml),
[Agentgateway](../.github/workflows/agentgateway-integration.yml) and
[no-publish release validation](../.github/workflows/release-validation.yml).
Inspect the workflow path filters and the change itself. If a relevant
integration was not covered by CI, run the documented validation separately.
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
- Use the seven always-running check job names above, selecting the expected
  GitHub Actions source where available. Reconfirm the names when editing CI.
  Do not make path-filtered jobs unconditional required checks: an irrelevant
  path filter can leave them indefinitely pending. Keep relevant integration
  and package smoke checks as maintainer gates; don't arm automatic merging
  until all applicable ones have succeeded.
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
