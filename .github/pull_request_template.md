## What and why

<!-- One or two sentences. Link the issue: Closes #NN -->

Closes #

## Checklist

- [ ] Tests added or updated (`uv run pytest`)
- [ ] Contracts changed? Schemas re-exported (`uv run python -m shree_contracts.export`)
- [ ] Touches media timing? Golden checks run (`uv run pytest -m golden`)
- [ ] Touches an LLM node? Evals run and output still matches its schema
- [ ] Touches `infra/`? `terraform plan` reviewed
- [ ] No media, keys or state files added
