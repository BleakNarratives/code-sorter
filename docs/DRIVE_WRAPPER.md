# Thin Google Drive Wrapper Design

Status: design only for the Drive wrapper. No wrapper module, Drive folder, or live remote write exists yet. The ingest loop guard is implemented in `sorter.ingestor`, the backend-neutral pipeline core (plan hash, approval, additive copy, verify, rollback) is implemented in `sorter.pipeline`, and `sorter.local_backend` provides a local-folder backend for offline runs only.

## Goal

Give `code-sorter` one small, auditable place that talks to Google Drive. The wrapper converts a short list of allowed storage actions into `rclone` calls. Sorting rules, path checks, plans, approvals, verification, and rollback stay in `code-sorter` core code and in `docs/PIPELINE.md`.

## Repo and command boundary

| Area | Owner | Commands | Drive access |
| :--- | :--- | :--- | :--- |
| Sorting pipeline and Drive wrapper | `code-sorter` repo | `python -m sorter ...` | Read now; additive writes in a later phase |
| Clipboard gate and shell release | `galli` repo | `galli ...` | None |

- Galli keeps its own repo, docs, tests, state, and tag format (`@gate`). It does not call the wrapper, does not hold Drive credentials, and does not import `sorter`.
- `code-sorter` does not import Galli, read the clipboard, or run shell hooks. The wrapper contains no clipboard, tag, or shell code.
- The only shared thing is the machine, and only if the user runs both tools there. There is no shared config, database, or job state.

## Wrapper shape (next phase)

One module: `sorter/drive.py`. It wraps one storage backend behind a small interface. rclone was the proposed backend. The backend is now TBD because rclone auth is changing. The adapter uses argument lists, never a shell, with UTF-8 JSON output where the backend supports it.

The wrapper is thin on purpose:

1. It does not choose files to sort or skip. `sorter.ingestor` passes paths. Exclusion rules run first, and directory patterns such as `.git/**` and `node_modules/**` match at any depth.
2. It does not validate Windows names or collisions. `sorter.safe_paths` does that before any call.
3. It does not approve writes. A write call accepts only an operation record that has already passed the plan hash, approval, and journal checks in `docs/PIPELINE.md`.
4. It does not keep its own state. Plans, journals, and reports stay in local `data/jobs/`.

### Allowed operations

| Method | Current rclone form | Effect | Phase |
| :--- | :--- | :--- | :--- |
| `list(remote_root)` | `rclone lsjson --recursive` | Read listing | Move the existing `list_remote` call behind it |
| `download_to_temp(remote_path, temp_path)` | `rclone copyto` | Local temp file only | Move the existing call behind it |
| `hash(remote_path)` | `rclone hashsum SHA-256` | Read hash | Next phase, verify only |
| `copy_to_new(source, target)` | `rclone copyto --immutable` after a target-absent check | New remote path only | Next phase, approved additive copy |
| `delete_output(target)` | `rclone deletefile` | Delete one journaled output | Last phase, rollback only |

The table shows the rclone form used by `sorter.ingestor` today. If the backend changes, the method names and rules stay the same and only the adapter changes.

Rules the wrapper enforces on every call:

- A remote must be `name:path`. The wrapper refuses any path outside the job root after normalization.
- `copy_to_new` works only inside the same rclone remote (server-side copy) and only under the job target root.
- `copy_to_new` confirms that the target does not exist, then uses `--immutable`. It never overwrites.
- `delete_output` accepts only an output path that rollback listed from the journal. It never deletes a source path.
- Every failure raises one error type with the rclone stderr text. Callers stop the batch.

### Not in the wrapper

- No Google API client library and no OAuth code. The storage backend holds the login (for example `rclone config`).
- No move, overwrite, rename, or trash of originals.
- No archive unpacking, no code execution, no content decisions.
- No Galli clipboard or gate logic.

## Drive layout

Read scope: the job's `--remote` path (for example `gdrive:some-folder`), read-only.

Write scope (later phase): one new area at the top of the same remote, `gdrive:_code-sorter/<job-id>/...`. Nothing outside it is written. Originals stay as they are. The local job state stays beside the hopper:

```text
data/
  hopper/
  hopper.hopper.jsonl
  jobs/<job-id>/
    plan.json
    approval.json
    journal.jsonl
    verify.json
    rollback.json
```

## Loop guard

A job can read a Drive path that contains the folder it writes to. Without a guard, the next job sees its own output as new input and copies it again. These rules stop that loop. They apply to any storage backend.

- Discovery always skips `_code-sorter/**` at any depth, even when `--remote` is the Drive root or an ancestor of the write area. Use the same any-depth matching as `.git/**` and `node_modules/**`. Implemented: `_code-sorter/**` is in `DEFAULT_EXCLUDE_PATTERNS` in `sorter/ingestor.py`.
- The wrapper refuses any source path inside `_code-sorter/`. That area is output only, never input. Implemented: `plan_batch` marks such paths `reject_write_area`, and `list_remote` and `execute_batch` refuse a source root or item inside the write area.
- Keep the hopper, the repo, and job data on a local disk. Never place them inside a Drive mount or a folder synced with Drive. Never run `rclone sync`, `rclone bisync`, or a similar sync tool on them.
- Take one source listing, freeze it in the plan, and do not rediscover files during apply. Re-running the same approved plan refuses existing targets, so it adds nothing.

## Constraints found in the current Drive

A read-only check on 2026-12-22 found no `code-sorter`, `galli`, or `hopper` folder in My Drive root. No folder or file was created.

- Native Google Docs, Sheets, Slides, and Forms have no raw bytes or SHA-256 from Drive. The plan marks them `unsupported_google_native` and skips them in the first release. Add export rules later as a separate, explicit policy.
- Shared drives and shortcuts need separate read tests before they join a job. Shortcuts are not followed.
- Drive rate limits and rclone retry limits can pause a large job. Batches and the journal must let a job resume safely.

## Fit with `docs/PIPELINE.md`

| Pipeline stage | Wrapper role |
| :--- | :--- |
| Discover | `list()` only |
| Download | `download_to_temp()` with the existing size and hash checks |
| Audit | None; local files only |
| Plan | None; the plan reads the hopper manifest and catalog |
| Approve | None; approval is a local file with the exact plan hash |
| Apply | `copy_to_new()` for journaled additive operations |
| Verify | `list()` and `hash()` to check remote outputs |
| Rollback | `delete_output()` for outputs in the journal only |

## Open choices before the wrapper is built

1. Storage backend: rclone was the proposed choice. rclone auth is changing, so the backend is TBD. Pick it before building `sorter/drive.py`.
2. Job target name: `_code-sorter` is the proposed write area. Confirm the name before any folder is created.
3. Should shortcuts be refused (proposed) or copied as shortcut files?
4. Export formats for Google-native files, or keep them skipped.
5. First live test folder: use a small folder with plain binary files only.
