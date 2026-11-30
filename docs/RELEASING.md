# Releasing CodeKiln

## One-time setup

1. In the GitHub repository, go to **Settings → Environments** and create `pypi`.
2. In your PyPI account's **Publishing** settings, add a pending GitHub Trusted Publisher for the
   project name `codekiln`. The first successful upload creates the project. If you already own
   `codekiln` on PyPI, add the publisher from the project's **Manage → Publishing** page.
   [PyPI project setup](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)

   | Publisher field | Value |
   | --- | --- |
   | Owner | `loktrishal-05` |
   | Repository | `CodeKiln` |
   | Workflow filename | `release.yml` |
   | Environment | `pypi` |

GitHub Actions uses OpenID Connect to authenticate to PyPI. The setup needs zero PyPI API credentials in GitHub.

## Rehearse on TestPyPI first

1. Sign in to TestPyPI and register a Trusted Publisher there with the same fields. Use a pending
   publisher if this is the first upload of `codekiln` to TestPyPI.
2. On a rehearsal branch, set the package version in `pyproject.toml` to an unused pre-release
   version, such as `0.1.1rc1`. Add the `with` block below to the publish step in `release.yml` on
   that branch. [PyPI guide to TestPyPI uploads](https://docs.pypi.org/trusted-publishers/using-a-publisher/#publishing-to-indices-other-than-pypi)

   ```yaml
   - uses: pypa/gh-action-pypi-publish@release/v1
     with:
       repository-url: https://test.pypi.org/legacy/
   ```

3. Enable publishing using the repository variable below. Tag the rehearsal commit with its matching
   tag (for example, `v0.1.1rc1`) and push that tag. This also creates a GitHub release. Confirm the
   wheel and source distribution appear under `codekiln` on TestPyPI, then unset the variable until
   you're ready for a production release. Keep the TestPyPI URL on the rehearsal branch only.

## Enable publishing

Go to **Settings → Secrets and variables → Actions → Variables → New repository variable** and set
`PUBLISH_PYPI` to `true`. With the variable unset or set to `false`, tag pushes create a GitHub
release and skip the `publish-pypi` job. [GitHub repository variables](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-variables#creating-configuration-variables-for-a-repository)

## Cut a release

1. Bump `version` in `pyproject.toml` to `X.Y.Z` and land the change on `main`.
2. Tag the release commit and push the tag to GitHub. Substitute the package version and commit SHA.

   ```sh
   git tag vX.Y.Z <release-commit>
   git push origin vX.Y.Z
   ```

3. Check the release workflow in GitHub Actions. After the GitHub release succeeds, `publish-pypi`
   builds and uploads the wheel and source distribution to PyPI if publishing is enabled.
