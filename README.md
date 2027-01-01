# code-sorter

Local Python code ingestion, gate routing, ledger tracking, an AST unit/ref index, duplicate search, dependency-closure module planning/extraction, guarded rclone downloads, and source attribution, with one command line for all of it.

Targets Python 3.14+ (standard library only for core indexing, gates, ledger, and extraction; `rclone` is only required for `sorter.ingestor`).

## Status

- **Phase 1 is implemented:** Python AST unit extraction (`sorter.units`) and SQLite index build/update/status/search/outline (`sorter.index`).
- **Phase 2 is implemented:** normalized duplicate and near-duplicate search over indexed units (`sorter.similar`).
- **Phase 3 is implemented:** dependency closure and dry-run module extraction (`sorter.modules`).
- **Offline safety phase is implemented:** preflight checks (`sorter.doctor`), portable path checks (`sorter.safe_paths`), hash-verified batch downloads (`sorter.ingestor`, `sorter.hopper`), and local source catalog/attribution (`sorter.catalog`).
- **Pipeline core and CLI job commands are implemented:** immutable plan hash, approval gate, additive copy, independent verify, and journaled rollback in `sorter.pipeline`, with `python3 -m sorter job plan|approve|apply|verify|rollback` and an offline local-folder backend (`sorter.local_backend`).
- **Unified CLI is implemented:** `python3 -m sorter` covers index, search, dupes, outline, modules, gate routing, doctor, ingest, and catalog (`sorter.cli`).
- Gate routing, ledger tracking, and the guarded rclone ingestor are in place.
- **Not implemented yet:** the concrete Drive backend (`sorter/drive.py`) and a real Drive write test. The contract for that phase is in `docs/PIPELINE.md`.

## Quick Start

No install step is needed beyond Python 3.14+. Run these from the repository root:

```bash
PYTHONPATH=. python3 -m sorter --help
PYTHONPATH=. python3 -m sorter doctor --root .
PYTHONPATH=. python3 -m sorter index build --root . --db sorter_index.db
PYTHONPATH=. python3 -m sorter index status --db sorter_index.db
PYTHONPATH=. python3 -m sorter search run_ring --db sorter_index.db
PYTHONPATH=. python3 -m sorter outline sorter/similar.py --db sorter_index.db
PYTHONPATH=. python3 -m sorter dupes --db sorter_index.db --min-score 0.95
PYTHONPATH=. python3 -m sorter modules plan 1 --db sorter_index.db
PYTHONPATH=. python3 -m unittest discover -s tests -q
```

- `sorter_index.db` is a local index file and is ignored by git.
- `modules extract` writes only where you point `--out`. Use `--dry-run` first.
- `route --dry-run` reads an existing ledger but creates no files.
- `ingest pull` is a dry-run unless you pass `--execute`. The hopper manifest and hopper data are ignored by git.
- `catalog build` writes only under `--out`. Use `--dry-run` first.
- For the Windows 10 handoff steps, read `docs/WINDOWS_HANDOFF.md`.

## Current Capabilities

- **Gate 1 (Dedup & Lineage):** Checks SHA-256 hashes against the ledger before classification. A file with the same name and a different hash still passes to Gate 2.
- **Gate 2 (Classification):** Extracts Python AST symbols/imports for `.py` and scores text/keyword/filename rules across `TEXT_SUFFIXES` (`.ts`, `.tsx`, `.sh`, `.rs`, `.md`, `.json`). Broken Python syntax is quarantined as `syntax_broken`.
- **Gate 3 (Routing & Quarantine):** Routes matched files to target bins or quarantines duplicate, broken-syntax, third-party, or unslotted files.
- **Ingestor Origin Detection:** `extract_repo_origins` extracts `git clone` commands and repo URLs from READMEs, strips trailing markup/tags, and falls back to `dir:<name>` when no explicit origin is found.
- **AST Unit Extraction (`sorter.units`):** Extracts classes, module-level functions, and methods with source spans, exact SHA-256, a comment/formatting-insensitive normalized SHA-256, and token counts. Also extracts import, call, and base references, expanding import aliases and relative imports to dotted target names where the file path allows.
- **SQLite Index (`sorter.index`):** Scans a folder for `.py` files and writes an atomic single-file SQLite index with `meta`, `files`, `units`, `refs`, and FTS5 `units_fts`. Provides build, incremental update, status, search, and file outline.
- **Duplicate Search (`sorter.similar`):** Reads an index and finds normalized duplicate groups plus near-duplicate groups. Near-duplicates share at least one 5-token shingle and are scored with `difflib.SequenceMatcher` over normalized tokens.
- **Module Planner/Extractor (`sorter.modules`):** Builds a frozen dependency plan from one duplicate group or one unit and writes exact source slices plus `module.json` with `"enabled": false`. It never edits original files.
- **Gate Router CLI (`sorter.cli route`):** Runs files through `route_file()` and records results in the ledger unless `--dry-run` is given. It never moves or deletes files.
- **Preflight (`sorter.doctor`):** Checks Python 3.10+, SQLite FTS5, filesystem text handling, writable work directory, free disk space, rclone on PATH (optional or required), and Windows long-path status.
- **Safe Paths (`sorter.safe_paths`):** Rejects absolute paths, traversal, backslashes, control characters, Windows-invalid characters, Windows reserved names, trailing spaces or dots, long components, and relative paths over 240 UTF-16 code units. Detects case-only, Unicode-normalization, and file-vs-folder conflicts. Blocks symlink escape from the hopper.
- **Guarded Ingest (`sorter.ingestor`, `sorter.hopper`):** Plans batches of 25 new files by default, rejects unsafe or conflicting paths, downloads to a temporary file, checks size, renames atomically without overwrite, and appends SHA-256 records to a JSONL manifest with fsync. UTF-8 is used explicitly for rclone output.
- **Source Catalog (`sorter.catalog`):** Scans a local hopper for repository markers, `.git` origins, README clone URLs, manifests, and license files. Writes `catalog.json` and `ATTRIBUTION.md` under `--out`. This is a heuristic inventory, not legal advice.
- **Pipeline Core (`sorter.pipeline`, `sorter.local_backend`):** Builds an immutable `plan.json` whose `plan_id` is the SHA-256 of the canonical plan body, and refuses to overwrite an existing plan. `approve_plan` requires the exact plan ID and a disk-space check. `apply_plan` refuses a changed plan, a missing or mismatched approval, a changed source, or an existing target, then copies additively into `_code-sorter/<job_id>/` and journals every step with fsync. `verify_plan` re-reads the plan, journal, and outputs independently and writes `verify.json`; the plan is complete only when every check passes. `rollback_plan` removes outputs named by started, finished, or failed journal events for the selected plan, ignores refused events, never touches originals, and writes `rollback.json`. The storage backend is an interface (`StorageBackend`); `LocalFolderBackend` serves one local folder for offline runs, and tests also use an in-memory fake backend. The `job` CLI commands drive the whole flow.
- **Not implemented yet:** the concrete Drive backend (`sorter/drive.py`), overwrite, move, delete of originals, and a real Drive write test. `ingest pull` only copies new files from a remote into a local hopper.

## Unified CLI

Run from the repository root:

```bash
PYTHONPATH=. python3 -m sorter --help
```

The default index path is `sorter_index.db` in the current directory. The index, search, dupes, outline, and modules commands accept `--db PATH`.

```text
python3 -m sorter index build  --root DIR [--db PATH] [--exclude-dir NAME] [--json]
python3 -m sorter index update --root DIR [--db PATH] [--exclude-dir NAME] [--json]
python3 -m sorter index status [--db PATH] [--json]
python3 -m sorter search QUERY [--db PATH] [--kind class|function|method] [--lang python] [--limit N] [--json]
python3 -m sorter dupes [--db PATH] [--min-score 0.70] [--json]
python3 -m sorter outline FILE [--db PATH] [--json]
python3 -m sorter modules plan GROUP --db PATH [--min-score 0.70] [--json]
python3 -m sorter modules plan --unit UNIT --db PATH [--json]
python3 -m sorter modules extract GROUP --db PATH --out DIR [--dry-run] [--min-score 0.70] [--json]
python3 -m sorter modules extract --unit UNIT --db PATH --out DIR [--dry-run] [--json]
python3 -m sorter route PATH... [--root DIR] [--manifests DIR] [--dry-run] [--json]
python3 -m sorter doctor [--root DIR] [--require-rclone] [--min-free-mb N] [--json]
python3 -m sorter ingest plan --remote REMOTE --hopper DIR [--manifest FILE] [--batch-size N] [--json]
python3 -m sorter ingest pull --remote REMOTE --hopper DIR [--manifest FILE] [--batch-size N] [--batches N] [--execute] [--json]
python3 -m sorter catalog build --root DIR --out DIR [--dry-run] [--json]
python3 -m sorter job plan --remote REMOTE --hopper DIR [--manifest FILE] --job-id ID [--job-dir DIR] [--json]
python3 -m sorter job approve --job-dir DIR --plan-id SHA256 [--free-bytes N] [--json]
python3 -m sorter job apply --job-dir DIR --backend local --root DIR [--execute] [--json]
python3 -m sorter job verify --job-dir DIR --backend local --root DIR [--json]
python3 -m sorter job rollback --job-dir DIR --backend local --root DIR [--execute] [--json]
```

The older module entrypoints still work: `python3 -m sorter.index` and `python3 -m sorter.similar`.

## Index: Build, Update, Status

```bash
PYTHONPATH=. python3 -m sorter index build --root /path/to/tree --db sorter_index.db
PYTHONPATH=. python3 -m sorter index update --root /path/to/tree --db sorter_index.db
PYTHONPATH=. python3 -m sorter index status --db sorter_index.db
```

- `--root` is the folder to scan. Only `.py` files are indexed.
- `--exclude-dir NAME` skips one extra directory name. You can repeat the flag.
- The build is atomic: it writes a temporary file next to the target and replaces the target only after the whole build succeeds. An existing index stays in place if the build fails.
- `update` compares relative path, SHA-256, size, and mtime. If nothing changed, it leaves the database untouched. If anything changed, it rebuilds the index atomically. An older schema version triggers a rebuild.
- `status` opens the index read-only and reports schema version, root, file/unit/ref/parse-error counts, and size.

### What Gets Indexed

- **Unit kinds:** `class`, `function`, and `method`.
- Classes nested inside classes, and definitions inside module-level or class-level `if`, `try`, `with`, `for`, `while`, and `match` blocks, are included.
- Decorators are part of the unit source and line span.
- Functions and methods nested inside another function are not separate units.
- Source files are decoded with PEP 263 coding cookies.
- Files with decode or syntax errors are still recorded in `files`, with `parse_error` set, zero units, and zero refs. The build continues with the other files.
- Excluded directories: `.git`, `.hg`, `.svn`, `__pycache__`, `.venv`, `venv`, `node_modules`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `.tox`, `.eggs`, `build`, and `dist`.
- Symlinked directories and files are skipped.

### SQLite Schema (version 2, `SCHEMA_VERSION = 2`)

- `meta (key, value)`: stores `schema_version` and the resolved `root`.
- `files (id, path, sha256, size, mtime_ns, line_count, unit_count, parse_error)`: one row per scanned `.py` file. `path` is relative to the index root and uses `/` separators.
- `units (id, file_id, kind, name, qualname, start_line, end_line, is_async, source, source_sha256, normalized_sha256, token_count)`: one row per extracted unit. `is_async` is `0` or `1`.
- `refs (id, file_id, src_unit, kind, target_name, line)`: `kind` is `import`, `call`, or `base`. `src_unit` is `NULL` for module-level imports and otherwise points at the referencing unit. Import aliases and relative imports are expanded to dotted targets when possible, for example `from .util import helper as h` stores `pkg.util.helper` and a call to `h()` stores `pkg.util.helper`.
- `units_fts`: FTS5 external-content table over `units.qualname`, `units.name`, and `units.source`. The index uses `unicode61` tokenization with diacritic removal. SQLite must be built with FTS5.

Normalized hashes use the significant Python tokens: comments, blank lines, indentation, and line-break layout tokens are dropped. A change to names, literals, or operators changes the normalized hash.

## Search and Outline

```bash
PYTHONPATH=. python3 -m sorter search run_ring --db sorter_index.db
PYTHONPATH=. python3 -m sorter search helper --db sorter_index.db --kind function --json
PYTHONPATH=. python3 -m sorter outline pkg/engine.py --db sorter_index.db
```

- `search` quotes each word and combines words with AND in FTS5. It opens the index read-only.
- `--kind` limits results to `class`, `function`, or `method`. `--lang` currently accepts only `python`. `--limit` defaults to 20.
- `outline` accepts a path relative to the index root or an absolute path inside the root. It lists module-level imports and units in source order.

## Find Duplicates

```bash
PYTHONPATH=. python3 -m sorter dupes --db sorter_index.db --min-score 0.70
PYTHONPATH=. python3 -m sorter dupes --db sorter_index.db --json
```

- The search opens the index read-only. It computes groups on demand and does not change the schema or any source file.
- `--min-score` sets the near-duplicate threshold from `0.0` to `1.0`. The default is `0.70`.
- `--json` prints `min_score`, `units_scanned`, and `groups`. Each group has a `group_id`, `reason`, `score`, and `members` with paths, line spans, hashes, and token counts.
- The positional database path also works with `sorter.similar`: `PYTHONPATH=. python3 -m sorter.similar sorter_index.db`.

### How Groups Are Formed

- **`exact` group:** All members have the same source SHA-256 and normalized SHA-256.
- **`normalized` group:** Members have the same normalized SHA-256 but at least one source file differs by comments, layout, or blank lines.
- **`near` group:** Members have different normalized hashes, share at least one shingle of 5 consecutive normalized tokens, and score at least `min_score` with `difflib.SequenceMatcher` over their normalized token lists.
- Groups are connected components of matching pairs. The group score is the lowest accepted pair score in the group.
- A class and a method whose line span it contains in the same file are not paired as near-duplicates.
- Units with fewer than 5 tokens have no shingles, so they can only match by normalized hash.
- Groups with more than one normalized hash use reason `near`. Groups are ordered by score (highest first), then by reason (`exact`, `normalized`, `near`), then by first member location.

## Modules: Plan and Extract

```bash
PYTHONPATH=. python3 -m sorter modules plan 1 --db sorter_index.db
PYTHONPATH=. python3 -m sorter modules plan --unit 12 --db sorter_index.db --json
PYTHONPATH=. python3 -m sorter modules extract 1 --db sorter_index.db --out /tmp/module-1 --dry-run
PYTHONPATH=. python3 -m sorter modules extract 1 --db sorter_index.db --out /tmp/module-1
```

- A candidate comes from one duplicate group (`GROUP`) or one chosen unit (`--unit UNIT`). Give exactly one.
- For a duplicate group, the first member in group order is the seed. The other members are listed as `duplicate_origins` in the plan and `module.json`.
- The planner follows import, call, and base refs as far as they resolve inside the index:
  - `self.name` and `cls.name` resolve inside the same class.
  - Same-file definitions resolve first.
  - Dotted targets resolve through indexed module paths such as `pkg/util.py` or `pkg/util/__init__.py`.
  - Unique global names resolve; ambiguous names are listed as external with reason `ambiguous`.
  - Module-level imports resolve to a unit or to an indexed file. Unitless files can resolve as file dependencies.
- Unresolved references are listed as external dependencies with a reason.
- A class seed also follows references inside its contained methods. Output slices skip any unit already contained in another selected slice, so a class is not written together with its own methods.
- `modules plan` writes nothing.

### Extraction Output

- `--dry-run` writes nothing.
- A non-empty `--out` directory is rejected. An existing empty directory is allowed.
- Files are written only under `--out`:
  - `OUT/files/<origin path>`: exact source slices for the selected units of that origin file, in source order. A trailing newline and a blank line between separate slices are added as needed. Module-level imports are not copied into these slices; they are recorded as dependencies in `module.json`.
  - `OUT/module.json`: `schema_version` (1), `name`, `enabled` (`false`), `seed`, `units`, `files` (origin path, output path, unit IDs, SHA-256, size), `dependencies` (`resolved` and `external`), and `duplicate_origins`.
- Origin files are never edited, moved, or deleted. Activation and the enable/disable registry are not part of this pass.

## Gates, Ledger, Ingestor, and Route

- `sorter.gates.route_file(sha256, source_path, text, ledger, manifests)` runs Gates 1-3. Gate functions do not write to the ledger; callers call `ledger.record(...)` with the returned `GateResult`.
- `sorter.ledger.Ledger(root)` uses SQLite WAL at `sorter_ledger.db` and appends fsynced events to `sorter_events.jsonl`. Entries are keyed by SHA-256.
- `sorter.ingestor` wraps `rclone lsjson` and `rclone copyto`, applies exclusion patterns, plans batches of 25 new files, and defaults to dry-run execution. The CLI adds strict manifest checks, path checks, size checks, no-overwrite behavior, and SHA-256 records. See the next section.
- `manifests/molt-engines.json` is a starter manifest. Its symbol and import lists are illustrative seeds and should be tuned before live routing.
- `route` loads every `*.json` manifest in `--manifests` (default `manifests`), expands files/folders (skipping excluded dirs and symlinks), runs `route_file()`, and records each result in the ledger at `--root` (default `.`). `--dry-run` reads an existing ledger if present but writes nothing and creates no files. The command never moves or deletes files.

## Preflight, Verified Ingest, and Source Catalog

```bash
PYTHONPATH=. python3 -m sorter doctor --root . --json
PYTHONPATH=. python3 -m sorter ingest plan --remote "gdrive:path/to/folder" --hopper data/hopper --json
PYTHONPATH=. python3 -m sorter ingest pull --remote "gdrive:path/to/folder" --hopper data/hopper --batch-size 5
PYTHONPATH=. python3 -m sorter ingest pull --remote "gdrive:path/to/folder" --hopper data/hopper --batch-size 5 --batches 1 --execute
PYTHONPATH=. python3 -m sorter catalog build --root data/hopper --out data/catalog-001 --dry-run
PYTHONPATH=. python3 -m sorter catalog build --root data/hopper --out data/catalog-001
```

- `doctor` checks Python, SQLite FTS5, filesystem text handling, a writable work directory, free disk space, rclone availability, and Windows long-path status. Missing rclone is a warning unless `--require-rclone` is given.
- The hopper manifest is `data/hopper.hopper.jsonl` by default, beside the hopper. Every completed download gets one JSONL record with remote name, relative path, size, and SHA-256.
- `ingest plan` is read-only. It reports `new`, `skip_excluded`, `skip_existing`, `needs_verify`, `reject_unsafe_path`, `reject_path_conflict`, `reject_write_area`, and `deferred_batch_full` items.
- `ingest pull` is a dry-run unless `--execute` is given. `--batch-size` sets files per batch. `--batches` defaults to 1; 0 means repeat until no new files remain.
- An existing local file is trusted only when its manifest record matches the current size and SHA-256. Otherwise it is marked `needs_verify` and is not overwritten.
- Each download goes to a temporary file in the destination folder. The size must match the planned size. The file is renamed into place only after the check, and an existing destination is never overwritten.
- `reject_unsafe_path` covers Windows-invalid names, reserved names, traversal, long paths, and other portable-path failures. `reject_path_conflict` covers case-only, Unicode-normalization, and file-vs-folder collisions.
- Exclusion patterns match at any depth. For example, `repo/.git/config` and `repo/packages/app/node_modules/pkg/index.js` are skipped, not only top-level folders.
- Loop guard: `_code-sorter/**` is in the default exclusion patterns and matches at any depth. `reject_write_area` refuses source paths inside the `_code-sorter/` write area. `list_remote` and `execute_batch` also refuse a source root or item inside that area.
- `catalog build` detects repositories by `.git`, common project manifests, or README clone URLs. It records origins, detected license files or manifest license fields, file counts, and unassigned files. It rejects a non-empty `--out` directory and never changes the hopper.
- Remote writes exist only in `sorter.pipeline` against a supplied backend and require an approved immutable plan. The `job` CLI commands can run the full flow against the local-folder backend; the Drive backend is TBD and no live Drive write has run. Read `docs/PIPELINE.md` for the contract and implementation map, and `docs/WINDOWS_HANDOFF.md` for the Windows 10 test steps.

## Sorting Jobs (Offline Flow)

The `job` commands run the pipeline core. The only wired backend is `local`, which maps the job remote root to a local folder for offline runs and tests. The Drive backend is still TBD.

```bash
PYTHONPATH=. python3 -m sorter job plan --remote test:src --hopper data/hopper --job-id job-001
PYTHONPATH=. python3 -m sorter job approve --job-dir data/jobs/job-001 --plan-id <exact plan id>
PYTHONPATH=. python3 -m sorter job apply --job-dir data/jobs/job-001 --backend local --root /path/to/local/root
PYTHONPATH=. python3 -m sorter job apply --job-dir data/jobs/job-001 --backend local --root /path/to/local/root --execute
PYTHONPATH=. python3 -m sorter job verify --job-dir data/jobs/job-001 --backend local --root /path/to/local/root
PYTHONPATH=. python3 -m sorter job rollback --job-dir data/jobs/job-001 --backend local --root /path/to/local/root --execute
```

- `job plan` writes `plan.json` in `data/jobs/<job-id>` beside the hopper by default and prints the exact plan ID and the next command.
- `job approve` accepts only the exact plan ID and records the free-space check.
- `job apply` and `job rollback` are dry-runs unless `--execute` is given. `job apply` copies only into `_code-sorter/<job-id>/`, never overwrites, and stops on the first failure. `job rollback` removes only outputs named by started, finished, or failed journal events for that plan; refused events and originals are never touched.
- `job verify` writes `verify.json` and exits 1 when any check fails.

## Python API

```python
from sorter.catalog import build_catalog, write_catalog
from sorter.doctor import run_doctor
from sorter.hopper import read_hopper_manifest, verify_local_record
from sorter.ingestor import execute_batch, list_remote, plan_batch
from sorter.local_backend import LocalFolderBackend
from sorter.pipeline import (
    apply_plan,
    approve_plan,
    build_plan,
    rollback_plan,
    verify_plan,
    write_plan,
)
from sorter.index import (
    build_index,
    update_index,
    read_index_status,
    search_units,
    outline_file,
)
from sorter.modules import extract_module, format_plan, plan_module
from sorter.similar import find_duplicate_groups, find_duplicates, load_indexed_units
from sorter.units import extract_refs, extract_units

units = extract_units("class Engine:\n    def run(self):\n        pass\n")
refs = extract_refs("from .util import helper\ndef f():\n    return helper()\n", "pkg/mod.py")
stats = build_index("/path/to/tree", "sorter_index.db")
update = update_index("/path/to/tree", "sorter_index.db")
status = read_index_status("sorter_index.db")
matches = search_units("sorter_index.db", "run_ring", kind="method")
outline = outline_file("sorter_index.db", "pkg/engine.py")
report = find_duplicates("sorter_index.db", min_score=0.70)
plan = plan_module("sorter_index.db", group_id=1)
written = extract_module(plan, "/tmp/module-1")
```

- `extract_units(source, filename="<string>")` returns `Unit` objects in source order and raises `SyntaxError` (or `ValueError` for null bytes) when parsing fails.
- `extract_refs(source, filename="<string>")` returns sorted `UnitRef` objects: `owner_qualname` (`None` for module scope), `kind` (`import`, `call`, or `base`), `target_name`, and `line`.
- `build_index(root, db_path, extra_excluded_dirs=())` returns `IndexStats(root, db_path, files, units, parse_errors, refs)` and raises `NotADirectoryError` if `root` is not a directory.
- `update_index(root, db_path, extra_excluded_dirs=())` returns `UpdateStats` with `added`, `modified`, `removed`, `changed`, and `rebuilt`.
- `read_index_status(db_path)` returns `IndexStatus` or raises `FileNotFoundError` / `ValueError`.
- `search_units(db_path, query, kind=None, lang="python", limit=20)` returns `IndexedUnit` objects from FTS5 search.
- `outline_file(db_path, file_path)` returns `Outline` with imports and units.
- `find_duplicates(db_path, min_score=0.70)` loads the index and returns a `DuplicateReport`. `find_duplicate_groups(units, min_score=0.70)` runs the same search on in-memory `IndexedUnit` objects. `load_indexed_units(db_path)` reads units from the index in read-only mode.
- `find_duplicate_groups(units, min_score)` needs unique `unit_id` values; group IDs start at 1 in report order.
- `plan_module(db_path, group_id=..., unit_id=..., min_score=0.70)` returns a `ModulePlan`. `extract_module(plan, out_dir, dry_run=False)` returns the written paths and refuses a non-empty output directory. `format_plan(plan)` returns compact text.
- `min_score` must be between `0.0` and `1.0` (not NaN), and `search` limits must be at least 1.
- `module.json` is deterministic for the same index and seed. `enabled` is always `false`; originals are never touched.
- `run_doctor(root, require_rclone=False, min_free_mb=50)` returns `DoctorCheck` results. `doctor_failed(checks)` is true when a required check fails.
- `validate_remote_path(path)` returns a list of portable-path problems. `safe_hopper_path(hopper_dir, remote_path)` returns a contained destination path or raises `UnsafePathError`.
- `list_remote(remote)` returns `RemoteEntry` objects. `plan_batch(entries, hopper_dir, batch_size=25, verified=...)` returns plan items. `execute_batch(remote, plan, hopper_dir, dry_run=True, runner=..., manifest_path=...)` returns `(path, downloaded)` pairs.
- `read_hopper_manifest(path)` returns records keyed by remote path. `verify_local_record(hopper_dir, record)` checks size and SHA-256.
- `build_catalog(root)` returns a `SourceCatalog`. `write_catalog(catalog, out_dir, dry_run=False)` returns the written paths.
- `build_plan(remote, hopper_dir, manifest_path, job_id)` returns a plan with an immutable `plan_id` and additive operations under `_code-sorter/<job_id>/`. `write_plan(job_dir, plan)` writes `plan.json` once. `approve_plan(job_dir, entered_plan_id, free_bytes=...)` requires the exact plan ID and disk space, then writes `approval.json`. `apply_plan(plan_path, approval_path, journal_path, backend)` runs approved additive copies. `verify_plan(plan_path, journal_path, verify_path, backend)` writes `verify.json`. `rollback_plan(plan_path, journal_path, rollback_path, backend)` removes only outputs named by started, finished, or failed journal events for that plan. `LocalFolderBackend(root)` serves the pipeline against one local folder for offline runs.

## Tests

Run the full suite from the repository root:

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

The suite has 157 tests covering gates, ledger, ingestor origins, AST unit extraction, normalization, reference extraction, alias/relative import expansion, index schema v2, refs, FTS5 queries, rebuilds, incremental update, status, search, outline, coding cookies, atomic failure behavior, the index CLI, 5-token shingles, SequenceMatcher scoring, normalized and near-duplicate grouping, read-only search, module planning/extraction, the unified CLI including dry-run route behavior, preflight checks, portable path and collision rules, symlink escapes, hopper manifest verification, download size checks, no-overwrite behavior, batch ingest, case-insensitive secret exclusions, write-area refusal, immutable plan hashing, exact-ID approval with disk-space checks, additive copy refusal rules, partial copy failure, failed-copy leftovers, independent verification, journal-limited rollback, the job CLI flow with the local backend, source catalog and attribution, and license text detection.

## Privacy and Public Repo Safety

- Agents and models must follow `AGENTS.md` (mirrored in `CLAUDE.md` and `GEMINI.md`).
- Tracked files must not contain secrets, tokens, emails, or real device paths. Use placeholders such as `/path/to/sample` in tests and examples.
- Do not commit `.env` files, keys, `sorter_staging_*.zip`, `staging/FULL_BLEAKDEV_HARVEST.py`, harvest dumps, `sorter_index.db`, `sorter_ledger.db`, `sorter_events.jsonl`, hopper data, hopper manifests, or catalog output. `.gitignore` covers the common names, but check `git status` before every push.
- Legacy scripts in `staging/` use placeholder paths. They are reference files only. They are not imported by the package and are not covered by the package safety guarantees. `staging/loosie_sorter_FIXED.py` deletes files; read it before running it.
- Device-specific paths and local project names from earlier commits were replaced with placeholders across the repository history on 2026-12-22. The clean history was then published as a new public repository on 2026-12-22. Old clones keep the old history; clone fresh from this repository for a clean copy.
- This repository is public and contains only the clean history. Never push old local history, secrets, tokens, emails, or real device paths. Secret scanning push protection is enabled; keep it enabled.
- The package never deletes or edits source files. `modules extract` writes only under `--out`, `catalog build` writes only under `--out`, and `route --dry-run` writes nothing. `ingest pull` copies only new files from remote into a local hopper and never overwrites. Additive remote copies exist only in `sorter.pipeline` against a supplied backend and require an approved immutable plan; no concrete Drive backend is wired.
- Downloaded files are untrusted. Never run scripts or programs from the hopper. Keep hopper data unencrypted only if the disk is trusted; `.gitignore` excludes hopper data and manifests from git.

## Repository Layout

- `sorter/`: maintained package code (`units.py`, `index.py`, `similar.py`, `modules.py`, `cli.py`, `gates.py`, `ledger.py`, `ingestor.py`, `hopper.py`, `safe_paths.py`, `doctor.py`, `catalog.py`, `pipeline.py`, `local_backend.py`).
- `docs/`: `WINDOWS_HANDOFF.md` (Windows 10 test steps and clean-copy rules), `PIPELINE.md` (safe apply/verify/rollback contract for the next phase), and `DRIVE_WRAPPER.md` (thin Drive wrapper design and Galli boundary).
- `manifests/`: starter slot manifests.
- `tests/`: `unittest` suite.
- `staging/`: legacy Android scripts kept for reference, with placeholder paths. They are not imported by the package and are not covered by the package safety guarantees. `staging/loosie_sorter_FIXED.py` deletes files; read it before running it.
