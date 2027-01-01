# Agent Rules

This repository is the public clean copy of `code-sorter`. These rules apply to every model, tool, and agent.

## Hard blocks

- Never merge, cherry-pick, copy, or rebase from the local archive checkout, `reconcile/openhands-contract`, `backup/local-openhands`, or old commit `3ac2575`.
- Never push a branch that contains `reconcile/openhands-contract` or old history from before the 2026-12-22 rewrite. Only push clean commits that descend from the current remote `main`.
- If git reports unrelated histories, a forced update to an unknown commit, or commit `3ac2575`, stop and report it.
- Never commit secrets, tokens, emails, real device paths, harvest dumps, zip bundles, ledger/index databases, or `.env` files. Use placeholders such as `/path/to/sample`.
- Never force-push or change repository visibility. Keep the repo public and clean; never push old local history.
- Never disable secret scanning or push protection.

## Before every commit

- Run `git status --short` and confirm that no local or private files are staged.
- Run `PYTHONPATH=. python3 -m unittest discover -s tests -q`. All tests must pass.
- Check the diff for real device paths, home-directory paths, API key values, and email addresses.

## Workflow

- Keep the scope small. Use the Python standard library only.
- Use `python3 -m sorter ...` for CLI commands.
- `modules extract` must write only under `--out`, with `enabled: false`, and must never change source files.
- `catalog build` must write only under `--out` and never change the hopper.
- `ingest pull` stays dry-run unless `--execute` is given. Never weaken path checks, collision checks, size checks, no-overwrite checks, or manifest verification.
- Do not add remote write, overwrite, move, or delete operations without an immutable plan hash, explicit approval, independent verification, and rollback per `docs/PIPELINE.md`. Never execute downloaded code.
- Never commit hopper data, hopper manifests, or catalog output.
- Legacy files in `staging/` use placeholder paths and are not imported by the package. `staging/loosie_sorter_FIXED.py` deletes files; read it before running it.
