# Safe Sorting Pipeline Contract

This document defines the contract for the next phase. The backend-neutral core of stages 4-8 is implemented in `sorter/pipeline.py` with tests, and `python3 -m sorter job` drives it with an offline local-folder backend (`sorter/local_backend.py`). The Drive backend (`sorter/drive.py`) is still TBD. The contract keeps the raw copy clean and makes every later action reversible.

## Core rules

1. The hopper is read-only raw material. Copy from remote to hopper; never edit files in place.
2. A file is identified by its SHA-256 content hash, not only by its path.
3. Every remote write starts from an immutable plan file with a plan hash.
4. No remote write happens without an explicit approval that names the exact plan hash.
5. The first remote write mode is additive only: copy into a new `_sorted/` area. Originals stay untouched.
6. No delete, move, or overwrite runs in the first release.
7. A separate verifier checks the result from disk. It does not trust the worker process.
8. Rollback removes only outputs listed in the job journal. Originals are the rollback source.
9. Downloaded code is never executed. Unknown archives are not unpacked automatically.
10. The core stays Python standard-library only and MIT. rclone stays the storage adapter behind the thin wrapper described in `docs/DRIVE_WRAPPER.md`.

## Stages

### 1. Discover

- Run `rclone lsjson --recursive` as a read-only call.
- Apply exclusion patterns before any download.
- Validate every path for Windows rules, traversal, and collisions.
- Record every rejected path instead of renaming it silently.

### 2. Download

- Plan in batches. Default to dry-run.
- Download each file to a temporary file in the destination folder.
- Check the byte count against the listing.
- Hash the file with SHA-256.
- Rename the file into place without overwriting anything.
- Append the record to the hopper manifest and fsync it.
- Resume by trusting only manifest records whose local file still matches size and SHA-256.

### 3. Audit

- Run `catalog` to detect repository boundaries, origins, and licenses.
- Run `route`, `index`, `dupes`, and `outline` on the local hopper.
- Write all generated reports outside the hopper.
- Keep unknown or rejected files in quarantine. Do not guess a license or owner.

### 4. Plan

A plan is a JSON file. It contains:

- `schema_version`
- `plan_id` (SHA-256 of the canonical plan body)
- `remote`, `hopper`, and source snapshot values
- `repos`: each detected repository with its complete file list, sizes, hashes, origin, and license
- `operations`: only approved operation types (first release: `copy_additive`)
- `source_path`, `target_path`, `size`, `sha256` for each operation
- `policy`: additive-only flag, overwrite flag (false), delete flag (false)
- `verification`: checks required before the plan can be marked complete

The plan must fail if any repository in scope lacks a verified record for any file.

### 5. Approve

- The user runs an approve command and enters the exact plan ID, or writes an approval file that contains it.
- Approval is per repository or per explicit plan scope.
- An approval does not carry over to a changed plan. Any input change creates a new plan ID.
- Approval also requires a disk-space check and a short summary of total bytes.

### 6. Apply

- Refuse if the plan hash, approval hash, or source hashes do not match.
- Append a `started` event to the journal before each operation.
- Use rclone server-side copy within the same Drive when possible to avoid re-upload.
- Write to a new path only. Refuse an existing target.
- Append `finished` or `failed` to the journal and fsync.
- On failure, stop. Keep completed outputs for inspection. Do not continue blindly.

### 7. Verify

- Re-read the plan from disk.
- Re-hash local outputs.
- Compare remote listing before and after.
- Run a remote check for copied files.
- Write a verification report with counts, mismatches, and missing files.
- Mark the plan complete only if every required check passes.

### 8. Rollback

- Read only the journal entries for the selected plan ID.
- Remove only outputs created by that plan, and only after the user asks.
- Never touch original files.
- Record the rollback itself in the journal.
- If a remote delete is added later, move items to Drive trash first and keep a retention window.

## Proposed state files

```text
data/
  hopper/                     raw files, never edited
  hopper.hopper.jsonl         verified download records
  catalog-001/
    catalog.json
    ATTRIBUTION.md
  jobs/
    001-sort/
      plan.json
      approval.json
      journal.jsonl
      verify.json
      rollback.json
```

## Failure rules

- Partial download: no destination file, no manifest record.
- Size mismatch: fail the batch item and leave no destination file.
- Existing destination: refuse to overwrite and report it.
- Unsafe or conflicting path: reject before download or before any write.
- Changed local file: mark `needs_verify`; do not overwrite it silently.
- Failed verification: stop completion and keep the plan open.
- Missing or damaged manifest: fail loudly. Do not guess.

## Implementation map

The core is backend-neutral. A backend is any object with `list`, `stat`, `hash`, `copy_to_new`, and `delete_output` methods; paths are relative to the job remote root. `LocalFolderBackend` serves one local folder for offline runs. The `job` CLI commands (`plan`, `approve`, `apply`, `verify`, `rollback`) call the same functions; apply and rollback are dry-runs unless `--execute` is given.

| Stage | Functions in `sorter.pipeline` |
| :--- | :--- |
| Plan | `build_plan`, `compute_plan_id`, `write_plan`, `load_plan`, `validate_plan` |
| Approve | `make_approval`, `approve_plan`, `load_approval`, `check_approval` |
| Apply | `apply_plan` (refuses a changed plan, approval, source, or existing target; fsynced journal) |
| Verify | `verify_plan` (writes `verify.json`; `complete` is true only when every check passes) |
| Rollback | `rollback_plan` (removes outputs named by started, finished, or failed journal events for that plan ID; ignores refused events; writes `rollback.json`) |

## Test gates for the next phase

1. Unit tests for plan hashing, approval matching, refusal on mismatch, and rollback. Done in `tests/test_pipeline.py` with an in-memory fake backend (success, partial failure, failed-copy leftovers, retry refusal, changed remote files, rollback limits), plus `tests/test_cli_job.py` for the job CLI flow with the local-folder backend.
2. Fake rclone tests for success, partial failure, retry, and changed remote files. Open until the backend adapter is built.
3. Windows tests for path rules, collisions, long paths, and a test folder. Open.
4. A real small Drive folder test with read-only plan, additive copy, verify, and rollback. Open.
