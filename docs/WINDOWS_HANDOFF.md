# Windows 10 Handoff Guide

This guide keeps the heavy or risky work off the all-in-one Windows box until the machine is proven ready.

## What is done before Windows

- All code and tests run on Linux.
- Path checks use the same Windows name rules on every platform.
- Downloads use a temporary file, a size check, an atomic rename, and a SHA-256 manifest.
- Repository detection and attribution run on local files only.
- Nothing in this phase writes to Google Drive, moves files, overwrites files, or deletes files.

## What must run on Windows

Only these steps need the Windows machine:

1. Python 3.10+ and rclone must be installed.
2. Google Drive login (`rclone config`) must be done by you in a browser.
3. Real Windows file names, long paths, and antivirus behavior must be tested.
4. A small test folder on Drive must be tried before any large folder.

Do not send the whole Drive through the machine first. Use a small test folder with a few files.

## Clean recording rules

- Treat `data/hopper/` as raw recorded material. Never edit it.
- Never run code from a downloaded repository. The sorter parses files; it does not execute them.
- Keep `data/` out of git. The `.gitignore` file covers it.
- Keep the hopper manifest beside the hopper: `data/hopper.hopper.jsonl`.
- Keep generated catalogs outside the hopper: use a new empty directory such as `data/catalog-001`.
- Test with dry-run output first. Use `--execute` only after the plan looks right.

## PowerShell setup

Run these commands from the repository root:

```powershell
$env:PYTHONPATH = "."
python --version
python -m unittest discover -s tests -q
python -m sorter doctor --require-rclone
rclone listremotes
```

Plan and download one small test folder:

```powershell
$remote = "gdrive:path/to/test-folder"
python -m sorter ingest plan --remote $remote --hopper "data\hopper"
python -m sorter ingest pull --remote $remote --hopper "data\hopper" --batch-size 5
python -m sorter ingest pull --remote $remote --hopper "data\hopper" --batch-size 5 --batches 1 --execute
```

The first `pull` is a dry-run. Check every rejected path and every `needs_verify` item before you pass `--execute`.

Build the source catalog after the download:

```powershell
python -m sorter catalog build --root "data\hopper" --out "data\catalog-001" --dry-run
python -m sorter catalog build --root "data\hopper" --out "data\catalog-001"
```

## Command Prompt setup

Run these commands from the repository root:

```bat
set PYTHONPATH=.
python --version
python -m unittest discover -s tests -q
python -m sorter doctor --require-rclone
rclone listremotes
```

Plan and download one small test folder:

```bat
python -m sorter ingest plan --remote "gdrive:path/to/test-folder" --hopper "data\hopper"
python -m sorter ingest pull --remote "gdrive:path/to/test-folder" --hopper "data\hopper" --batch-size 5
python -m sorter ingest pull --remote "gdrive:path/to/test-folder" --hopper "data\hopper" --batch-size 5 --batches 1 --execute
```

Build the source catalog:

```bat
python -m sorter catalog build --root "data\hopper" --out "data\catalog-001" --dry-run
python -m sorter catalog build --root "data\hopper" --out "data\catalog-001"
```

## Safety checks on Windows

- `doctor` must pass every required check. Fix disk space, FTS5, or write access before you continue.
- `windows_long_paths` is a warning. Keep the hopper path short, such as `C:\cs\hopper`.
- `ingest plan` must show `new` files only after path and conflict checks pass.
- `needs_verify` means a local file exists without a trusted manifest record, or its size or SHA-256 does not match. Do not delete or overwrite it by hand. Inspect it first.
- `reject_unsafe_path` means Windows cannot store that name safely. Record it for a later rename plan.
- `reject_path_conflict` means two files differ only by case, Unicode form, or file-vs-folder naming. Resolve it before download.
- A failed download leaves no destination file and no manifest record. Run the same command again to retry.

## Not built yet

This phase does not write to Drive. It also has no approve/apply/rollback command for remote sorting. See `docs/PIPELINE.md` for the contract that the next phase must follow.

## Red-team checklist before live Drive writes

- Path traversal, absolute paths, drive letters, symlinks, and Windows reserved names.
- Case-only collisions, Unicode normalization collisions, and file-vs-folder collisions.
- Long paths with long-path support both off and on.
- Interrupted downloads, wrong sizes, changed remote files, and disk-full errors.
- rclone errors, lost network, expired login, and quota limits.
- Secret files, `.env` files, keys, and `.git` metadata inside downloaded trees.
- Hostile README text used as instructions by an agent.
- Rollback after a partial batch and after a full batch.
- Re-running the same approved plan twice with the same result.
