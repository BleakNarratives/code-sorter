"""sorter.similar -- normalized duplicate and near-duplicate search.

Reads units from a code-sorter SQLite index built by sorter.index. Units with
the same normalized SHA-256 are grouped as exact or normalized duplicates.
Other units that share at least one 5-token shingle are scored with
difflib.SequenceMatcher over their normalized token lists; pairs at or above
the minimum score are grouped as near-duplicates.

The index is opened read-only and no source files are changed. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Sequence

from sorter.units import code_tokens, hash_tokens

SHINGLE_SIZE = 5
DEFAULT_MIN_SCORE = 0.70
REASON_EXACT = "exact"
REASON_NORMALIZED = "normalized"
REASON_NEAR = "near"
_REASON_RANK = {REASON_EXACT: 0, REASON_NORMALIZED: 1, REASON_NEAR: 2}


@dataclass(frozen=True)
class IndexedUnit:
    """One unit row from the code-sorter index."""

    unit_id: int
    file_id: int
    path: str
    kind: str
    name: str
    qualname: str
    start_line: int
    end_line: int
    is_async: bool
    source: str
    source_sha256: str
    normalized_sha256: str
    token_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "unit_id": self.unit_id,
            "path": self.path,
            "kind": self.kind,
            "name": self.name,
            "qualname": self.qualname,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "is_async": self.is_async,
            "source_sha256": self.source_sha256,
            "normalized_sha256": self.normalized_sha256,
            "token_count": self.token_count,
        }


@dataclass(frozen=True)
class DuplicateGroup:
    """A connected group of duplicate or near-duplicate units."""

    group_id: int
    reason: str
    score: float
    members: tuple[IndexedUnit, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "group_id": self.group_id,
            "reason": self.reason,
            "score": round(self.score, 6),
            "members": [member.to_dict() for member in self.members],
        }


@dataclass(frozen=True)
class DuplicateReport:
    """Result of a duplicate search over one index."""

    min_score: float
    units_scanned: int
    groups: tuple[DuplicateGroup, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "min_score": self.min_score,
            "units_scanned": self.units_scanned,
            "groups": [group.to_dict() for group in self.groups],
        }


def shingle_hashes(tokens: Sequence[str], size: int = SHINGLE_SIZE) -> set[str]:
    """Return hashes of every token window of length ``size``."""
    if size < 1:
        raise ValueError("shingle size must be at least 1")
    if len(tokens) < size:
        return set()
    return {
        hash_tokens(list(tokens[start : start + size]))
        for start in range(len(tokens) - size + 1)
    }


def token_similarity(left_tokens: Sequence[str], right_tokens: Sequence[str]) -> float:
    """Score two normalized token lists with difflib.SequenceMatcher."""
    return SequenceMatcher(None, left_tokens, right_tokens, autojunk=False).ratio()


def load_indexed_units(db_path: str | os.PathLike[str]) -> list[IndexedUnit]:
    """Read indexed units from a code-sorter SQLite index, read-only."""
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"index database not found: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ValueError(f"cannot open code-sorter index {path}: {exc}") from exc
    try:
        rows = conn.execute(
            """
            SELECT u.id, u.file_id, f.path, u.kind, u.name, u.qualname,
                   u.start_line, u.end_line, u.is_async, u.source,
                   u.source_sha256, u.normalized_sha256, u.token_count
            FROM units AS u
            JOIN files AS f ON f.id = u.file_id
            ORDER BY u.id
            """
        ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read code-sorter index {path}: {exc}") from exc
    finally:
        conn.close()
    return [
        IndexedUnit(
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
        for row in rows
    ]


def _same_file_contained(left: IndexedUnit, right: IndexedUnit) -> bool:
    """Return True if one unit's line span contains the other in the same file."""
    if left.file_id != right.file_id:
        return False
    left_contains = (
        left.start_line <= right.start_line and right.end_line <= left.end_line
    )
    right_contains = (
        right.start_line <= left.start_line and left.end_line <= right.end_line
    )
    return left_contains or right_contains


def _validate_min_score(min_score: float) -> float:
    value = float(min_score)
    if math.isnan(value) or not 0.0 <= value <= 1.0:
        raise ValueError("min_score must be between 0.0 and 1.0")
    return value


def find_duplicate_groups(
    units: Sequence[IndexedUnit],
    min_score: float = DEFAULT_MIN_SCORE,
) -> DuplicateReport:
    """Find normalized duplicate and near-duplicate groups in memory.

    Exact normalized duplicates share ``normalized_sha256``. Near-duplicates
    share at least one 5-token shingle, have different normalized hashes, and
    score at least ``min_score`` with difflib.SequenceMatcher on normalized
    tokens. A group is a connected component of matching units. The group
    score is the lowest accepted pair score in the group.
    """
    min_score = _validate_min_score(min_score)

    items = list(units)
    unit_ids = [unit.unit_id for unit in items]
    if len(set(unit_ids)) != len(unit_ids):
        raise ValueError("units must have unique unit_id values")
    if not items:
        return DuplicateReport(min_score=min_score, units_scanned=0, groups=())

    unit_by_id = {unit.unit_id: unit for unit in items}
    parent = {unit.unit_id: unit.unit_id for unit in items}

    def find(unit_id: int) -> int:
        while parent[unit_id] != unit_id:
            parent[unit_id] = parent[parent[unit_id]]
            unit_id = parent[unit_id]
        return unit_id

    def union(left_id: int, right_id: int) -> None:
        left_root = find(left_id)
        right_root = find(right_id)
        if left_root != right_root:
            parent[right_root] = left_root

    tokens_by_id: dict[int, tuple[str, ...]] = {}
    normalized_groups: dict[str, list[int]] = defaultdict(list)
    buckets: dict[str, set[int]] = defaultdict(set)

    for unit in items:
        tokens = tuple(code_tokens(unit.source))
        tokens_by_id[unit.unit_id] = tokens
        normalized_groups[unit.normalized_sha256].append(unit.unit_id)
        for shingle in shingle_hashes(tokens):
            buckets[shingle].add(unit.unit_id)

    for ids in normalized_groups.values():
        if len(ids) < 2:
            continue
        first = ids[0]
        for other in ids[1:]:
            union(first, other)

    candidate_pairs: set[tuple[int, int]] = set()
    for ids in buckets.values():
        if len(ids) < 2:
            continue
        ordered = sorted(ids)
        for index, left_id in enumerate(ordered):
            left = unit_by_id[left_id]
            for right_id in ordered[index + 1 :]:
                right = unit_by_id[right_id]
                if left.normalized_sha256 == right.normalized_sha256:
                    continue
                if _same_file_contained(left, right):
                    continue
                candidate_pairs.add((left_id, right_id))

    near_edges: dict[tuple[int, int], float] = {}
    for left_id, right_id in sorted(candidate_pairs):
        score = token_similarity(tokens_by_id[left_id], tokens_by_id[right_id])
        if score >= min_score:
            near_edges[(left_id, right_id)] = score
            union(left_id, right_id)

    components: dict[int, list[int]] = defaultdict(list)
    for unit in items:
        components[find(unit.unit_id)].append(unit.unit_id)

    near_scores_by_root: dict[int, list[float]] = defaultdict(list)
    for (left_id, _right_id), score in near_edges.items():
        near_scores_by_root[find(left_id)].append(score)

    raw_groups: list[tuple[str, float, tuple[IndexedUnit, ...]]] = []
    for ids in components.values():
        if len(ids) < 2:
            continue
        members = tuple(
            sorted(
                (unit_by_id[unit_id] for unit_id in ids),
                key=lambda unit: (
                    unit.path,
                    unit.start_line,
                    unit.end_line,
                    unit.qualname,
                    unit.unit_id,
                ),
            )
        )
        normalized_hashes = {unit.normalized_sha256 for unit in members}
        if len(normalized_hashes) == 1:
            source_hashes = {unit.source_sha256 for unit in members}
            reason = REASON_EXACT if len(source_hashes) == 1 else REASON_NORMALIZED
            score = 1.0
        else:
            reason = REASON_NEAR
            near_scores = near_scores_by_root.get(find(ids[0]), [])
            score = min(near_scores) if near_scores else 1.0
        raw_groups.append((reason, score, members))

    raw_groups.sort(
        key=lambda item: (
            -item[1],
            _REASON_RANK.get(item[0], len(_REASON_RANK)),
            item[2][0].path,
            item[2][0].start_line,
            item[2][0].qualname,
            item[2][0].unit_id,
        )
    )
    groups = tuple(
        DuplicateGroup(group_id=index, reason=reason, score=score, members=members)
        for index, (reason, score, members) in enumerate(raw_groups, start=1)
    )
    return DuplicateReport(
        min_score=min_score,
        units_scanned=len(items),
        groups=groups,
    )


def find_duplicates(
    db_path: str | os.PathLike[str],
    min_score: float = DEFAULT_MIN_SCORE,
) -> DuplicateReport:
    """Load an index and return its normalized and near-duplicate groups."""
    min_score = _validate_min_score(min_score)
    return find_duplicate_groups(load_indexed_units(db_path), min_score=min_score)


def format_report(report: DuplicateReport) -> str:
    """Format a duplicate report as compact text lines."""
    lines = [
        f"duplicate groups={len(report.groups)} "
        f"units_scanned={report.units_scanned} min_score={report.min_score:g}"
    ]
    if not report.groups:
        lines.append("no duplicate groups found")
        return "\n".join(lines)
    for group in report.groups:
        lines.append(
            f"group {group.group_id} reason={group.reason} score={group.score:.4f}"
        )
        for unit in group.members:
            lines.append(
                f"  {unit.path}:{unit.start_line}-{unit.end_line} "
                f"{unit.kind} {unit.qualname} (unit {unit.unit_id})"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sorter.similar",
        description="Find normalized and near-duplicate Python units in an index.",
    )
    parser.add_argument("db", nargs="?", help="SQLite index file (or use --db)")
    parser.add_argument("--db", dest="db_option", metavar="PATH", help="SQLite index file")
    parser.add_argument(
        "--min-score",
        type=float,
        default=DEFAULT_MIN_SCORE,
        help=f"Minimum near-duplicate score, 0..1 (default: {DEFAULT_MIN_SCORE:.2f})",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON")
    args = parser.parse_args(argv)

    db_path = args.db_option or args.db
    if not db_path:
        parser.error("missing index database path (use --db PATH)")

    try:
        report = find_duplicates(db_path, min_score=args.min_score)
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
