# code-sorter

Local Python code ingestion, gate routing, ledger tracking, and a phase-1 AST unit index for `BleakNarratives/code-sorter`.

Requires Python 3.10+ and uses the standard library only.

## Status

- **Phase 1 is implemented:** Python AST unit extraction (`sorter.units`) and SQLite index build (`sorter.index`).
- **Not implemented yet:** similarity/near-duplicate scoring, module extraction, and a unified CLI for the gates.
- Gate routing, ledger tracking, and the rclone ingestor are already in place.

## Current Capabilities

- **Gate 1 (Dedup & Lineage):** Checks SHA-256 hashes against the ledger before classification. A file with the same name and a different hash still passes to Gate 2.
- **Gate 2 (Classification):** Extracts Python AST symbols/imports for `.py` and scores text/keyword/filename rules across `TEXT_SUFFIXES` (`.ts`, `.tsx`, `.sh`, `.rs`, `.md`, `.json`). Broken Python syntax is quarantined as `syntax_broken`.
- **Gate 3 (Routing & Quarantine):** Routes matched files to target bins or quarantines duplicate, broken-syntax, third-party, or unslotted files.
- **Ingestor Origin Detection:** `extract_repo_origins` extracts `git clone` commands and repo URLs from READMEs, strips trailing markup/tags, and falls back to `dir:<name>` when no explicit origin is found.
- **AST Unit Extraction (`sorter.units`):** Extracts classes, module-level functions, and methods with source spans, exact SHA-256, a comment/formatting-insensitive normalized SHA-256, and token counts.
- **SQLite Index Build (`sorter.index`):** Scans a folder for `.py` files and writes an atomic single-file SQLite index with `meta`, `files`, `units`, and FTS5 `units_fts`.

## Build the Index

Run from the repository root:

```bash
PYTHONPATH=. python3 -m sorter.index /path/to/tree --db sorter_index.db
```

- `ROOT` is the folder to scan. Only `.py` files are indexed.
- `--db` sets the output file. The default is `<root>/sorter_index.db`.
- `--exclude-dir NAME` skips one extra directory name. You can repeat the flag.
- The command prints `indexed files=... units=... parse_errors=... db=...`.

The build is atomic: it writes a temporary file next to the target and replaces the target only after the whole build succeeds. An existing index stays in place if the build fails.

### What Gets Indexed

- **Unit kinds:** `class`, `function`, and `method`.
- Classes nested inside classes, and definitions inside module-level or class-level `if`, `try`, `with`, `for`, `while`, and `match` blocks, are included.
- Decorators are part of the unit source and line span.
- Functions and methods nested inside another function are not separate units.
- Source files are decoded with PEP 263 coding cookies.
- Files with decode or syntax errors are still recorded in `files`, with `parse_error` set and zero units. The build continues with the other files.
- Excluded directories: `.git`, `.hg`, `.svn`, `__pycache__`, `.venv`, `venv`, `node_modules`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `.tox`, `.eggs`, `build`, and `dist`.
- Symlinked directories and files are skipped.

### SQLite Schema (version 1, `SCHEMA_VERSION = 1`)

- `meta (key, value)`: stores `schema_version` and the resolved `root`.
- `files (id, path, sha256, size, mtime_ns, line_count, unit_count, parse_error)`: one row per scanned `.py` file. `path` is relative to the index root and uses `/` separators.
- `units (id, file_id, kind, name, qualname, start_line, end_line, is_async, source, source_sha256, normalized_sha256, token_count)`: one row per extracted unit. `is_async` is `0` or `1`.
- `units_fts`: FTS5 external-content table over `units.qualname`, `units.name`, and `units.source`. The index uses `unicode61` tokenization with diacritic removal. SQLite must be built with FTS5.

Example FTS query with the `sqlite3` CLI:

```sql
SELECT f.path, u.kind, u.qualname, u.start_line, u.end_line
FROM units_fts
JOIN units AS u ON u.id = units_fts.rowid
JOIN files AS f ON f.id = u.file_id
WHERE units_fts MATCH 'run_ring'
ORDER BY f.path, u.start_line;
```

Normalized hashes use the significant Python tokens: comments, blank lines, indentation, and line-break layout tokens are dropped. A change to names, literals, or operators changes the normalized hash.

## Python API

```python
from sorter.index import build_index
from sorter.units import extract_units

units = extract_units("class Engine:\n    def run(self):\n        pass\n")
stats = build_index("/path/to/tree", "sorter_index.db")
```

- `extract_units(source, filename="<string>")` returns `Unit` objects in source order and raises `SyntaxError` (or `ValueError` for null bytes) when parsing fails.
- `build_index(root, db_path, extra_excluded_dirs=())` returns `IndexStats(root, db_path, files, units, parse_errors)`. It raises `NotADirectoryError` if `root` is not a directory.
- `code_tokens(source)` and `hash_tokens(tokens)` are the helpers used for normalized hashes.

## Gates, Ledger, and Ingestor

- `sorter.gates.route_file(sha256, source_path, text, ledger, manifests)` runs Gates 1-3. Gate functions do not write to the ledger; call `ledger.record(...)` with the returned `GateResult`.
- `sorter.ledger.Ledger(root)` uses SQLite WAL at `sorter_ledger.db` and appends fsynced events to `sorter_events.jsonl`. Entries are keyed by SHA-256.
- `sorter.ingestor` wraps `rclone lsjson` and `rclone copyto`, applies exclusion patterns, plans batches of 25 new files, and defaults to dry-run execution.
- `manifests/molt-engines.json` is a starter manifest. Its symbol and import lists are illustrative seeds and should be tuned before live routing.

## Tests

Run the full suite from the repository root:

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

The suite covers gates, ledger, ingestor origins, AST unit extraction, normalization, index schema, FTS5 queries, rebuilds, coding cookies, atomic failure behavior, and the index CLI.

## Repository Layout

- `sorter/`: maintained package code.
- `manifests/`: starter slot manifests.
- `tests/`: `unittest` suite.
- `staging/`: legacy Android scripts kept for reference. They are not imported by the package and are not covered by the phase-1 safety guarantees. `staging/loosie_sorter_FIXED.py` deletes files; read it before running it.
