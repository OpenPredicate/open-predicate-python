# Releasing

A release is a tag, a GitHub Release, and a package on PyPI. Publishing the GitHub Release is the
trigger: [`.github/workflows/release.yml`](./.github/workflows/release.yml) checks the tag against
`pyproject.toml`, builds the sdist and wheel, and uploads them to PyPI by
[trusted publishing](https://docs.pypi.org/trusted-publishers/). There is no PyPI token anywhere.

## Cutting a release

1. Set `version` in `pyproject.toml`, for example `0.1.0`, and say in `README.md` which grammar
   versions it supports.
2. Merge that, then tag the merge commit: `git tag -a v0.1.0 -m "v0.1.0" && git push origin v0.1.0`.
3. On GitHub, draft a Release against the tag and **Publish release**.

## The one-time setup, before the first release

PyPI lets a trusted publisher be configured for a project that does not exist yet (a *pending
publisher*), so the first upload goes through the workflow like every later one, and nobody has to
upload from a laptop.

1. Sign in to PyPI with the account that should own the project, and go to
   **Your account → Publishing → Add a new pending publisher → GitHub**.
2. Fill in:

   | Field | Value |
   | --- | --- |
   | PyPI project name | `openpredicate` |
   | Owner | `OpenPredicate` |
   | Repository name | `open-predicate-python` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

3. On GitHub, create the `pypi` environment under **Settings → Environments**, and add a required
   reviewer if publishing should need a second person.

The first release then creates the project on PyPI and claims the name. A pending publisher does
not reserve the name until that happens, so release soon after configuring it.

**Don't rename `release.yml` or the `pypi` environment.** The trusted publisher is bound to both,
and a mismatch fails the upload.

## Checking a release

```bash
python -m venv /tmp/op && /tmp/op/bin/pip install openpredicate==0.1.0
/tmp/op/bin/python -c "import openpredicate; print(openpredicate.GRAMMAR_VERSION)"
```

PyPI attaches the workflow's provenance attestation to each file it receives by trusted
publishing. It is shown on the file's page on pypi.org.
