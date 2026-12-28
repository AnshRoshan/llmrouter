# Shipping changes

- Agree on an observable pass condition and an important failure case before coding. Fix the owning module, not each caller. The gateway owns authorization and execution; a route recommendation is not a delivery receipt.
- Start with the [feature verification map](docs/verification.md). Preserve public Python/Node behavior; keep decision-only use free of network calls and mandatory third-party dependencies.
- If a defect comes back, reproduce it against the old behavior and leave a failing-then-passing regression in CI. Remove or correct examples that teach the old behavior.
- Before merge, a reviewer other than the implementer exercises the changed public surface on the exact revision, using synthetic input. Report what happened, including checks not run. See [Contributing](CONTRIBUTING.md) for fork safety and review.
