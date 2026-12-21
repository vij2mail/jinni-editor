# jinni-editor

Turns a raw **TAROT WITH SHREE 111** recording into an approved, branded edit on Google Cloud.
An ADK orchestrator on Agent Runtime walks seven phases, runs the heavy media work as
Cloud Run Jobs and uses Gemini only for six judgment steps. Files live in Cloud Storage
(`shree-raw`, `shree-work`, `shree-library`, `shree-output`), run state in Firestore.

Plan and issues: see the milestones and issues on GitHub (M0 Foundations to M7 Later).

## Layout

| Folder | What it is | Deploys to |
| --- | --- | --- |
| `contracts/` | Pydantic models + exported JSON Schemas shared by everything | Python package |
| `media/` | `shree_media`: the ported laptop editing code, no cloud calls | Python package |
| `jobs/` | Entry points for intake, analyze, assets, render, qc + the `shree-media` image | Cloud Run Jobs |
| `orchestrator/` | ADK app: workflow, LLM nodes, tools, guards | Agent Runtime |
| `services/` | `intake_api`, `callback_api`, `review_ui` | Cloud Run services |
| `infra/` | Terraform: `envs/dev`, `envs/prd`, `modules/` | GCP |
| `evals/` | Golden videos, LLM node evals, render checks | CI |
| `tools/jinni_uploader/` | Resumable upload from the laptop to `shree-raw` | Laptop |

## Getting started (Windows PowerShell or macOS/Linux)

```powershell
# one time: install uv  ->  https://docs.astral.sh/uv/getting-started/installation/
uv sync --all-packages          # creates .venv with every workspace package + dev tools
uv run pre-commit install       # turns on the git hooks for this clone
uv run pytest                   # unit tests
uv run pre-commit run --all-files
```

Terraform (`infra/`) needs Terraform >= 1.9 and is checked in CI; see `infra/README.md`.

## Rules

- `main` is protected: every change goes through a pull request with the `ci-ok` check green.
- Never commit media, keys or Terraform state; hooks and CI block them.
- A change to `contracts/` must update the exported schemas (`uv run python -m shree_contracts.export`).
- Originals are never overwritten: every Cloud Storage write uses `if-generation-match: 0`.

## Contributing

Branch from `main` as `type/short-name` (for example `feat/m1-pauses`), link the issue in the PR
(`Closes #12`), squash-merge when `ci-ok` is green.
