"""sorter.index -- build a SQLite index of Python code units.

Scans a local folder for .py files, extracts AST units with sorter.units,
and writes a fresh single-file SQLite database with files, units, and an
FTS5 table (units_fts). The build is atomic: it writes to a temporary file
and replaces the target only after success.

Stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import sqlite3
import tempfile
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from sorter.units import Unit, extract_units

SCHEMA_VERSION = 1
DEFAULT_DB_NAME = "sorter_index.db"
DEFAULT_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".eggs",
        "build",
        "dist",
    }
)

_SCHEMA = """
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE files (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    line_count INTEGER NOT NULL,
    unit_count INTEGER NOT NULL,
    parse_error TEXT
);

CREATE TABLE units (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    qualname TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    is_async INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    normalized_sha256 TEXT NOT NULL,
    token_count INTEGER NOT NULL
);

CREATE INDEX units_file_id_idx ON units(file_id);
CREATE INDEX units_qualname_idx ON units(qualname);
CREATE INDEX units_source_sha256_idx ON units(source_sha256);
CREATE INDEX units_normalized_sha256_idx ON units(normalized_sha256);

CREATE VIRTUAL TABLE units_fts USING fts5(
    qualname,
    name,
    source,
    content='units',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
"""


@dataclass(frozen=True)
class IndexStats:
    root: str
    db_path: str
    files: int
    units: int
    parse_errors: int


def decode_python_bytes(raw: bytes) -> str:
    """Decode Python source bytes using a PEP 263 coding cookie if present."""
    encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    return raw.decode(encoding)


def _iter_python_files(root: Path, excluded_dirs: frozenset[str]) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in excluded_dirs and not (base / name).is_symlink()
        )
        for name in sorted(filenames):
            if not name.lower().endswith(".py"):
                continue
            path = base / name
            if path.is_symlink():
                continue
            files.append(path)
    return files


def _insert_unit(cur: sqlite3.Cursor, file_id: int, unit: Unit) -> None:
    cur.execute(
        """
        INSERT INTO units (
            file_id, kind, name, qualname, start_line, end_line, is_async,
            source, source_sha256, normalized_sha256, token_count
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_id,
            unit.kind,
            unit.name,
            unit.qualname,
            unit.start_line,
            unit.end_line,
            int(unit.is_async),
            unit.source,
            unit.source_sha256,
            unit.normalized_sha256,
            unit.token_count,
        ),
    )


def build_index(
    root: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    extra_excluded_dirs: Iterable[str] = (),
) -> IndexStats:
    """Build a fresh SQLite index for all .py files under root.

    The database is written to a temporary file next to db_path and moved into
    place only after the whole build succeeds.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"index root is not a directory: {root}")

    db_file = Path(db_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    excluded = DEFAULT_EXCLUDED_DIRS | frozenset(extra_excluded_dirs)
    python_files = _iter_python_files(root_path, excluded)

    fd, tmp_name = tempfile.mkstemp(
        prefix=db_file.name + ".",
        suffix=".tmp",
        dir=str(db_file.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    files_count = 0
    units_count = 0
    parse_errors = 0
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(tmp_path))
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.executescript(_SCHEMA)

        with conn:
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [
                    ("schema_version", str(SCHEMA_VERSION)),
                    ("root", str(root_path)),
                ],
            )
            for path in python_files:
                rel = path.relative_to(root_path).as_posix()
                stat = path.stat()
                raw = path.read_bytes()
                line_count = 0
                units: list[Unit] = []
                parse_error: str | None = None
                try:
                    text = decode_python_bytes(raw)
                    line_count = len(text.splitlines())
                    units = extract_units(text, filename=rel)
                except (SyntaxError, UnicodeError, LookupError, ValueError) as exc:
                    parse_error = f"{type(exc).__name__}: {exc}"

                cur = conn.execute(
                    """
                    INSERT INTO files (
                        path, sha256, size, mtime_ns, line_count,
                        unit_count, parse_error
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rel,
                        hashlib.sha256(raw).hexdigest(),
                        len(raw),
                        stat.st_mtime_ns,
                        line_count,
                        len(units),
                        parse_error,
                    ),
                )
                file_id = cur.lastrowid
                for unit in units:
                    _insert_unit(conn, file_id, unit)

                files_count += 1
                units_count += len(units)
                if parse_error is not None:
                    parse_errors += 1

            conn.execute(
                """
                INSERT INTO units_fts (rowid, qualname, name, source)
                SELECT id, qualname, name, source FROM units
                """
            )

        conn.close()
        conn = None
        os.replace(tmp_path, db_file)
    except BaseException:
        if conn is not None:
            conn.close()
        tmp_path.unlink(missing_ok=True)
        raise

    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_file}{suffix}")
        if sidecar.exists():
            sidecar.unlink()

    return IndexStats(
        root=str(root_path),
        db_path=str(db_file),
        files=files_count,
        units=units_count,
        parse_errors=parse_errors,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sorter.index",
        description="Build a SQLite index of Python AST units.",
    )
    parser.add_argument("root", help="Folder to scan for .py files")
    parser.add_argument(
        "--db",
        default=None,
        help=f"Output SQLite file (default: <root>/{DEFAULT_DB_NAME})",
    )
    parser.add_argument(
        "--exclude-dir",
        action="append",
        default=[],
        metavar="NAME",
        help="Extra directory name to skip; repeatable",
    )
    args = parser.parse_args(argv)

    root = Path(args.root)
    db_path = Path(args.db) if args.db else root / DEFAULT_DB_NAME
    try:
        stats = build_index(root, db_path, extra_excluded_dirs=args.exclude_dir)
    except NotADirectoryError as exc:
        parser.error(str(exc))

    print(
        f"indexed files={stats.files} units={stats.units} "
        f"parse_errors={stats.parse_errors} db={stats.db_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
