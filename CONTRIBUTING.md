# Contributing

## One-time setup on a new machine

```powershell
# 1. Tools: git, GitHub CLI (gh auth login), uv, and Terraform >= 1.9 for infra work
uv sync --all-packages
uv run pre-commit install          # git hooks for this clone
```

## Day to day

1. Pick an issue from the current milestone and create a branch: `feat/m1-pauses`, `chore/ci-cache`, `fix/render-sync`.
2. Commit on the branch. The pre-commit hooks run ruff, formatting, mypy on contracts, secret and media checks,
   and refuse commits straight to `main`.
3. Push and open a PR with `Closes #<issue>`. The `ci-ok` check must be green; squash-merge.

## Guards that are always on

| Guard | Where |
| --- | --- |
| No direct commits to `main` | pre-commit `no-commit-to-branch` + branch protection |
| No media files, keys or Terraform state in git | pre-commit `no-media-or-keys`, `gitleaks`, `detect-private-key`, `.gitignore` |
| Files over 5 MB blocked | pre-commit `check-added-large-files` |
| Contracts and their JSON Schemas stay in sync | pre-commit `contracts-schema-sync` + CI `contracts` |
| No breaking contract change without a version bump | CI `contracts` (`scripts/schema_breaking_check.py`) |
| `uv.lock` matches the `pyproject.toml` files | pre-commit `uv-lock` + `--frozen` installs in CI |
| Terraform formatted, valid and linted | CI `terraform` |
| Dockerfile linted, image builds, size < 2.5 GB, no critical CVEs | CI `docker` |
| Dependencies audited | CI `security` (pip-audit) + Dependabot |

## Labels and milestones

Labels, milestones and the planned issues come from `scripts/github/plan.json`.
To add planned issues, edit that file and run `uv run python scripts/github/sync.py --repo vij2mail/jinni-editor`
(it never creates duplicates). Repository settings and branch protection: `scripts/github/apply-repo-settings.ps1`.
