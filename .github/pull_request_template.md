## Summary
Which user-visible acceptance criterion does this change meet?

## Related issue / design
Link the issue; use a closing keyword only if this actually resolves it.

## Validation
Record the tested SHA, command and observed result; identify tests not run. Link the relevant [verification map](https://github.com/AnshRoshan/llmrouter/blob/main/docs/verification.md) row or name the public surface. Include the actual CLI/HTTP/browser journey, using synthetic data. For repeat defects, show the regression failing before and passing after. For performance claims, include comparable before/after measurements.

Reviewer: on the current head, independently repeat the acceptance case before merging. Record your result in the review; do not check a box on someone else's behalf.

## Scope and compatibility
Explain affected runtimes, gateway contracts, deployment assumptions and limitations.

- [ ] Focused change with regression tests or a reason tests are unnecessary.
- [ ] Relevant Python, Node, parity, integration or documentation checks run.
- [ ] Gateway policy, authorization and privacy boundaries preserved.
- [ ] No real credentials, private prompts/logs, paid provider calls or unsupported performance claims.
- [ ] Docs, generated assets and compatibility notes updated where needed.
- [ ] Any third-party material and license notices identified.
