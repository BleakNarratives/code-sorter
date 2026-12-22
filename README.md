# code-sorter

Local file ingestion, gate routing, and SQLite/JSONL ledger tracking for `BleakNarratives/code-sorter`.

## Current Capabilities
- **Gate 1 (Dedup & Lineage):** Checks SHA-256 hashes and version lineage against the ledger before classification.
- **Gate 2 (Classification):** Extracts Python AST symbols/imports for `.py` and scores text/keyword/filename rules across `TEXT_SUFFIXES` (`.ts`, `.tsx`, `.sh`, `.rs`, `.md`, `.json`).
- **Gate 3 (Routing & Quarantine):** Routes matched files to target bins or quarantines unslotted / broken-syntax files with suffix diagnostics.
- **Ingestor Origin Detection:** `extract_repo_origins` extracts `git clone` commands and repo URLs from READMEs, strips trailing markup/tags, and falls back to `dir:<name>` when no explicit origin is found.
- **AST Unit Index (Phase 1):** `sorter.units` extracts Python classes, functions, and methods with source spans, exact SHA-256, and a comment/formatting-insensitive normalized SHA-256. `sorter.index` builds an atomic single-file SQLite index (`files`, `units`, FTS5 `units_fts`, `meta`) for a local folder.

## Usage
- Build a SQLite unit index: `PYTHONPATH=. python3 -m sorter.index /path/to/tree --db sorter_index.db` (default DB: `<root>/sorter_index.db`).

## Workflow & Safety
- Run commands in single blocks, keep read-only checks separate from edits, and keep versioned backups (`*_v*.*`) before destructive changes.
- Run unit tests via `PYTHONPATH=. python3 -m unittest discover -s tests -v`.

## Bot / Multi-Agent README Notes
<!-- Reserved for sections/details generated at 1:00 to merge or reconcile with this README. -->
