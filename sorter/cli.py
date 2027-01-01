"""sorter.cli -- one command line for index, search, dupes, outline, modules,
and gate routing.

Entrypoint: ``python3 -m sorter`` (or ``python3 -m sorter.cli``).
The command is named ``sorter`` to avoid colliding with Galli's ``gate``
command. Stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Sequence

from sorter.catalog import build_catalog, write_catalog
from sorter.doctor import doctor_failed, run_doctor, status_label
from sorter.gates import route_file
from sorter.hopper import default_manifest_path, read_hopper_manifest
from sorter.ingestor import (
    DEFAULT_BATCH_SIZE,
    WRITE_AREA_DIR,
    execute_batch,
    list_remote,
    plan_batch,
)
from sorter.index import (
    DEFAULT_DB_NAME,
    DEFAULT_EXCLUDED_DIRS,
    build_index,
    outline_file,
    read_index_status,
    search_units,
    update_index,
)
from sorter.ledger import Ledger, LedgerEntry
from sorter.modules import (
    extract_module,
    format_plan,
    plan_module,
)
from sorter.pipeline import (
    APPROVAL_FILENAME,
    JOURNAL_FILENAME,
    PLAN_FILENAME,
    ROLLBACK_FILENAME,
    VERIFY_FILENAME,
    apply_plan,
    approve_plan,
    build_plan,
    preview_apply,
    preview_rollback,
    rollback_plan,
    verify_plan,
    write_plan,
)
from sorter.similar import (
    DEFAULT_MIN_SCORE,
    find_duplicates,
    format_report,
)


def _add_db(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        default=DEFAULT_DB_NAME,
        metavar="PATH",
        help=f"SQLite index file (default: {DEFAULT_DB_NAME})",
    )


def _add_local_backend_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--backend",
        choices=["local"],
        required=True,
        help="Storage backend for this run (local folder for offline runs)",
    )
    parser.add_argument(
        "--root",
        required=True,
        metavar="DIR",
        help="Root folder for the local backend",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sorter",
        description="Local Python code index, duplicate search, module planner, "
        "gate router, guarded downloads, source catalog, preflight, and safe "
        "sorting jobs. Stdlib only.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    index_parser = sub.add_parser("index", help="Build, update, or inspect an index")
    index_sub = index_parser.add_subparsers(dest="index_command", required=True)

    build_parser_ = index_sub.add_parser("build", help="Build a fresh index atomically")
    build_parser_.add_argument("--root", required=True, metavar="DIR", help="Folder to scan")
    _add_db(build_parser_)
    build_parser_.add_argument(
        "--exclude-dir",
        action="append",
        default=[],
        metavar="NAME",
        help="Extra directory name to skip; repeatable",
    )
    build_parser_.add_argument("--json", action="store_true", help="Print JSON")

    update_parser = index_sub.add_parser(
        "update", help="Update the index if .py files changed"
    )
    update_parser.add_argument("--root", required=True, metavar="DIR", help="Folder to scan")
    _add_db(update_parser)
    update_parser.add_argument(
        "--exclude-dir",
        action="append",
        default=[],
        metavar="NAME",
        help="Extra directory name to skip; repeatable",
    )
    update_parser.add_argument("--json", action="store_true", help="Print JSON")

    status_parser = index_sub.add_parser("status", help="Show index metadata and counts")
    _add_db(status_parser)
    status_parser.add_argument("--json", action="store_true", help="Print JSON")

    search_parser = sub.add_parser("search", help="Full-text search indexed units")
    search_parser.add_argument("query", help="Words to match")
    _add_db(search_parser)
    search_parser.add_argument(
        "--kind",
        choices=["class", "function", "method"],
        default=None,
        help="Only return this unit kind",
    )
    search_parser.add_argument(
        "--lang", default="python", help="Source language (only python is indexed)"
    )
    search_parser.add_argument(
        "--limit", type=int, default=20, help="Maximum results (default: 20)"
    )
    search_parser.add_argument("--json", action="store_true", help="Print JSON")

    dupes_parser = sub.add_parser("dupes", help="Find duplicate and near-duplicate units")
    _add_db(dupes_parser)
    dupes_parser.add_argument(
        "--min-score",
        type=float,
        default=DEFAULT_MIN_SCORE,
        help=f"Minimum near-duplicate score, 0..1 (default: {DEFAULT_MIN_SCORE:.2f})",
    )
    dupes_parser.add_argument("--json", action="store_true", help="Print JSON")

    outline_parser = sub.add_parser("outline", help="Show one indexed file's outline")
    outline_parser.add_argument("file", help="File path relative to the index root")
    _add_db(outline_parser)
    outline_parser.add_argument("--json", action="store_true", help="Print JSON")

    modules_parser = sub.add_parser("modules", help="Plan or extract a module")
    modules_sub = modules_parser.add_subparsers(dest="modules_command", required=True)
    for name, help_text in (
        ("plan", "Build a frozen dependency plan without writing files"),
        ("extract", "Write a module under --out with enabled=false"),
    ):
        module_parser = modules_sub.add_parser(name, help=help_text)
        module_parser.add_argument("group", nargs="?", type=int, help="Duplicate group ID")
        module_parser.add_argument(
            "--unit", type=int, default=None, help="Seed with one unit ID instead"
        )
        _add_db(module_parser)
        module_parser.add_argument(
            "--min-score",
            type=float,
            default=DEFAULT_MIN_SCORE,
            help=f"Minimum near-duplicate score for groups (default: {DEFAULT_MIN_SCORE:.2f})",
        )
        module_parser.add_argument("--json", action="store_true", help="Print JSON")
        if name == "extract":
            module_parser.add_argument(
                "--out", required=True, metavar="DIR", help="Output directory"
            )
            module_parser.add_argument(
                "--dry-run", action="store_true", help="Print the plan and write nothing"
            )

    route_parser = sub.add_parser(
        "route", help="Route files through Gates 1-3 and record the ledger"
    )
    route_parser.add_argument("paths", nargs="+", metavar="PATH", help="File or folder")
    route_parser.add_argument(
        "--root", default=".", metavar="DIR", help="Ledger root directory (default: .)"
    )
    route_parser.add_argument(
        "--manifests",
        default="manifests",
        metavar="DIR",
        help="Directory of manifest *.json files (default: manifests)",
    )
    route_parser.add_argument(
        "--dry-run", action="store_true", help="Do not write to the ledger"
    )
    route_parser.add_argument("--json", action="store_true", help="Print JSON")

    doctor_parser = sub.add_parser(
        "doctor", help="Run local preflight checks without touching remotes"
    )
    doctor_parser.add_argument(
        "--root", default=".", metavar="DIR", help="Working directory to check"
    )
    doctor_parser.add_argument(
        "--require-rclone",
        action="store_true",
        help="Fail when rclone is not on PATH",
    )
    doctor_parser.add_argument(
        "--min-free-mb",
        type=int,
        default=50,
        help="Minimum free disk space in MB (default: 50)",
    )
    doctor_parser.add_argument("--json", action="store_true", help="Print JSON")

    ingest_parser = sub.add_parser(
        "ingest", help="Plan or run guarded rclone downloads"
    )
    ingest_sub = ingest_parser.add_subparsers(dest="ingest_command", required=True)
    for ingest_name in ("plan", "pull"):
        ingest_item = ingest_sub.add_parser(
            ingest_name,
            help="Plan one download batch"
            if ingest_name == "plan"
            else "Download verified batches; dry-run unless --execute is given",
        )
        ingest_item.add_argument("--remote", required=True, metavar="REMOTE")
        ingest_item.add_argument("--hopper", required=True, metavar="DIR")
        ingest_item.add_argument(
            "--manifest",
            default=None,
            metavar="FILE",
            help="Verified hopper JSONL manifest (default: beside hopper)",
        )
        ingest_item.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help=f"New files per batch (default: {DEFAULT_BATCH_SIZE})",
        )
        ingest_item.add_argument("--json", action="store_true", help="Print JSON")
        if ingest_name == "pull":
            ingest_item.add_argument(
                "--execute",
                action="store_true",
                help="Download files; without this flag the command is a dry-run",
            )
            ingest_item.add_argument(
                "--batches",
                type=int,
                default=1,
                help="Number of batches to process; 0 means until complete (default: 1)",
            )

    catalog_parser = sub.add_parser(
        "catalog", help="Detect repositories and write an attribution report"
    )
    catalog_sub = catalog_parser.add_subparsers(dest="catalog_command", required=True)
    catalog_build = catalog_sub.add_parser(
        "build", help="Scan a local hopper and write catalog.json plus ATTRIBUTION.md"
    )
    catalog_build.add_argument("--root", required=True, metavar="DIR")
    catalog_build.add_argument("--out", required=True, metavar="DIR")
    catalog_build.add_argument(
        "--dry-run", action="store_true", help="Scan only; write no files"
    )
    catalog_build.add_argument("--json", action="store_true", help="Print JSON")

    job_parser = sub.add_parser(
        "job", help="Plan, approve, apply, verify, or roll back a sorting job"
    )
    job_sub = job_parser.add_subparsers(dest="job_command", required=True)

    job_plan = job_sub.add_parser(
        "plan", help="Build an immutable plan from verified hopper records"
    )
    job_plan.add_argument("--remote", required=True, metavar="REMOTE")
    job_plan.add_argument("--hopper", required=True, metavar="DIR")
    job_plan.add_argument(
        "--manifest",
        default=None,
        metavar="FILE",
        help="Verified hopper JSONL manifest (default: beside hopper)",
    )
    job_plan.add_argument("--job-id", required=True, metavar="ID")
    job_plan.add_argument(
        "--job-dir",
        default=None,
        metavar="DIR",
        help="Job folder (default: jobs/<job-id> beside the hopper)",
    )
    job_plan.add_argument("--json", action="store_true", help="Print JSON")

    job_approve = job_sub.add_parser(
        "approve", help="Approve one exact plan ID after a disk-space check"
    )
    job_approve.add_argument("--job-dir", required=True, metavar="DIR")
    job_approve.add_argument("--plan-id", required=True, metavar="SHA256")
    job_approve.add_argument(
        "--free-bytes",
        type=int,
        default=None,
        help="Free disk bytes to record (default: check the job folder disk)",
    )
    job_approve.add_argument("--json", action="store_true", help="Print JSON")

    job_verify = job_sub.add_parser(
        "verify", help="Check outputs independently and write verify.json"
    )
    job_verify.add_argument("--job-dir", required=True, metavar="DIR")
    _add_local_backend_args(job_verify)
    job_verify.add_argument("--json", action="store_true", help="Print JSON")

    for job_name, job_help in (
        ("apply", "Copy approved plan operations; dry-run unless --execute is given"),
        (
            "rollback",
            "Remove outputs made by this plan; dry-run unless --execute is given",
        ),
    ):
        job_write = job_sub.add_parser(job_name, help=job_help)
        job_write.add_argument("--job-dir", required=True, metavar="DIR")
        _add_local_backend_args(job_write)
        job_write.add_argument(
            "--execute",
            action="store_true",
            help="Write changes; without this flag the command is a dry-run",
        )
        job_write.add_argument("--json", action="store_true", help="Print JSON")
    return parser


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _format_outline(outline) -> str:
    lines = [
        f"file {outline.path} lines={outline.line_count} units={len(outline.units)} "
        f"sha256={outline.sha256}"
    ]
    if outline.parse_error:
        lines.append(f"parse_error: {outline.parse_error}")
    lines.append("imports:")
    if not outline.imports:
        lines.append("  (none)")
    for item in outline.imports:
        lines.append(f"  line {item['line']}: import {item['target']}")
    lines.append("units:")
    if not outline.units:
        lines.append("  (none)")
    for unit in outline.units:
        lines.append(
            f"  {unit.start_line}-{unit.end_line} {unit.kind} {unit.qualname} "
            f"(unit {unit.unit_id})"
        )
    return "\n".join(lines)


def load_manifests(manifests_dir: str | os.PathLike[str]) -> dict[str, dict]:
    """Load every *.json manifest in a directory, keyed by target name."""
    path = Path(manifests_dir)
    if not path.is_dir():
        raise NotADirectoryError(f"manifest directory not found: {path}")
    manifests: dict[str, dict] = {}
    for file_path in sorted(path.glob("*.json")):
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"cannot read manifest {file_path}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("slots"), list):
            raise ValueError(f"manifest {file_path} must be an object with a slots list")
        target = data.get("target") or file_path.stem
        if not isinstance(target, str) or not target:
            raise ValueError(f"manifest {file_path} has an invalid target")
        if target in manifests:
            raise ValueError(f"duplicate manifest target {target!r}")
        manifests[target] = data
    if not manifests:
        raise ValueError(f"no manifest *.json files found in {path}")
    return manifests


def collect_route_files(paths: Sequence[str]) -> list[Path]:
    """Expand file/folder arguments to regular files, skipping excluded dirs."""
    files: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        files.append(path)

    for raw in paths:
        path = Path(raw)
        if path.is_file():
            add(path)
            continue
        if path.is_dir():
            for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
                base = Path(dirpath)
                dirnames[:] = sorted(
                    name
                    for name in dirnames
                    if name not in DEFAULT_EXCLUDED_DIRS and not (base / name).is_symlink()
                )
                for name in sorted(filenames):
                    file_path = base / name
                    if file_path.is_symlink() or not file_path.is_file():
                        continue
                    add(file_path)
            continue
        raise FileNotFoundError(f"path not found: {raw}")
    return files


class _ReadOnlyLedger:
    """Minimal read-only ledger lookup for route --dry-run."""

    def __init__(self, root: Path) -> None:
        self.db_path = Path(root) / "sorter_ledger.db"
        self._conn: sqlite3.Connection | None = None
        if self.db_path.is_file():
            try:
                uri = self.db_path.resolve().as_uri() + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True)
                conn.execute("SELECT 1 FROM ledger LIMIT 1").fetchall()
                self._conn = conn
            except sqlite3.Error:
                if self._conn is not None:
                    self._conn.close()
                self._conn = None

    def get_by_sha256(self, sha256: str) -> LedgerEntry | None:
        if self._conn is None:
            return None
        try:
            row = self._conn.execute(
                "SELECT sha256, source_path, size, gate_result, assigned_bin, "
                "reason, timestamp FROM ledger WHERE sha256 = ?",
                (sha256,),
            ).fetchone()
        except sqlite3.Error:
            return None
        return LedgerEntry(*row) if row is not None else None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def _cmd_index(args: argparse.Namespace) -> None:
    if args.index_command == "build":
        stats = build_index(args.root, args.db, extra_excluded_dirs=args.exclude_dir)
        if args.json:
            _print_json(
                {
                    "root": stats.root,
                    "db_path": stats.db_path,
                    "files": stats.files,
                    "units": stats.units,
                    "refs": stats.refs,
                    "parse_errors": stats.parse_errors,
                }
            )
        else:
            print(
                f"indexed files={stats.files} units={stats.units} refs={stats.refs} "
                f"parse_errors={stats.parse_errors} db={stats.db_path}"
            )
        return

    if args.index_command == "update":
        stats = update_index(args.root, args.db, extra_excluded_dirs=args.exclude_dir)
        if args.json:
            _print_json(stats.to_dict())
        else:
            state = "rebuilt" if stats.rebuilt else "up-to-date"
            print(
                f"updated {state} changed={stats.changed} added={stats.added} "
                f"modified={stats.modified} removed={stats.removed} "
                f"files={stats.files} units={stats.units} refs={stats.refs} "
                f"parse_errors={stats.parse_errors} db={stats.db_path}"
            )
        return

    status = read_index_status(args.db)
    if args.json:
        _print_json(status.to_dict())
    else:
        print(
            f"index schema_version={status.schema_version} files={status.files} "
            f"units={status.units} refs={status.refs} "
            f"parse_errors={status.parse_errors} root={status.root} "
            f"size_bytes={status.size_bytes} db={status.db_path}"
        )


def _cmd_search(args: argparse.Namespace) -> None:
    units = search_units(
        args.db,
        args.query,
        kind=args.kind,
        lang=args.lang,
        limit=args.limit,
    )
    if args.json:
        _print_json(
            {
                "query": args.query,
                "kind": args.kind,
                "lang": args.lang,
                "count": len(units),
                "results": [unit.to_dict() for unit in units],
            }
        )
        return
    print(f"search results={len(units)} query={args.query!r}")
    if not units:
        print("  no matches")
        return
    for unit in units:
        print(
            f"  {unit.path}:{unit.start_line}-{unit.end_line} "
            f"{unit.kind} {unit.qualname} (unit {unit.unit_id})"
        )


def _cmd_dupes(args: argparse.Namespace) -> None:
    report = find_duplicates(args.db, min_score=args.min_score)
    if args.json:
        _print_json(report.to_dict())
    else:
        print(format_report(report))


def _cmd_outline(args: argparse.Namespace) -> None:
    outline = outline_file(args.db, args.file)
    if args.json:
        _print_json(outline.to_dict())
    else:
        print(_format_outline(outline))


def _cmd_modules(args: argparse.Namespace) -> None:
    if (args.group is None) == (args.unit is None):
        raise ValueError("give exactly one of GROUP or --unit UNIT")
    plan = plan_module(
        args.db,
        group_id=args.group,
        unit_id=args.unit,
        min_score=args.min_score,
    )
    if args.modules_command == "plan":
        if args.json:
            _print_json(plan.to_dict())
        else:
            print(format_plan(plan))
        return

    extract_module(plan, args.out, dry_run=args.dry_run)
    if args.dry_run:
        if args.json:
            data = plan.to_dict()
            data["dry_run"] = True
            data["out"] = str(Path(args.out))
            _print_json(data)
        else:
            print(format_plan(plan))
            print("dry-run: no files written")
        return
    if args.json:
        data = plan.to_dict()
        data["dry_run"] = False
        data["out"] = str(Path(args.out))
        _print_json(data)
    else:
        print(
            f"extracted name={plan.name} out={args.out} "
            f"files={len(plan.files)} units={len(plan.units)} enabled=false"
        )


def _cmd_route(args: argparse.Namespace) -> None:
    manifests = load_manifests(args.manifests)
    files = collect_route_files(args.paths)
    results: list[dict[str, object]] = []
    root = Path(args.root)
    if args.dry_run:
        read_ledger = _ReadOnlyLedger(root)
        try:
            for file_path in files:
                raw = file_path.read_bytes()
                sha256 = hashlib.sha256(raw).hexdigest()
                text = raw.decode("utf-8", errors="replace")
                source_path = str(file_path)
                result = route_file(
                    sha256, source_path, text, read_ledger, manifests  # type: ignore[arg-type]
                )
                results.append(
                    {
                        "path": source_path,
                        "sha256": sha256,
                        "size": len(raw),
                        "gate_result": result.gate_result,
                        "assigned_bin": result.assigned_bin,
                        "reason": result.reason,
                        "recorded": False,
                        "dry_run": True,
                    }
                )
        finally:
            read_ledger.close()
    else:
        with Ledger(root) as ledger:
            for file_path in files:
                raw = file_path.read_bytes()
                sha256 = hashlib.sha256(raw).hexdigest()
                text = raw.decode("utf-8", errors="replace")
                source_path = str(file_path)
                result = route_file(sha256, source_path, text, ledger, manifests)
                ledger.record(
                    sha256,
                    source_path,
                    len(raw),
                    result.gate_result,
                    result.assigned_bin,
                    result.reason,
                )
                results.append(
                    {
                        "path": source_path,
                        "sha256": sha256,
                        "size": len(raw),
                        "gate_result": result.gate_result,
                        "assigned_bin": result.assigned_bin,
                        "reason": result.reason,
                        "recorded": True,
                        "dry_run": False,
                    }
                )

    if args.json:
        _print_json({"root": str(root), "dry_run": args.dry_run, "results": results})
        return
    for item in results:
        print(
            f"{item['gate_result']} {item['assigned_bin']} {item['path']} "
            f"| {item['reason']}"
        )
    if args.dry_run:
        print("dry-run: ledger was not written")


def _cmd_doctor(args: argparse.Namespace) -> int:
    checks = run_doctor(
        args.root,
        require_rclone=args.require_rclone,
        min_free_mb=args.min_free_mb,
    )
    failed = doctor_failed(checks)
    if args.json:
        _print_json(
            {
                "root": str(Path(args.root).resolve()),
                "ok": not failed,
                "checks": [check.to_dict() for check in checks],
            }
        )
    else:
        for check in checks:
            print(f"{status_label(check)} {check.name}: {check.detail}")
        if failed:
            print("doctor: required checks failed", file=sys.stderr)
    return 1 if failed else 0


def _plan_counts(plan) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in plan:
        counts[item.reason] = counts.get(item.reason, 0) + 1
    return counts


def _validate_manifest_path(hopper: Path, manifest: Path) -> None:
    """Refuse a manifest path that is the hopper or inside it."""
    hopper_root = hopper.resolve()
    manifest_path = manifest.resolve()
    if manifest_path == hopper_root or hopper_root in manifest_path.parents:
        raise ValueError(
            f"manifest path must be outside the hopper directory: {manifest}"
        )


def _cmd_ingest(args: argparse.Namespace) -> int:
    hopper = Path(args.hopper)
    manifest = (
        Path(args.manifest) if args.manifest else default_manifest_path(hopper)
    )
    _validate_manifest_path(hopper, manifest)
    entries = list_remote(args.remote)

    if args.ingest_command == "plan":
        plan = plan_batch(
            entries,
            hopper,
            args.batch_size,
            verified=read_hopper_manifest(manifest),
        )
        counts = _plan_counts(plan)
        if args.json:
            _print_json(
                {
                    "remote": args.remote,
                    "hopper": str(hopper),
                    "manifest": str(manifest),
                    "batch_size": args.batch_size,
                    "counts": counts,
                    "items": [
                        {
                            "path": item.remote_path,
                            "size": item.size,
                            "reason": item.reason,
                        }
                        for item in plan
                    ],
                }
            )
            return 0
        print(
            f"ingest plan remote={args.remote} total={len(entries)} "
            f"new={counts.get('new', 0)} manifest={manifest} "
            + " ".join(f"{key}={value}" for key, value in sorted(counts.items()))
        )
        for item in plan:
            if item.reason not in {"skip_excluded", "deferred_batch_full"}:
                print(f"  {item.reason} {item.remote_path} ({item.size} bytes)")
        return 0

    if args.batches < 0:
        raise ValueError("--batches must be 0 or more")
    execute = bool(args.execute)
    batch_reports: list[dict[str, object]] = []
    downloaded: list[str] = []
    processed = 0
    limit = args.batches
    while limit == 0 or processed < limit:
        plan = plan_batch(
            entries,
            hopper,
            args.batch_size,
            verified=read_hopper_manifest(manifest),
        )
        counts = _plan_counts(plan)
        new_items = [item for item in plan if item.reason == "new"]
        if execute:
            results = execute_batch(
                args.remote,
                plan,
                hopper,
                dry_run=False,
                manifest_path=manifest,
            )
            batch_downloaded = [path for path, ok in results if ok]
            downloaded.extend(batch_downloaded)
        else:
            batch_downloaded = []
        batch_reports.append(
            {
                "counts": counts,
                "new": [item.remote_path for item in new_items],
                "downloaded": batch_downloaded,
            }
        )
        processed += 1
        if not new_items or not execute:
            break

    dry_run = not execute
    if args.json:
        _print_json(
            {
                "remote": args.remote,
                "hopper": str(hopper),
                "manifest": str(manifest),
                "batch_size": args.batch_size,
                "dry_run": dry_run,
                "batches_run": len(batch_reports),
                "downloaded": downloaded,
                "batch_reports": batch_reports,
            }
        )
        return 0
    print(
        f"ingest pull remote={args.remote} hopper={hopper} "
        f"manifest={manifest} batches={len(batch_reports)}"
    )
    for index, report in enumerate(batch_reports, start=1):
        counts = report["counts"]
        print(
            f"  batch {index}: new={counts.get('new', 0)} "
            f"rejected={counts.get('reject_unsafe_path', 0) + counts.get('reject_path_conflict', 0) + counts.get('reject_write_area', 0)} "
            f"needs_verify={counts.get('needs_verify', 0)}"
        )
    if dry_run:
        print("dry-run: no files downloaded (pass --execute to download)")
    else:
        print(f"downloaded={len(downloaded)} verified_manifest={manifest}")
    return 0


def _cmd_catalog(args: argparse.Namespace) -> int:
    catalog = build_catalog(args.root)
    if args.dry_run:
        if args.json:
            data = catalog.to_dict()
            data["dry_run"] = True
            _print_json(data)
        else:
            print(
                f"catalog repos={len(catalog.repos)} "
                f"unassigned={len(catalog.unassigned_files)} "
                "dry-run: no files written"
            )
        return 0
    written = write_catalog(catalog, args.out)
    if args.json:
        data = catalog.to_dict()
        data["dry_run"] = False
        data["out"] = str(args.out)
        data["files"] = [str(path) for path in written]
        _print_json(data)
    else:
        print(
            f"catalog repos={len(catalog.repos)} "
            f"unassigned={len(catalog.unassigned_files)} "
            f"out={args.out} files={len(written)}"
        )
    return 0


def _open_local_backend(root: str):
    from sorter.local_backend import LocalFolderBackend

    try:
        return LocalFolderBackend(root)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot open local backend root: {exc}") from exc


def _cmd_job(args: argparse.Namespace) -> int:
    if args.job_command == "plan":
        hopper = Path(args.hopper)
        manifest = (
            Path(args.manifest) if args.manifest else default_manifest_path(hopper)
        )
        _validate_manifest_path(hopper, manifest)
        job_dir = (
            Path(args.job_dir)
            if args.job_dir
            else hopper.parent / "jobs" / args.job_id
        )
        plan = build_plan(args.remote, hopper, manifest, args.job_id)
        write_plan(job_dir, plan)
        plan_id = str(plan["plan_id"])
        snapshot = plan["source_snapshot"]
        plan_path = job_dir / PLAN_FILENAME
        if args.json:
            _print_json(
                {
                    "job_dir": str(job_dir),
                    "plan_path": str(plan_path),
                    "plan_id": plan_id,
                    "plan": plan,
                }
            )
            return 0
        print(f"plan {plan_id}")
        print(f"  job      {plan['job_id']}")
        print(f"  remote   {plan['remote']}")
        print(f"  hopper   {plan['hopper']}")
        print(
            f"  files    {snapshot['file_count']} "
            f"({snapshot['total_bytes']} bytes)"
        )
        print(f"  target   {WRITE_AREA_DIR}/{plan['job_id']}/...")
        print(f"  file     {plan_path}")
        print(
            "next: python3 -m sorter job approve "
            f"--job-dir {job_dir} --plan-id {plan_id}"
        )
        return 0

    job_dir = Path(args.job_dir)
    if args.job_command == "approve":
        approval = approve_plan(job_dir, args.plan_id, free_bytes=args.free_bytes)
        if args.json:
            _print_json({"job_dir": str(job_dir), "approval": approval})
            return 0
        print(f"approved {approval['plan_id']}")
        print(f"  job      {approval['job_id']}")
        print(f"  files    {approval['file_count']}")
        print(f"  bytes    {approval['total_bytes']}")
        print(f"  free     {approval['disk_free_bytes']}")
        print(f"  file     {job_dir / APPROVAL_FILENAME}")
        return 0

    backend = _open_local_backend(args.root)
    plan_path = job_dir / PLAN_FILENAME
    approval_path = job_dir / APPROVAL_FILENAME
    journal_path = job_dir / JOURNAL_FILENAME
    verify_path = job_dir / VERIFY_FILENAME
    rollback_path = job_dir / ROLLBACK_FILENAME

    if args.job_command == "verify":
        report = verify_plan(plan_path, journal_path, verify_path, backend)
        if args.json:
            _print_json(report)
        else:
            print(f"verify {report['plan_id']} {'PASS' if report['ok'] else 'FAIL'}")
            checks = report["checks"]
            for name in sorted(checks):
                print(f"  {'PASS' if checks[name] else 'FAIL'}  {name}")
            counts = report["counts"]
            print(
                f"  planned={counts['planned']} present={counts['present']} "
                f"missing={counts['missing']} mismatched={counts['mismatched']} "
                f"not_finished={counts['not_finished']} "
                f"unexpected={counts['unexpected']}"
            )
            print(f"  file     {verify_path}")
        return 0 if report["ok"] else 1

    if args.job_command == "apply":
        if not args.execute:
            preview = preview_apply(plan_path, approval_path, backend)
            if args.json:
                _print_json(preview)
            else:
                print(f"apply preview {preview['plan_id']}")
                for item in preview["items"]:
                    print(
                        f"  {item['status']:<14} {item['source_path']} -> "
                        f"{item['target_path']} ({item['size']} bytes)"
                    )
                ready = sum(
                    1 for item in preview["items"] if item["status"] == "ready"
                )
                print(
                    f"dry-run: {ready}/{len(preview['items'])} ready; "
                    "pass --execute to copy"
                )
            return 0 if preview["ok"] else 1
        completed = apply_plan(plan_path, approval_path, journal_path, backend)
        if args.json:
            _print_json(
                {"job_dir": str(job_dir), "dry_run": False, "copied": completed}
            )
        else:
            print(f"apply {len(completed)} copied")
            for item in completed:
                print(f"  {item['target_path']}")
            print(f"  journal  {journal_path}")
            print(
                "next: python3 -m sorter job verify "
                f"--job-dir {job_dir} --backend local --root {args.root}"
            )
        return 0

    if args.job_command == "rollback":
        if not args.execute:
            preview = preview_rollback(plan_path, journal_path, backend)
            if args.json:
                _print_json(preview)
            else:
                print(f"rollback preview {preview['plan_id']}")
                for item in preview["targets"]:
                    state = "remove" if item["exists"] else "missing"
                    print(f"  {state:<8} {item['target_path']}")
                print(
                    f"dry-run: {preview['count']} target(s); "
                    "pass --execute to delete"
                )
            return 0
        report = rollback_plan(plan_path, journal_path, rollback_path, backend)
        if args.json:
            _print_json(report)
        else:
            print(f"rollback {report['plan_id']} removed={len(report['removed'])}")
            for path in report["removed"]:
                print(f"  removed  {path}")
            for path in report["missing"]:
                print(f"  missing  {path}")
            print(f"  file     {rollback_path}")
        return 0

    raise ValueError(f"unknown job command: {args.job_command}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = 0
    try:
        if args.command == "index":
            _cmd_index(args)
        elif args.command == "search":
            _cmd_search(args)
        elif args.command == "dupes":
            _cmd_dupes(args)
        elif args.command == "outline":
            _cmd_outline(args)
        elif args.command == "modules":
            _cmd_modules(args)
        elif args.command == "route":
            _cmd_route(args)
        elif args.command == "doctor":
            result = _cmd_doctor(args)
        elif args.command == "ingest":
            result = _cmd_ingest(args)
        elif args.command == "catalog":
            result = _cmd_catalog(args)
        elif args.command == "job":
            result = _cmd_job(args)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
