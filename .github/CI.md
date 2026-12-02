# GitHub workflows and checks

[Documentation](../docs/README.md)

Workflow documentation, release procedures, issue forms and the pull request template are maintained in English. Security reports follow the [security policy](../SECURITY.md); do not disclose exploitable details in a public issue.

`workflows/ci.yml` checks source boundaries, documentation, frontend builds, client contracts, backend offline checks, and isolated startup on Windows, macOS, and Linux. The Windows startup job requires a non-system-drive `RUNNER_TEMP`, runs the native Electron desktop with a fresh instance there, and verifies npm, pip and Electron cache files inside that instance. macOS and Linux run HTTP startup acceptance. These checks do not prove native desktop acceptance on other platforms, native Keychain behavior, Docker deployment, provider OAuth, or real-model execution; those need separate environments and evidence.

The Runner compatibility matrix runs strict TLS and execution-host cleanup regressions on Windows, macOS, and Linux. It also freezes the production network modules and checks real loopback HTTPS with synthetic certificates. This covers packaged native trust verifiers, exclusive CA overrides and certificate rejection, without changing machine trust stores or contacting real model services. It does not replace full native desktop package acceptance.

The same three-platform matrix checks Agent discovery, npm installation identity, the final Node command and child environment, and DeepSeek native dependency layouts. It includes synthetic filesystem cases and real Node subprocesses where Node is available. Rosetta and differing libc identities are also simulated.

`workflows/security.yml` runs the [pinned local secret scanner](../tools/security/README.md) on the current source inventory, including tests. It does not scan private development history. Before publication, use a verified source export or squash the reviewed source into the public branch without private history.

Ordinary checks use read-only permissions, do not persist checkout credentials, and pin actions to reviewed commit SHAs. Branch pushes and pull requests run without release or production credentials. Release branch pushes and tags do not duplicate checks. See [GitHub's secure-use guidance](https://docs.github.com/en/actions/reference/security/secure-use).

`workflows/release.yml` builds Client and Hub together (or a diagnostic component subset) with shared quality checks and immutable candidates. Only the final draft upload job receives write permission. It creates a Draft Release for internal testing and never publishes it automatically. Client and Hub publication runs only after the distribution scope, third-party release evidence and Client upgrade baselines pass preflight. See [release setup and boundaries](RELEASE.md).

Dependabot proposes updates for GitHub Actions, the application and JavaScript lint lockfiles, and backend pip requirements. Review dependency changes, license evidence and secret exceptions together. Ordinary PRs use Git's file inventory and do not maintain a source manifest. Source exports generate their own manifests from committed archive bytes; archive integrity tests remain part of CI.

These workflows must run in the target GitHub repository before their platform results can be claimed. Local Windows checks do not constitute a successful GitHub Actions run.

Runner dialogue regression checks follow the shared public model-error guidance.
