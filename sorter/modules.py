"""sorter.modules -- dependency closure and dry-run module extraction.

A candidate comes from one duplicate group or one chosen unit. The planner
follows import, call, and base references as far as they resolve inside the
index. Unresolved references are listed as external dependencies.

Extraction writes only under the chosen output directory. It copies exact
source slices and writes module.json with origin paths, unit IDs, hashes,
dependencies, and "enabled": false. Original files are never changed.
Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Sequence

from sorter.index import SCHEMA_VERSION
from sorter.similar import (
    DEFAULT_MIN_SCORE,
    DuplicateGroup,
    IndexedUnit,
    find_duplicate_groups,
    load_indexed_units,
)

MODULE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class StoredRef:
    file_id: int
    src_unit: int | None
    kind: str
    target_name: str
    line: int


@dataclass(frozen=True)
class ResolvedDependency:
    from_unit_id: int | None
    from_path: str
    from_qualname: str | None
    kind: str
    target: str
    to_unit_id: int | None = None
    to_qualname: str | None = None
    to_path: str | None = None
    to_file: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "from_unit_id": self.from_unit_id,
            "from_path": self.from_path,
            "from_qualname": self.from_qualname,
            "kind": self.kind,
            "target": self.target,
            "to_unit_id": self.to_unit_id,
            "to_qualname": self.to_qualname,
            "to_path": self.to_path,
            "to_file": self.to_file,
        }


@dataclass(frozen=True)
class ExternalDependency:
    from_unit_id: int | None
    from_path: str
    from_qualname: str | None
    kind: str
    target: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "from_unit_id": self.from_unit_id,
            "from_path": self.from_path,
            "from_qualname": self.from_qualname,
            "kind": self.kind,
            "target": self.target,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ModuleFile:
    path: str
    output_path: str
    unit_ids: tuple[int, ...]
    sha256: str
    content: str

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "output_path": self.output_path,
            "unit_ids": list(self.unit_ids),
            "sha256": self.sha256,
            "size": len(self.content.encode("utf-8")),
        }


@dataclass(frozen=True)
class ModulePlan:
    name: str
    seed_type: str
    seed_group_id: int | None
    seed_unit_id: int
    min_score: float | None
    units: tuple[IndexedUnit, ...]
    files: tuple[ModuleFile, ...]
    resolved: tuple[ResolvedDependency, ...]
    external: tuple[ExternalDependency, ...]
    duplicate_origins: tuple[IndexedUnit, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": MODULE_SCHEMA_VERSION,
            "name": self.name,
            "enabled": False,
            "seed": {
                "type": self.seed_type,
                "group_id": self.seed_group_id,
                "unit_id": self.seed_unit_id,
                "min_score": self.min_score,
            },
            "units": [unit.to_dict() for unit in self.units],
            "files": [item.to_dict() for item in self.files],
            "dependencies": {
                "resolved": [item.to_dict() for item in self.resolved],
                "external": [item.to_dict() for item in self.external],
            },
            "duplicate_origins": [unit.to_dict() for unit in self.duplicate_origins],
        }


def _unit_sort_key(unit: IndexedUnit) -> tuple[object, ...]:
    return (
        unit.path,
        unit.start_line,
        unit.end_line,
        unit.qualname,
        unit.unit_id,
    )


def _load_reference_data(
    db_path: str | Path,
) -> tuple[dict[int, str], list[StoredRef]]:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"index database not found: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ValueError(f"cannot open code-sorter index {path}: {exc}") from exc
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.Error as exc:
        conn.close()
        raise ValueError(f"not a code-sorter index: {path}") from exc
    if meta.get("schema_version") != str(SCHEMA_VERSION):
        conn.close()
        raise ValueError(
            f"index schema version {meta.get('schema_version')!r} is not supported "
            f"(expected {SCHEMA_VERSION}); rebuild the index"
        )
    try:
        files = {
            row[0]: row[1]
            for row in conn.execute("SELECT id, path FROM files ORDER BY id")
        }
        refs = [
            StoredRef(row[0], row[1], row[2], row[3], row[4])
            for row in conn.execute(
                "SELECT file_id, src_unit, kind, target_name, line "
                "FROM refs ORDER BY id"
            )
        ]
    except sqlite3.Error as exc:
        conn.close()
        raise ValueError(f"cannot read code-sorter index {path}: {exc}") from exc
    conn.close()
    return files, refs


class _Resolver:
    """Resolve dotted reference targets against one index."""

    def __init__(
        self,
        units: Sequence[IndexedUnit],
        files_by_id: dict[int, str],
    ) -> None:
        self.files_by_id = dict(files_by_id)
        self.path_to_file_id = {path: file_id for file_id, path in files_by_id.items()}
        self.units_by_id = {unit.unit_id: unit for unit in units}
        self.units_by_file: dict[int, list[IndexedUnit]] = defaultdict(list)
        self.by_qualname: dict[str, list[IndexedUnit]] = defaultdict(list)
        self.by_name: dict[str, list[IndexedUnit]] = defaultdict(list)
        for unit in sorted(units, key=_unit_sort_key):
            self.units_by_file[unit.file_id].append(unit)
            self.by_qualname[unit.qualname].append(unit)
            self.by_name[unit.name].append(unit)

    def _find_qualname_in_file(
        self, file_id: int, qualname: str
    ) -> IndexedUnit | None:
        matches = [
            unit
            for unit in self.units_by_file.get(file_id, [])
            if unit.qualname == qualname
        ]
        return matches[0] if matches else None

    def _resolve_module_unit(self, target: str) -> IndexedUnit | None:
        if "." not in target:
            return None
        parts = target.split(".")
        for index in range(len(parts) - 1, 0, -1):
            module_parts = parts[:index]
            remainder = parts[index:]
            module_path = "/".join(module_parts)
            for candidate in (f"{module_path}.py", f"{module_path}/__init__.py"):
                file_id = self.path_to_file_id.get(candidate)
                if file_id is None:
                    continue
                qualname = ".".join(remainder)
                unit = self._find_qualname_in_file(file_id, qualname)
                if unit is not None:
                    return unit
                matches = [
                    item
                    for item in self.units_by_file.get(file_id, [])
                    if item.name == remainder[-1]
                ]
                if len(matches) == 1:
                    return matches[0]
        return None

    def resolve_unit(
        self, target: str, src_unit: IndexedUnit
    ) -> tuple[str, IndexedUnit | str]:
        target = target.strip()
        if not target:
            return ("unresolved", "empty target")
        if target.startswith("self.") or target.startswith("cls."):
            if src_unit.kind != "method":
                return ("unresolved", "self/cls outside method")
            prefix = src_unit.qualname.rsplit(".", 1)[0]
            rest = target.split(".", 1)[1]
            unit = self._find_qualname_in_file(src_unit.file_id, f"{prefix}.{rest}")
            if unit is not None:
                return ("unit", unit)
            return ("unresolved", "not found in same class")

        same_file_units = self.units_by_file.get(src_unit.file_id, [])
        if "." not in target:
            unit = self._find_qualname_in_file(src_unit.file_id, target)
            if unit is not None:
                return ("unit", unit)
            matches = [item for item in same_file_units if item.name == target]
            if len(matches) == 1:
                return ("unit", matches[0])
            if len(matches) > 1:
                return ("unresolved", "ambiguous in same file")
            matches = self.by_qualname.get(target, [])
            if len(matches) == 1:
                return ("unit", matches[0])
            if len(matches) > 1:
                return ("unresolved", "ambiguous")
            matches = self.by_name.get(target, [])
            if len(matches) == 1:
                return ("unit", matches[0])
            if len(matches) > 1:
                return ("unresolved", "ambiguous")
            return ("unresolved", "not found")

        unit = self._find_qualname_in_file(src_unit.file_id, target)
        if unit is not None:
            return ("unit", unit)
        unit = self._resolve_module_unit(target)
        if unit is not None:
            return ("unit", unit)
        matches = self.by_qualname.get(target, [])
        if len(matches) == 1:
            return ("unit", matches[0])
        if len(matches) > 1:
            return ("unresolved", "ambiguous")
        return ("unresolved", "not found")

    def resolve_import(
        self, target: str, src_unit: IndexedUnit
    ) -> tuple[str, IndexedUnit | str]:
        target = target.strip()
        if not target:
            return ("unresolved", "empty target")
        if target.startswith("."):
            return ("unresolved", "relative import outside index paths")
        unit = self._resolve_module_unit(target)
        if unit is not None:
            return ("unit", unit)
        parts = target.split(".")
        if any(not part for part in parts):
            return ("unresolved", "invalid target")
        for index in range(len(parts), 0, -1):
            module_path = "/".join(parts[:index])
            for candidate in (f"{module_path}.py", f"{module_path}/__init__.py"):
                if candidate in self.path_to_file_id:
                    return ("file", candidate)
        return ("unresolved", "not found")


def _contained_units(
    container: IndexedUnit, units_by_file: dict[int, list[IndexedUnit]]
) -> list[IndexedUnit]:
    return [
        unit
        for unit in units_by_file.get(container.file_id, [])
        if unit.unit_id != container.unit_id
        and container.start_line <= unit.start_line
        and unit.end_line <= container.end_line
    ]


def _assemble_sources(units: Sequence[IndexedUnit]) -> str:
    parts: list[str] = []
    for unit in units:
        source = unit.source
        if not source.endswith("\n"):
            source += "\n"
        parts.append(source)
    return "\n".join(parts)


def _root_units(units: Sequence[IndexedUnit]) -> list[IndexedUnit]:
    """Drop units whose source span is contained in another selected unit."""
    ordered = sorted(
        units,
        key=lambda unit: (
            unit.start_line,
            -(unit.end_line - unit.start_line),
            unit.unit_id,
        ),
    )
    roots: list[IndexedUnit] = []
    for unit in ordered:
        if any(
            root.start_line <= unit.start_line and unit.end_line <= root.end_line
            for root in roots
        ):
            continue
        roots.append(unit)
    return roots


def _plan_name(seed_type: str, group_id: int | None, unit: IndexedUnit) -> str:
    if seed_type == "group" and group_id is not None:
        return f"group-{group_id}"
    raw = f"unit-{unit.unit_id}-{unit.name}"
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)


def plan_module(
    db_path: str | Path,
    *,
    group_id: int | None = None,
    unit_id: int | None = None,
    min_score: float = DEFAULT_MIN_SCORE,
) -> ModulePlan:
    """Build a frozen module plan for one duplicate group or one unit."""
    if (group_id is None) == (unit_id is None):
        raise ValueError("give exactly one of group_id or unit_id")
    score_value = float(min_score)
    if math.isnan(score_value) or not 0.0 <= score_value <= 1.0:
        raise ValueError("min_score must be between 0.0 and 1.0")

    units = load_indexed_units(db_path)
    files_by_id, refs = _load_reference_data(db_path)
    resolver = _Resolver(units, files_by_id)

    duplicate_origins: tuple[IndexedUnit, ...] = ()
    score: float | None = None
    seed_type: str
    if group_id is not None:
        score = score_value
        report = find_duplicate_groups(units, min_score=score)
        group: DuplicateGroup | None = next(
            (item for item in report.groups if item.group_id == group_id), None
        )
        if group is None:
            raise ValueError(
                f"duplicate group {group_id} not found "
                f"(found {len(report.groups)} group(s))"
            )
        seed = group.members[0]
        duplicate_origins = tuple(group.members[1:])
        seed_type = "group"
    else:
        assert unit_id is not None
        score = None
        seed = resolver.units_by_id.get(unit_id)
        if seed is None:
            raise ValueError(f"unit {unit_id} not found")
        seed_type = "unit"

    refs_by_unit: dict[int, list[StoredRef]] = defaultdict(list)
    file_refs: dict[int, list[StoredRef]] = defaultdict(list)
    for ref in refs:
        if ref.src_unit is None:
            file_refs[ref.file_id].append(ref)
        else:
            refs_by_unit[ref.src_unit].append(ref)

    units_by_file: dict[int, list[IndexedUnit]] = defaultdict(list)
    for unit in sorted(units, key=_unit_sort_key):
        units_by_file[unit.file_id].append(unit)

    closure_ids: set[int] = set()
    processed_units: set[int] = set()
    processed_files: set[int] = set()
    resolved: set[ResolvedDependency] = set()
    external: set[ExternalDependency] = set()
    queue: deque[IndexedUnit] = deque()

    def add_unit(unit: IndexedUnit) -> None:
        if unit.unit_id not in closure_ids:
            closure_ids.add(unit.unit_id)
            queue.append(unit)

    def record_external(
        owner: IndexedUnit | None,
        ref: StoredRef,
        reason: str,
    ) -> None:
        external.add(
            ExternalDependency(
                from_unit_id=owner.unit_id if owner is not None else None,
                from_path=files_by_id.get(ref.file_id, ""),
                from_qualname=owner.qualname if owner is not None else None,
                kind=ref.kind,
                target=ref.target_name,
                reason=reason,
            )
        )

    def handle_ref(owner: IndexedUnit | None, ref: StoredRef) -> None:
        context = owner if owner is not None else seed
        if ref.kind == "import":
            status, value = resolver.resolve_import(ref.target_name, context)
            if status == "unit":
                target_unit = value
                assert isinstance(target_unit, IndexedUnit)
                add_unit(target_unit)
                resolved.add(
                    ResolvedDependency(
                        from_unit_id=owner.unit_id if owner is not None else None,
                        from_path=files_by_id.get(ref.file_id, ""),
                        from_qualname=owner.qualname if owner is not None else None,
                        kind=ref.kind,
                        target=ref.target_name,
                        to_unit_id=target_unit.unit_id,
                        to_qualname=target_unit.qualname,
                        to_path=target_unit.path,
                    )
                )
            elif status == "file":
                target_file = value
                assert isinstance(target_file, str)
                resolved.add(
                    ResolvedDependency(
                        from_unit_id=owner.unit_id if owner is not None else None,
                        from_path=files_by_id.get(ref.file_id, ""),
                        from_qualname=owner.qualname if owner is not None else None,
                        kind=ref.kind,
                        target=ref.target_name,
                        to_file=target_file,
                    )
                )
            else:
                record_external(owner, ref, str(value))
            return

        status, value = resolver.resolve_unit(ref.target_name, context)
        if status == "unit":
            target_unit = value
            assert isinstance(target_unit, IndexedUnit)
            add_unit(target_unit)
            resolved.add(
                ResolvedDependency(
                    from_unit_id=owner.unit_id if owner is not None else None,
                    from_path=files_by_id.get(ref.file_id, ""),
                    from_qualname=owner.qualname if owner is not None else None,
                    kind=ref.kind,
                    target=ref.target_name,
                    to_unit_id=target_unit.unit_id,
                    to_qualname=target_unit.qualname,
                    to_path=target_unit.path,
                )
            )
        else:
            record_external(owner, ref, str(value))

    def process_unit(unit: IndexedUnit) -> None:
        if unit.unit_id in processed_units:
            return
        processed_units.add(unit.unit_id)

        if unit.file_id not in processed_files:
            processed_files.add(unit.file_id)
            for ref in file_refs.get(unit.file_id, []):
                handle_ref(None, ref)

        for ref in refs_by_unit.get(unit.unit_id, []):
            handle_ref(unit, ref)

        if unit.kind == "class":
            for contained in _contained_units(unit, units_by_file):
                process_unit(contained)

    add_unit(seed)
    while queue:
        process_unit(queue.popleft())

    closure_units = tuple(sorted((resolver.units_by_id[i] for i in closure_ids), key=_unit_sort_key))

    grouped: dict[str, list[IndexedUnit]] = defaultdict(list)
    for unit in closure_units:
        grouped[unit.path].append(unit)

    module_files: list[ModuleFile] = []
    for path in sorted(grouped):
        roots = _root_units(grouped[path])
        content = _assemble_sources(roots)
        module_files.append(
            ModuleFile(
                path=path,
                output_path=f"files/{path}",
                unit_ids=tuple(unit.unit_id for unit in roots),
                sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                content=content,
            )
        )

    return ModulePlan(
        name=_plan_name(seed_type, group_id, seed),
        seed_type=seed_type,
        seed_group_id=group_id,
        seed_unit_id=seed.unit_id,
        min_score=score,
        units=closure_units,
        files=tuple(module_files),
        resolved=tuple(
            sorted(
                resolved,
                key=lambda item: (
                    item.from_path,
                    item.from_qualname or "",
                    item.kind,
                    item.target,
                    item.to_path or item.to_file or "",
                    item.to_unit_id or 0,
                ),
            )
        ),
        external=tuple(
            sorted(
                external,
                key=lambda item: (
                    item.from_path,
                    item.from_qualname or "",
                    item.kind,
                    item.target,
                    item.reason,
                ),
            )
        ),
        duplicate_origins=duplicate_origins,
    )


def _safe_output_path(out_dir: Path, relative: str) -> Path:
    if not relative or relative.startswith("/") or "\\" in relative:
        raise ValueError(f"unsafe output path: {relative!r}")
    parts = PurePosixPath(relative).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe output path: {relative!r}")
    root = out_dir.resolve()
    target = (out_dir / Path(*parts)).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"unsafe output path: {relative!r}")
    return out_dir / Path(*parts)


def extract_module(
    plan: ModulePlan, out_dir: str | Path, *, dry_run: bool = False
) -> list[Path]:
    """Write a module plan under out_dir. Returns the written paths.

    A dry run writes nothing. A non-empty output directory is rejected so an
    existing extraction is never overwritten.
    """
    if dry_run:
        return []
    out = Path(out_dir)
    if out.exists():
        if not out.is_dir():
            raise NotADirectoryError(f"output path is not a directory: {out}")
        if any(out.iterdir()):
            raise FileExistsError(f"output directory is not empty: {out}")

    targets: list[tuple[Path, str]] = []
    for item in plan.files:
        target = _safe_output_path(out, item.output_path)
        targets.append((target, item.content))
    module_json = _safe_output_path(out, "module.json")
    module_data = json.dumps(plan.to_dict(), indent=2, ensure_ascii=False) + "\n"
    targets.append((module_json, module_data))

    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for target, content in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="")
        written.append(target)
    return written


def format_plan(plan: ModulePlan) -> str:
    """Format a module plan as compact text."""
    lines = [
        f"module plan name={plan.name} seed={plan.seed_type} "
        f"units={len(plan.units)} files={len(plan.files)} "
        f"resolved={len(plan.resolved)} external={len(plan.external)}"
    ]
    if plan.duplicate_origins:
        lines.append("duplicate origins:")
        for unit in plan.duplicate_origins:
            lines.append(
                f"  {unit.path}:{unit.start_line}-{unit.end_line} "
                f"{unit.kind} {unit.qualname} (unit {unit.unit_id})"
            )
    lines.append("units:")
    for unit in plan.units:
        lines.append(
            f"  {unit.path}:{unit.start_line}-{unit.end_line} "
            f"{unit.kind} {unit.qualname} (unit {unit.unit_id})"
        )
    lines.append("files:")
    for item in plan.files:
        ids = ",".join(str(unit_id) for unit_id in item.unit_ids)
        lines.append(
            f"  {item.output_path} <- {item.path} units={ids} sha256={item.sha256}"
        )
    if plan.resolved:
        lines.append("resolved dependencies:")
        for item in plan.resolved:
            origin = item.from_qualname or "<module>"
            target = item.to_path or item.to_file or ""
            if item.to_qualname:
                target = f"{target}:{item.to_qualname}"
            lines.append(
                f"  {item.kind} {item.target} ({origin}) -> {target}"
            )
    if plan.external:
        lines.append("external dependencies:")
        for item in plan.external:
            origin = item.from_qualname or "<module>"
            lines.append(
                f"  {item.kind} {item.target} ({origin}, {item.reason})"
            )
    return "\n".join(lines)
