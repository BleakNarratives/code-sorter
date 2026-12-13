"""sorter.ledger -- SHA-256 ledger for the code-sorter pipeline.

Tracks every file the sorter has seen: its hash, source path, size,
gate result, assigned bin, reason, and timestamp. Backed by SQLite
(sorter_ledger.db) for lookups and an append-only JSONL mirror
(sorter_events.jsonl) for a human-readable, replayable event log.

Stdlib only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class LedgerEntry:
    sha256: str
    source_path: str
    size: int
    gate_result: str
    assigned_bin: str
    reason: str
    timestamp: float


class Ledger:
    """SQLite + JSONL ledger. One instance per sorter root directory."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "sorter_ledger.db"
        self.jsonl_path = self.root / "sorter_events.jsonl"
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger (
                    sha256 TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    gate_result TEXT NOT NULL,
                    assigned_bin TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    timestamp REAL NOT NULL
                )
                """
            )

    def record(
        self,
        sha256: str,
        source_path: str,
        size: int,
        gate_result: str,
        assigned_bin: str,
        reason: str,
    ) -> LedgerEntry:
        """Insert or replace a ledger row, then append the event to the JSONL log.

        The SQLite write is one transaction (commits or rolls back as a unit,
        per the contract's "SQLite transactions" atomicity requirement). The
        JSONL append is flushed and fsynced before this call returns, so a
        crash mid-write can only ever lose the single in-flight line, never
        corrupt a prior one.
        """
        ts = time.time()
        entry = LedgerEntry(sha256, source_path, size, gate_result, assigned_bin, reason, ts)

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO ledger (sha256, source_path, size, gate_result, assigned_bin, reason, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    source_path=excluded.source_path,
                    size=excluded.size,
                    gate_result=excluded.gate_result,
                    assigned_bin=excluded.assigned_bin,
                    reason=excluded.reason,
                    timestamp=excluded.timestamp
                """,
                (sha256, source_path, size, gate_result, assigned_bin, reason, ts),
            )

        self._append_jsonl(entry)
        return entry

    def _append_jsonl(self, entry: LedgerEntry) -> None:
        line = json.dumps(asdict(entry), sort_keys=True)
        with open(self.jsonl_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())

    def get_by_sha256(self, sha256: str) -> Optional[LedgerEntry]:
        cur = self._conn.execute(
            "SELECT sha256, source_path, size, gate_result, assigned_bin, reason, timestamp "
            "FROM ledger WHERE sha256 = ?",
            (sha256,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return LedgerEntry(*row)

    def all_entries(self) -> list[LedgerEntry]:
        cur = self._conn.execute(
            "SELECT sha256, source_path, size, gate_result, assigned_bin, reason, timestamp "
            "FROM ledger ORDER BY timestamp"
        )
        return [LedgerEntry(*row) for row in cur.fetchall()]

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
