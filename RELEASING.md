# Releasing

Releases go to PyPI from GitHub Actions with trusted publishing (OIDC), so no PyPI token is stored anywhere. `.github/workflows/release.yml` runs when a GitHub release is published:

- `build` (read-only, no OIDC token) checks that the tag matches the version, runs lint, types and tests, builds the sdist and wheel, checks them with twine and stores them as an artifact.
- `publish` (OIDC token, environment `pypi`) downloads those exact files and uploads them with `pypa/gh-action-pypi-publish`, which also attaches attestations. It installs nothing.

The workflow does nothing until the repository variable `PYPI_PUBLISH` is `true`.

## One-time setup

1. Make `bitgate/parserkit-python` public.
2. Create the PyPI account that will own the project and turn on two-factor authentication.
3. On PyPI, go to Account settings, Publishing (https://pypi.org/manage/account/publishing/) and add a pending publisher:
   - PyPI project name: `parserkit`
   - Owner: `bitgate`
   - Repository name: `parserkit-python`
   - Workflow name: `release.yml`
   - Environment name: `pypi`

   A pending publisher does not reserve the name, so publish the first release soon after. The first upload creates the project and turns the pending publisher into a normal one.
4. In the repository settings, create the environment `pypi`. Limit it to tags matching `v*`, and add required reviewers if a release should need a second person.
5. Under Settings, Secrets and variables, Actions, Variables, add `PYPI_PUBLISH` with the value `true`.

No token is needed at any step.

## Every release

1. Set `VERSION` in `src/parserkit/_version.py` (for example `0.2.0`), push it to `master` and wait for CI to pass.
2. Create a GitHub release on that commit with the tag `v0.2.0`. A tag that does not match `VERSION` stops the build.
3. When the Release workflow is green, the version is on https://pypi.org/project/parserkit/.

A version on PyPI can never be replaced. Fix a bad release with a new version, and yank the bad one if needed.

## Refreshing the preset types

`src/parserkit/_presets.py` is generated from `spec/presets.json` and `spec/preset-types.json`. Both are shared with `bitgate/parserkit-node`, which snapshots them from `bitgate/parserkit` (`npm run snapshot` there). After they change:

```sh
cp ../parserkit-node/spec/presets.json ../parserkit-node/spec/preset-types.json spec/
uv run python scripts/generate_presets.py
```

CI runs `scripts/generate_presets.py --check` and fails while `src/parserkit/_presets.py` is out of date.

## Development

```sh
uv sync
uv run ruff check && uv run ruff format --check
uv run mypy
uv run pytest
```
