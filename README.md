# code-sorter

Local Python code ingestion, gate routing, ledger tracking, an AST unit/ref index, duplicate search, dependency-closure module planning/extraction, and one command line for all of it.

Targets Python 3.14+ (standard library only for core indexing, gates, ledger, and extraction; `rclone` is only required for `sorter.ingestor`).

## Status

- **Phase 1 is implemented:** Python AST unit extraction (`sorter.units`) and SQLite index build/update/status/search/outline (`sorter.index`).
- **Phase 2 is implemented:** normalized duplicate and near-duplicate search over indexed units (`sorter.similar`).
- **Phase 3 is implemented:** dependency closure and dry-run module extraction (`sorter.modules`).
- **Unified CLI is implemented:** `python3 -m sorter` covers index, search, dupes, outline, modules, and gate routing (`sorter.cli`).
- Gate routing, ledger tracking, and the rclone ingestor are already in place.

## Quick Start

No install step is needed beyond Python 3.14+. Run these from the repository root:

```bash
PYTHONPATH=. python3 -m sorter --help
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

## Unified CLI

Run from the repository root:

```bash
PYTHONPATH=. python3 -m sorter --help
```

The default index path is `sorter_index.db` in the current directory. Every command accepts `--db PATH`.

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
- `sorter.ingestor` wraps `rclone lsjson` and `rclone copyto`, applies exclusion patterns, plans batches of 25 new files, and defaults to dry-run execution.
- `manifests/molt-engines.json` is a starter manifest. Its symbol and import lists are illustrative seeds and should be tuned before live routing.
- `route` loads every `*.json` manifest in `--manifests` (default `manifests`), expands files/folders (skipping excluded dirs and symlinks), runs `route_file()`, and records each result in the ledger at `--root` (default `.`). `--dry-run` reads an existing ledger if present but writes nothing and creates no files. The command never moves or deletes files.

## Python API

```python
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

## Tests

Run the full suite from the repository root:

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

The suite has 97 tests covering gates, ledger, ingestor origins, AST unit extraction, normalization, reference extraction, alias/relative import expansion, index schema v2, refs, FTS5 queries, rebuilds, incremental update, status, search, outline, coding cookies, atomic failure behavior, the index CLI, 5-token shingles, SequenceMatcher scoring, normalized and near-duplicate grouping, read-only search, module planning/extraction, and the unified CLI including dry-run route behavior.

## Privacy and Public Repo Safety

- Agents and models must follow `AGENTS.md` (mirrored in `CLAUDE.md` and `GEMINI.md`).
- Tracked files must not contain secrets, tokens, emails, or real device paths. Use placeholders such as `/path/to/sample` in tests and examples.
- Do not commit `.env` files, keys, `sorter_staging_*.zip`, `staging/FULL_BLEAKDEV_HARVEST.py`, harvest dumps, `sorter_index.db`, `sorter_ledger.db`, or `sorter_events.jsonl`. `.gitignore` covers the common names, but check `git status` before every push.
- Legacy scripts in `staging/` use placeholder paths. They are reference files only. They are not imported by the package and are not covered by the package safety guarantees. `staging/loosie_sorter_FIXED.py` deletes files; read it before running it.
- Device-specific paths and local project names from earlier commits were replaced with placeholders across the repository history on 2026-12-22. The clean history was then published as a new public repository on 2026-12-22. Old clones keep the old history; clone fresh from this repository for a clean copy.
- This repository is public and contains only the clean history. Never push old local history, secrets, tokens, emails, or real device paths. Secret scanning push protection is enabled; keep it enabled.
- The package never deletes or edits source files. `modules extract` writes only under `--out`, and `route --dry-run` writes nothing.

## Repository Layout

- `sorter/`: maintained package code (`units.py`, `index.py`, `similar.py`, `modules.py`, `cli.py`, `gates.py`, `ledger.py`, `ingestor.py`).
- `manifests/`: starter slot manifests.
- `tests/`: `unittest` suite.
- `staging/`: legacy Android scripts kept for reference, with placeholder paths. They are not imported by the package and are not covered by the package safety guarantees. `staging/loosie_sorter_FIXED.py` deletes files; read it before running it.
