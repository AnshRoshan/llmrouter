# Publishing LLMPrism

Both registries use the distribution name `llmprism`. The Python import
and CLI stay `llmrouter`; Node consumers import from `llmprism`.

Use the GitHub Actions `publish.yml` workflow on `main` with target `verify`
(default) to run the full test suite, build and smoke-test both artifacts,
and download the wheel, source distribution and npm tarball. Verification
never publishes anything. The `pypi`, `npm`, and `both` targets require the
`release` environment approval and publish the tested artifacts from that run.
Select separate targets for independent release versions.

## Next-release preparation

The initial [Python 0.6.0](https://pypi.org/project/llmprism/0.6.0/) and
[Node.js 0.3.0](https://www.npmjs.com/package/llmprism/v/0.3.0) packages were
published and installation-checked. Changes on `main` do not update either
registry. Prepare a reviewed version-bump and release-notes PR for the chosen
registry, keeping its package metadata and runtime/CLI version in sync.
Use an unused version. Distinguish shipped routing/API fixes from source-only
experiments and document snapshot compatibility limits (older readers retain
their [health](health-snapshot-deadlines.md) and
[session](session-snapshot-deadlines.md) deadline restoration limitations).
Run the separate [release validation workflow](../.github/workflows/release-validation.yml)
for cross-platform artifact checks before requesting a release.

## Registry setup (existing projects)

* PyPI: the 0.6.0 release already used Trusted Publishing. Confirm the
  existing publisher for `llmprism`: GitHub owner `AnshRoshan`, repository
  `llmrouter`, workflow `publish.yml`, environment `release`.
* npm: the initial package already exists. Confirm or configure the package's
  GitHub Actions trusted publisher using the same owner, repository, workflow
  and environment; allow direct `npm publish` for this workflow and enable
  account 2FA. Do not repeat the first-package ownership setup or assume the
  preceding release used this publisher. Verify the next release's provenance
  independently.
* GitHub: require maintainer approval on the `release` environment, restrict
  deployment to `main`, and disallow administrator bypass. No permanent
  registry token or environment variable is needed for trusted publishing.

Do not publish a release with an already-used version. Verify each public
registry's package/version and provenance independently after approval.
If the GitHub repository is renamed, update registry trust configurations,
project links and the GitHub Pages URL before attempting another release.

See [PyPI trusted publishing](https://docs.pypi.org/trusted-publishers/)
and [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/).
