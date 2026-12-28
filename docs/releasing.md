# Publishing LLMPrism

Both registries use the distribution name `llmprism`. The Python import
and CLI stay `llmrouter`; Node consumers import from `llmprism`.

Use the GitHub Actions `publish.yml` workflow on `main` with target `verify`
(default) to run the full test suite, build and smoke-test both artifacts,
and download the wheel, source distribution and npm tarball. Verification
never publishes anything. The `pypi`, `npm`, and `both` targets require the
`release` environment approval and publish the tested artifacts from that run.
Select separate targets for independent release versions.

## Registry setup

* PyPI: pending trusted publisher project `llmprism`, GitHub owner
  `AnshRoshan`, repository `llmrouter`, workflow `publish.yml`, environment
  `release`.
* npm: establish ownership of the first verified package via an interactive
  publish (or staged publish and approval) from the verified tarball. Enable
  account 2FA. Once the project exists, open its npm package settings and add
  a GitHub Actions trusted publisher using the same owner, repository,
  workflow and environment; allow direct `npm publish` for this workflow.
  Test the new trusted publisher promptly using a new package version.
* GitHub: require maintainer approval on the `release` environment, restrict
  deployment to `main`, and disallow administrator bypass. No permanent
  registry token or environment variable is needed for trusted publishing.

Do not publish a release with an already-used version. Verify each public
registry's package/version and provenance independently after approval.
If the GitHub repository is renamed, update registry trust configurations,
project links and the GitHub Pages URL before attempting another release.

See [PyPI trusted publishing](https://docs.pypi.org/trusted-publishers/)
and [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/).
