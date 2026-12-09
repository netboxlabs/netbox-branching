# Releasing

Releases are driven entirely by pushing a `vX.Y.Z` tag; `.github/workflows/release.yaml`
does the rest. Release notes are always written by hand — nothing is generated from
commit messages.

## Checklist

1. **Finish code and docs.** Confirm CI is green on `main` and all relevant
   documentation updates have landed.

2. **Bump the version.** From a clean tree, run
   `copier update --trust --defaults --vcs-ref=:current: --data version=X.Y.Z`. It bumps
   `version` in `pyproject.toml` and `__version__` in `netbox_branching/__init__.py`. The
   two must agree; the release workflow fails the build if they don't, on release PRs as
   well as on the tag. Resolve the `pyproject.toml` conflict by keeping the
   `netboxlabs-netbox-branching` name with the new version, and keep this repo's
   `README.md`. PyPI rejects local versions such as `1.2.3+local`.

3. **Update the change log.** Add the release's entries to `docs/releases.md`.

4. **Compatibility.** Add the release's row at the top of the table in
   `COMPATIBILITY.md`.

5. **Push the tag.**

   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

   The workflow builds an sdist and wheel, runs `twine check --strict`, verifies the tag against
   `pyproject.toml`, `AppConfig.version` and the wheel metadata
   (`scripts/verify_release_tag.py`), verifies the wheel ships templates and migrations
   but not tests or bytecode (`scripts/verify_wheel_contents.py`), rebuilds a wheel from
   the sdist, and smoke-tests a clean `--no-deps` install. Only then does it publish to
   PyPI via OIDC trusted publishing and attach the artifacts to the GitHub release.

6. **Write the release notes.** If the GitHub release already existed, the tag push just
   attaches artifacts to it. If the tag was pushed on its own, the workflow leaves an
   empty draft release to paste the notes into and publish.

7. **Post-release.** Verify the package is available on PyPI and that a fresh
   `pip install netboxlabs-netbox-branching==X.Y.Z` installs the new version.

## Hotfix process

For an urgent fix on a published version, branch from the release tag, apply the fix,
and follow the same checklist with the patched version number:

```bash
git switch -c hotfix/X.Y.(Z+1) vX.Y.Z
# ...commit the fix, then run steps 2 to 4 with X.Y.(Z+1)...
git tag vX.Y.(Z+1)
git push origin hotfix/X.Y.(Z+1) vX.Y.(Z+1)
```

Write the release notes as in step 6, then merge the hotfix branch back into `main`.

## Pre-releases

The tag must match `vX.Y.Z[designation]`, and the designation is what makes a
pre-release. Versions are compared after PEP 440 normalisation, so a beta is cut by
setting the version to `1.3.0b1` in both files and pushing either spelling:

```bash
git tag v1.3.0-beta1 && git push origin v1.3.0-beta1   # or: git tag v1.3.0b1
```

PyPI receives `1.3.0b1`, which `pip install netboxlabs-netbox-branching` skips unless the
user opts in with `--pre` or pins the exact version. The draft GitHub release is marked
as a pre-release automatically.

## Rehearsing a publish

Running the release workflow manually (`workflow_dispatch`) from a `v*` tag publishes to
Test PyPI instead of production PyPI. This requires a trusted publisher configured for
the project on Test PyPI.

## See also

- [Contributing](contributing.md) for the pre-release development flow.
