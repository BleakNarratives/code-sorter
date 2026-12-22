"""sorter.index -- build a SQLite index of Python code units.

Scans a local folder for .py files, extracts AST units with sorter.units,
and writes a fresh single-file SQLite database with files, units, refs, and
an FTS5 table (units_fts). The build is atomic: it writes to a temporary file
and replaces the target only after success.

Also provides incremental update (atomic rebuild when files changed), index
status, FTS5 search, and file outlines. Stdlib only.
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

from sorter.similar import IndexedUnit
from sorter.units import Unit, UnitRef, extract_refs, extract_units

SCHEMA_VERSION = 2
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

CREATE TABLE refs (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    src_unit INTEGER REFERENCES units(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    target_name TEXT NOT NULL,
    line INTEGER NOT NULL
);

CREATE INDEX refs_file_id_idx ON refs(file_id);
CREATE INDEX refs_src_unit_idx ON refs(src_unit);
CREATE INDEX refs_target_name_idx ON refs(target_name);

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
    refs: int = 0


@dataclass(frozen=True)
class UpdateStats:
    root: str
    db_path: str
    files: int
    units: int
    parse_errors: int
    refs: int
    added: int
    modified: int
    removed: int
    rebuilt: bool

    @property
    def changed(self) -> int:
        return self.added + self.modified + self.removed

    def to_dict(self) -> dict[str, object]:
        return {
            "root": self.root,
            "db_path": self.db_path,
            "files": self.files,
            "units": self.units,
            "refs": self.refs,
            "parse_errors": self.parse_errors,
            "added": self.added,
            "modified": self.modified,
            "removed": self.removed,
            "changed": self.changed,
            "rebuilt": self.rebuilt,
        }


@dataclass(frozen=True)
class IndexStatus:
    db_path: str
    schema_version: int
    root: str
    files: int
    units: int
    refs: int
    parse_errors: int
    size_bytes: int

    def to_dict(self) -> dict[str, object]:
        return {
            "db_path": self.db_path,
            "schema_version": self.schema_version,
            "root": self.root,
            "files": self.files,
            "units": self.units,
            "refs": self.refs,
            "parse_errors": self.parse_errors,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class Outline:
    path: str
    sha256: str
    size: int
    line_count: int
    parse_error: str | None
    imports: tuple[dict[str, object], ...]
    units: tuple[IndexedUnit, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "line_count": self.line_count,
            "parse_error": self.parse_error,
            "imports": list(self.imports),
            "units": [unit.to_dict() for unit in self.units],
        }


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


def _insert_unit(cur: sqlite3.Connection | sqlite3.Cursor, file_id: int, unit: Unit) -> int:
    result = cur.execute(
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
    return int(result.lastrowid)


def _ref_owner_unit_id(
    ref: UnitRef, units_with_ids: list[tuple[int, Unit]]
) -> int | None:
    if ref.owner_qualname is None:
        return None
    candidates = [
        (unit_id, unit)
        for unit_id, unit in units_with_ids
        if unit.qualname == ref.owner_qualname
        and unit.start_line <= ref.line <= unit.end_line
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[1].end_line - item[1].start_line, item[0]))
    return candidates[0][0]


def _ro_connect(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FileNotFoundError(f"index database not found: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ValueError(f"cannot open code-sorter index {db_path}: {exc}") from exc


def _read_meta(conn: sqlite3.Connection, db_path: Path) -> dict[str, str]:
    try:
        return dict(conn.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.Error as exc:
        raise ValueError(f"not a code-sorter index: {db_path}") from exc


def _require_current_schema(meta: dict[str, str], db_path: Path) -> None:
    version = meta.get("schema_version")
    if version != str(SCHEMA_VERSION):
        raise ValueError(
            f"index schema version {version!r} is not supported "
            f"(expected {SCHEMA_VERSION}); rebuild the index"
        )


def _row_to_indexed_unit(row: tuple) -> IndexedUnit:
    return IndexedUnit(
        unit_id=row[0],
        file_id=row[1],
        path=row[2],
        kind=row[3],
        name=row[4],
        qualname=row[5],
        start_line=row[6],
        end_line=row[7],
        is_async=bool(row[8]),
        source=row[9],
        source_sha256=row[10],
        normalized_sha256=row[11],
        token_count=row[12],
    )


_UNIT_COLUMNS = (
    "u.id, u.file_id, f.path, u.kind, u.name, u.qualname, "
    "u.start_line, u.end_line, u.is_async, u.source, "
    "u.source_sha256, u.normalized_sha256, u.token_count"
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
    refs_count = 0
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
                units_with_ids = [
                    (_insert_unit(conn, file_id, unit), unit) for unit in units
                ]
                if parse_error is None:
                    for ref in extract_refs(text, filename=rel):
                        owner_id = _ref_owner_unit_id(ref, units_with_ids)
                        conn.execute(
                            """
                            INSERT INTO refs (
                                file_id, src_unit, kind, target_name, line
                            )
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                file_id,
                                owner_id,
                                ref.kind,
                                ref.target_name,
                                ref.line,
                            ),
                        )
                        refs_count += 1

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
        refs=refs_count,
    )


def update_index(
    root: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    extra_excluded_dirs: Iterable[str] = (),
) -> UpdateStats:
    """Update an index if files were added, removed, or changed.

    Unchanged indexes are left untouched. Any change triggers an atomic full
    rebuild so the schema, FTS5 table, and refs stay consistent.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"index root is not a directory: {root}")
    db_file = Path(db_path)
    excluded = DEFAULT_EXCLUDED_DIRS | frozenset(extra_excluded_dirs)

    current: dict[str, tuple[str, int, int]] = {}
    for path in _iter_python_files(root_path, excluded):
        rel = path.relative_to(root_path).as_posix()
        raw = path.read_bytes()
        current[rel] = (
            hashlib.sha256(raw).hexdigest(),
            len(raw),
            path.stat().st_mtime_ns,
        )

    existing: dict[str, tuple[str, int, int]] | None = None
    if db_file.is_file():
        conn: sqlite3.Connection | None = None
        try:
            conn = _ro_connect(db_file)
            meta = _read_meta(conn, db_file)
            if meta.get("schema_version") == str(SCHEMA_VERSION) and meta.get(
                "root"
            ) == str(root_path):
                existing = {
                    row[0]: (row[1], row[2], row[3])
                    for row in conn.execute(
                        "SELECT path, sha256, size, mtime_ns FROM files"
                    )
                }
        except (sqlite3.Error, ValueError, FileNotFoundError):
            existing = None
        finally:
            if conn is not None:
                conn.close()

    if existing is None:
        stats = build_index(root_path, db_file, extra_excluded_dirs=extra_excluded_dirs)
        return UpdateStats(
            root=stats.root,
            db_path=stats.db_path,
            files=stats.files,
            units=stats.units,
            parse_errors=stats.parse_errors,
            refs=stats.refs,
            added=len(current),
            modified=0,
            removed=0,
            rebuilt=True,
        )

    added = sum(1 for rel in current if rel not in existing)
    modified = sum(
        1 for rel, info in current.items() if rel in existing and existing[rel] != info
    )
    removed = sum(1 for rel in existing if rel not in current)

    if added == 0 and modified == 0 and removed == 0:
        status = read_index_status(db_file)
        return UpdateStats(
            root=str(root_path),
            db_path=str(db_file),
            files=status.files,
            units=status.units,
            parse_errors=status.parse_errors,
            refs=status.refs,
            added=0,
            modified=0,
            removed=0,
            rebuilt=False,
        )

    stats = build_index(root_path, db_file, extra_excluded_dirs=extra_excluded_dirs)
    return UpdateStats(
        root=stats.root,
        db_path=stats.db_path,
        files=stats.files,
        units=stats.units,
        parse_errors=stats.parse_errors,
        refs=stats.refs,
        added=added,
        modified=modified,
        removed=removed,
        rebuilt=True,
    )


def read_index_status(db_path: str | os.PathLike[str]) -> IndexStatus:
    """Read index metadata and counts. Opens the database read-only."""
    path = Path(db_path)
    conn = _ro_connect(path)
    try:
        meta = _read_meta(conn, path)
        _require_current_schema(meta, path)
        files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        units = conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
        refs = conn.execute("SELECT COUNT(*) FROM refs").fetchone()[0]
        parse_errors = conn.execute(
            "SELECT COUNT(*) FROM files WHERE parse_error IS NOT NULL"
        ).fetchone()[0]
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read code-sorter index {path}: {exc}") from exc
    finally:
        conn.close()
    return IndexStatus(
        db_path=str(path),
        schema_version=int(meta["schema_version"]),
        root=meta.get("root", ""),
        files=files,
        units=units,
        refs=refs,
        parse_errors=parse_errors,
        size_bytes=path.stat().st_size,
    )


def _fts_query(query: str) -> str:
    tokens = [token for token in query.split() if token]
    if not tokens:
        raise ValueError("search query is empty")
    return " AND ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def search_units(
    db_path: str | os.PathLike[str],
    query: str,
    *,
    kind: str | None = None,
    lang: str = "python",
    limit: int = 20,
) -> list[IndexedUnit]:
    """Full-text search units. Opens the index read-only."""
    if lang.lower() != "python":
        raise ValueError(f"unsupported language {lang!r}; only python is indexed")
    if kind is not None and kind not in {"class", "function", "method"}:
        raise ValueError(f"unsupported kind {kind!r}; use class, function, or method")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    match = _fts_query(query)
    path = Path(db_path)
    conn = _ro_connect(path)
    try:
        meta = _read_meta(conn, path)
        _require_current_schema(meta, path)
        sql = (
            f"SELECT {_UNIT_COLUMNS} "
            "FROM units_fts "
            "JOIN units AS u ON u.id = units_fts.rowid "
            "JOIN files AS f ON f.id = u.file_id "
            "WHERE units_fts MATCH ? "
        )
        params: list[object] = [match]
        if kind is not None:
            sql += "AND u.kind = ? "
            params.append(kind)
        sql += "ORDER BY bm25(units_fts), f.path, u.start_line, u.id LIMIT ?"
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f"search failed on index {path}: {exc}") from exc
    finally:
        conn.close()
    return [_row_to_indexed_unit(row) for row in rows]


def _normalize_index_path(file_path: str | os.PathLike[str], root: str) -> str:
    raw = str(file_path).replace("\\", "/")
    candidate = Path(raw)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            return raw
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def outline_file(
    db_path: str | os.PathLike[str], file_path: str | os.PathLike[str]
) -> Outline:
    """Return file metadata, module-level imports, and units for one file."""
    path = Path(db_path)
    conn = _ro_connect(path)
    try:
        meta = _read_meta(conn, path)
        _require_current_schema(meta, path)
        rel = _normalize_index_path(file_path, meta.get("root", ""))
        file_row = conn.execute(
            """
            SELECT id, path, sha256, size, line_count, parse_error
            FROM files WHERE path = ?
            """,
            (rel,),
        ).fetchone()
        if file_row is None:
            raise FileNotFoundError(f"file not found in index: {rel}")
        file_id = file_row[0]
        import_rows = conn.execute(
            """
            SELECT kind, target_name, line FROM refs
            WHERE file_id = ? AND src_unit IS NULL AND kind = 'import'
            ORDER BY line, id
            """,
            (file_id,),
        ).fetchall()
        rows = conn.execute(
            f"SELECT {_UNIT_COLUMNS} "
            "FROM units AS u JOIN files AS f ON f.id = u.file_id "
            "WHERE u.file_id = ? ORDER BY u.start_line, u.id",
            (file_id,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read code-sorter index {path}: {exc}") from exc
    finally:
        conn.close()
    return Outline(
        path=file_row[1],
        sha256=file_row[2],
        size=file_row[3],
        line_count=file_row[4],
        parse_error=file_row[5],
        imports=tuple(
            {"kind": row[0], "target": row[1], "line": row[2]}
            for row in import_rows
        ),
        units=tuple(_row_to_indexed_unit(row) for row in rows),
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
