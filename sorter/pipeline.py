"""sorter.pipeline -- immutable plan, approval gate, additive copy, verify, rollback.

Implements the backend-neutral core of ``docs/PIPELINE.md``:

- a plan is a JSON file whose ``plan_id`` is the SHA-256 of its canonical body.
  Plans are written once and never changed; any input change creates a new
  ``plan_id``.
- approval names one exact ``plan_id`` and records the disk-space check.
- apply refuses a changed plan, a missing or changed approval, or a changed
  source. It copies only to new paths inside ``_code-sorter/<job_id>/`` and
  journals each step with fsync.
- verify re-reads the plan, the journal, and the remote outputs independently.
- rollback removes only the outputs that the journal lists as finished for the
  selected plan. Original files are never touched.

The storage backend is a small object with ``list``, ``stat``, ``hash``,
``copy_to_new``, and ``delete_output`` methods. All paths are relative to the
job remote root and use ``/``. The concrete backend (rclone or another adapter)
is chosen separately; this module never runs a shell and never runs downloaded
code.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Protocol

from sorter.catalog import SKIP_DIRS, build_catalog
from sorter.hopper import read_hopper_manifest, sha256_file, verify_local_record
from sorter.ingestor import WRITE_AREA_DIR, is_excluded, is_in_write_area
from sorter.safe_paths import conflicting_paths, validate_remote_path

PIPELINE_SCHEMA_VERSION = 1
PLAN_FILENAME = "plan.json"
APPROVAL_FILENAME = "approval.json"
JOURNAL_FILENAME = "journal.jsonl"
VERIFY_FILENAME = "verify.json"
ROLLBACK_FILENAME = "rollback.json"

ALLOWED_OPERATION = "copy_additive"
PLAN_POLICY = {
    "additive_only": True,
    "overwrite": False,
    "delete": False,
}
REQUIRED_VERIFICATION_CHECKS = (
    "plan_hash",
    "journal_finished",
    "targets_present",
    "target_sha256",
    "no_unexpected_outputs",
)
ROLLBACK_EVENTS = frozenset({"started", "finished", "failed"})
ROLLBACK_RETIRE_EVENTS = frozenset(
    {"refused", "rollback_removed", "rollback_skipped_missing"}
)

_HEX_DIGITS = frozenset("0123456789abcdef")


class PipelineError(ValueError):
    """Base error for the safe sorting pipeline."""


class PlanError(PipelineError):
    """Raised when a plan is missing, changed, unsafe, or incomplete."""


class ApprovalError(PipelineError):
    """Raised when an approval does not name the exact plan and its checks."""


class ApplyError(PipelineError):
    """Raised when an additive copy cannot run safely."""


class RollbackError(PipelineError):
    """Raised when rollback cannot remove a journaled output safely."""


@dataclass(frozen=True)
class RemoteFile:
    """One file on the storage backend, with paths relative to the job root."""

    path: str
    size: int
    sha256: str | None = None


class StorageBackend(Protocol):
    """Minimal backend interface for the pipeline.

    Implementations map remote paths to objects relative to the job remote
    root. They must never overwrite an existing target in ``copy_to_new`` and
    must never delete anything outside the path they are given.
    """

    def list(self, root: str) -> list[RemoteFile]:
        """Return files under ``root`` recursively (relative paths)."""

    def stat(self, path: str) -> RemoteFile | None:
        """Return file metadata, or None when the path does not exist."""

    def hash(self, path: str) -> str | None:
        """Return the SHA-256 hex digest, or None when unavailable."""

    def copy_to_new(self, source_path: str, target_path: str) -> None:
        """Copy one file to a new target path; refuse an existing target."""

    def delete_output(self, target_path: str) -> None:
        """Delete one journaled output path."""


def _is_exclusive_create_refusal(exc: BaseException) -> bool:
    if isinstance(exc, FileExistsError):
        return True
    return isinstance(exc, OSError) and exc.errno == errno.EEXIST


def backend_fingerprint(backend: StorageBackend) -> str:
    """Return a stable backend identity/root fingerprint for journal records."""
    method = getattr(backend, "fingerprint", None)
    if callable(method):
        value = method()
        if not isinstance(value, str) or not value.strip():
            raise PipelineError("backend fingerprint must be a non-empty string")
        return value.strip()
    root = getattr(backend, "root", None)
    if root is not None:
        digest = hashlib.sha256(str(Path(root).resolve()).encode("utf-8")).hexdigest()
        return f"{type(backend).__name__}:{digest}"
    return f"{type(backend).__module__}.{type(backend).__qualname__}"


def canonical_json(data: object) -> str:
    """Return deterministic JSON used for plan hashing."""
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_plan_id(plan_body: Mapping[str, object]) -> str:
    """Return the SHA-256 of a plan body. The body must not contain plan_id."""
    if "plan_id" in plan_body:
        raise PlanError("plan body must not include plan_id")
    return hashlib.sha256(canonical_json(plan_body).encode("utf-8")).hexdigest()


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in _HEX_DIGITS for char in value)
    )


def _validate_job_id(job_id: object) -> None:
    if not isinstance(job_id, str) or not job_id:
        raise PlanError("job_id is required")
    if "/" in job_id or "\\" in job_id:
        raise PlanError(f"job_id must be one folder name: {job_id!r}")
    problems = validate_remote_path(job_id)
    if problems:
        raise PlanError(
            f"unsafe job_id {job_id!r}: " + "; ".join(problems)
        )
    if job_id.casefold() == WRITE_AREA_DIR.casefold():
        raise PlanError(f"job_id must not be {WRITE_AREA_DIR!r}")


def _validate_remote(remote: object) -> None:
    if not isinstance(remote, str) or not remote or ":" not in remote:
        raise PlanError("remote must use the 'name:path' form")
    if remote.startswith(":"):
        raise PlanError("remote must use the 'name:path' form")
    if is_in_write_area(remote):
        raise PlanError(
            f"refusing to use the {WRITE_AREA_DIR!r} write area as a source: {remote!r}"
        )


def _validate_plan_body(plan: Mapping[str, object]) -> None:
    if plan.get("schema_version") != PIPELINE_SCHEMA_VERSION:
        raise PlanError("unsupported plan schema_version")
    for key in (
        "plan_id",
        "job_id",
        "remote",
        "hopper",
        "manifest_sha256",
        "source_snapshot",
        "repos",
        "operations",
        "policy",
        "verification",
    ):
        if key not in plan:
            raise PlanError(f"plan is missing field: {key}")
    if not _is_sha256(plan["plan_id"]):
        raise PlanError("plan_id is not a SHA-256 hex digest")
    _validate_job_id(plan["job_id"])
    _validate_remote(plan["remote"])
    if not isinstance(plan["hopper"], str) or not plan["hopper"]:
        raise PlanError("plan hopper must be a path string")
    manifest_hash = plan["manifest_sha256"]
    if manifest_hash is not None and not _is_sha256(manifest_hash):
        raise PlanError("plan manifest_sha256 is invalid")
    if plan["policy"] != PLAN_POLICY:
        raise PlanError("plan policy must be additive only: no overwrite, no delete")
    verification = plan["verification"]
    if (
        not isinstance(verification, dict)
        or verification.get("required_checks") != list(REQUIRED_VERIFICATION_CHECKS)
    ):
        raise PlanError("plan verification checks are not supported")
    if not isinstance(plan["repos"], list):
        raise PlanError("plan repos must be a list")
    snapshot = plan["source_snapshot"]
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("files"), list):
        raise PlanError("plan source_snapshot must contain a files list")
    operations = plan["operations"]
    if not isinstance(operations, list) or not operations:
        raise PlanError("plan has no operations")

    job_id = plan["job_id"]
    assert isinstance(job_id, str)
    sources: list[str] = []
    targets: list[str] = []
    for index, operation in enumerate(operations):
        if not isinstance(operation, dict):
            raise PlanError(f"operation {index} is not an object")
        if operation.get("op") != ALLOWED_OPERATION:
            raise PlanError(
                f"operation {index} must be {ALLOWED_OPERATION!r}; "
                "other operation types are not allowed"
            )
        source = operation.get("source_path")
        target = operation.get("target_path")
        size = operation.get("size")
        digest = operation.get("sha256")
        if not isinstance(source, str) or not source:
            raise PlanError(f"operation {index} has an invalid source_path")
        if not isinstance(target, str) or not target:
            raise PlanError(f"operation {index} has an invalid target_path")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise PlanError(f"operation {index} has an invalid size")
        if not _is_sha256(digest):
            raise PlanError(f"operation {index} has an invalid sha256")
        if is_in_write_area(source):
            raise PlanError(
                f"operation {index} source is inside the write area: {source!r}"
            )
        if is_excluded(source):
            raise PlanError(f"operation {index} source is excluded: {source!r}")
        problems = validate_remote_path(source)
        if problems:
            raise PlanError(
                f"operation {index} has an unsafe source_path: "
                + "; ".join(problems)
            )
        problems = validate_remote_path(target)
        if problems:
            raise PlanError(
                f"operation {index} has an unsafe target_path: "
                + "; ".join(problems)
            )
        expected_target = f"{WRITE_AREA_DIR}/{job_id}/{source}"
        if target != expected_target:
            raise PlanError(
                f"operation {index} target must be {expected_target!r}, got {target!r}"
            )
        sources.append(source)
        targets.append(target)

    if len(set(sources)) != len(sources):
        raise PlanError("plan has duplicate source paths")
    if len(set(targets)) != len(targets):
        raise PlanError("plan has duplicate target paths")
    source_conflicts = conflicting_paths(sources)
    if source_conflicts:
        raise PlanError(
            "plan has conflicting source paths: "
            + ", ".join(sorted(source_conflicts))
        )
    target_conflicts = conflicting_paths(targets)
    if target_conflicts:
        raise PlanError(
            "plan has conflicting target paths: "
            + ", ".join(sorted(target_conflicts))
        )


def validate_plan(plan: Mapping[str, object]) -> None:
    """Check the plan schema, policy, paths, and immutable plan hash."""
    if not isinstance(plan, dict):
        raise PlanError("plan must be a JSON object")
    _validate_plan_body(plan)
    body = {key: value for key, value in plan.items() if key != "plan_id"}
    if compute_plan_id(body) != plan["plan_id"]:
        raise PlanError("plan hash mismatch: the plan was changed after creation")


def _walk_hopper_files(root: Path) -> list[str]:
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIP_DIRS and not (base / name).is_symlink()
        )
        for name in sorted(filenames):
            path = base / name
            if name == ".git" or path.is_symlink() or not path.is_file():
                continue
            files.append(path.relative_to(root).as_posix())
    return sorted(files)


def _repo_depth(repo_path: str) -> int:
    return 0 if repo_path == "." else len(repo_path.split("/"))


def _owner_repo(path: str, repo_paths: list[str]) -> str | None:
    best: str | None = None
    for repo_path in repo_paths:
        matches = (
            repo_path == "."
            or path == repo_path
            or path.startswith(repo_path + "/")
        )
        if matches and (best is None or _repo_depth(repo_path) > _repo_depth(best)):
            best = repo_path
    return best


def build_plan(
    remote: str,
    hopper_dir: str | Path,
    manifest_path: str | Path,
    job_id: str,
) -> dict[str, object]:
    """Build an immutable additive-copy plan from verified hopper records.

    Every included file must have a manifest record that matches the current
    local size and SHA-256. Every file of a detected repository must have such
    a record, or the plan fails.
    """
    _validate_remote(remote)
    _validate_job_id(job_id)
    hopper = Path(hopper_dir)
    if not hopper.is_dir():
        raise PlanError(f"hopper is not a directory: {hopper}")
    manifest = Path(manifest_path)
    try:
        records = read_hopper_manifest(manifest)
    except ValueError as exc:
        raise PlanError(f"cannot read hopper manifest: {exc}") from exc
    if not records:
        raise PlanError("no verified hopper records found for this plan")

    verified: dict[str, dict[str, object]] = {}
    for path in sorted(records):
        record = records[path]
        if is_in_write_area(record.path):
            raise PlanError(
                f"refusing hopper record inside the write area: {record.path!r}"
            )
        if is_excluded(record.path):
            raise PlanError(
                f"refusing hopper record for an excluded path: {record.path!r}"
            )
        if record.remote != remote:
            raise PlanError(
                f"hopper record remote {record.remote!r} does not match {remote!r}"
            )
        problems = validate_remote_path(record.path)
        if problems:
            raise PlanError(
                f"hopper record path {record.path!r} is unsafe: "
                + "; ".join(problems)
            )
        ok, detail = verify_local_record(hopper, record)
        if not ok:
            raise PlanError(
                f"hopper file failed verification for {record.path!r}: {detail}"
            )
        verified[record.path] = {
            "path": record.path,
            "size": record.size,
            "sha256": record.sha256,
        }

    catalog = build_catalog(hopper).to_dict()
    repo_paths = [str(repo["path"]) for repo in catalog["repos"]]
    repo_files: dict[str, list[dict[str, object]]] = {
        path: [] for path in repo_paths
    }
    for relative in _walk_hopper_files(hopper.resolve()):
        owner = _owner_repo(relative, repo_paths)
        if owner is None:
            continue
        if relative not in verified:
            raise PlanError(
                f"repository file lacks a verified hopper record: {relative!r}"
            )
        repo_files[owner].append(verified[relative])

    repos: list[dict[str, object]] = []
    for repo in catalog["repos"]:
        repo_path = str(repo["path"])
        files = sorted(repo_files[repo_path], key=lambda item: str(item["path"]))
        repos.append(
            {
                "name": repo["name"],
                "path": repo_path,
                "origin": repo["origin"],
                "license": repo["license"],
                "files": files,
            }
        )

    files = [verified[path] for path in sorted(verified)]
    operations = [
        {
            "op": ALLOWED_OPERATION,
            "source_path": path,
            "target_path": f"{WRITE_AREA_DIR}/{job_id}/{path}",
            "size": verified[path]["size"],
            "sha256": verified[path]["sha256"],
        }
        for path in sorted(verified)
    ]
    body: dict[str, object] = {
        "schema_version": PIPELINE_SCHEMA_VERSION,
        "job_id": job_id,
        "remote": remote,
        "hopper": str(hopper),
        "manifest_sha256": sha256_file(manifest) if manifest.is_file() else None,
        "source_snapshot": {
            "remote": remote,
            "file_count": len(files),
            "total_bytes": sum(int(item["size"]) for item in files),
            "files": files,
        },
        "repos": repos,
        "operations": operations,
        "policy": dict(PLAN_POLICY),
        "verification": {"required_checks": list(REQUIRED_VERIFICATION_CHECKS)},
    }
    plan: dict[str, object] = {"plan_id": compute_plan_id(body)}
    plan.update(body)
    validate_plan(plan)
    return plan


def write_plan(job_dir: str | Path, plan: Mapping[str, object]) -> Path:
    """Write ``plan.json`` once. An existing plan is never overwritten."""
    validate_plan(plan)
    job = Path(job_dir)
    job.mkdir(parents=True, exist_ok=True)
    path = job / PLAN_FILENAME
    text = json.dumps(plan, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise PlanError(f"plan already exists and cannot be changed: {path}") from exc
    return path


def load_plan(plan_path: str | Path) -> dict[str, object]:
    """Read a plan, validate its schema, and verify its immutable hash."""
    path = Path(plan_path)
    if not path.is_file():
        raise PlanError(f"plan file not found: {path}")
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PlanError(f"cannot read plan {path}: {exc}") from exc
    if not isinstance(plan, dict):
        raise PlanError("plan must be a JSON object")
    validate_plan(plan)
    return plan


def plan_total_bytes(plan: Mapping[str, object]) -> int:
    """Return the total byte count of all plan operations."""
    validate_plan(plan)
    return sum(int(op["size"]) for op in plan["operations"])  # type: ignore[index]


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def make_approval(
    plan: Mapping[str, object],
    entered_plan_id: str,
    *,
    free_bytes: int,
    approved_at: str | None = None,
) -> dict[str, object]:
    """Build an approval for one exact plan hash after a disk-space check."""
    validate_plan(plan)
    if not isinstance(entered_plan_id, str) or entered_plan_id != plan["plan_id"]:
        raise ApprovalError(
            "approval refused: entered plan ID does not match the exact plan hash"
        )
    if not isinstance(free_bytes, int) or isinstance(free_bytes, bool) or free_bytes < 0:
        raise ApprovalError("free disk space value is invalid")
    total = plan_total_bytes(plan)
    if free_bytes < total:
        raise ApprovalError(
            f"approval refused: not enough free disk space: "
            f"need {total} bytes, have {free_bytes}"
        )
    return {
        "schema_version": PIPELINE_SCHEMA_VERSION,
        "plan_id": plan["plan_id"],
        "job_id": plan["job_id"],
        "total_bytes": total,
        "file_count": len(plan["operations"]),  # type: ignore[arg-type]
        "disk_free_bytes": free_bytes,
        "approved_at": approved_at or _utc_now(),
    }


def write_approval(
    approval_path: str | Path, approval: Mapping[str, object]
) -> Path:
    """Write ``approval.json`` once. An existing approval is never overwritten."""
    path = Path(approval_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(approval, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise ApprovalError(
            f"approval already exists and cannot be changed: {path}"
        ) from exc
    return path


def approve_plan(
    job_dir: str | Path,
    entered_plan_id: str,
    *,
    free_bytes: int | None = None,
    approved_at: str | None = None,
) -> dict[str, object]:
    """Approve the job plan when the entered plan ID matches exactly."""
    job = Path(job_dir)
    plan = load_plan(job / PLAN_FILENAME)
    if free_bytes is None:
        try:
            free_bytes = shutil.disk_usage(job).free
        except OSError as exc:
            raise ApprovalError(f"cannot read free disk space: {exc}") from exc
    approval = make_approval(
        plan, entered_plan_id, free_bytes=free_bytes, approved_at=approved_at
    )
    write_approval(job / APPROVAL_FILENAME, approval)
    return approval


def load_approval(approval_path: str | Path) -> dict[str, object]:
    """Read and validate an approval file."""
    path = Path(approval_path)
    if not path.is_file():
        raise ApprovalError(f"approval file not found: {path}")
    try:
        approval = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApprovalError(f"cannot read approval {path}: {exc}") from exc
    if not isinstance(approval, dict):
        raise ApprovalError("approval must be a JSON object")
    if approval.get("schema_version") != PIPELINE_SCHEMA_VERSION:
        raise ApprovalError("unsupported approval schema_version")
    for key in (
        "plan_id",
        "job_id",
        "total_bytes",
        "file_count",
        "disk_free_bytes",
        "approved_at",
    ):
        if key not in approval:
            raise ApprovalError(f"approval is missing field: {key}")
    if not _is_sha256(approval["plan_id"]):
        raise ApprovalError("approval plan_id is invalid")
    if not isinstance(approval["job_id"], str) or not approval["job_id"]:
        raise ApprovalError("approval job_id is invalid")
    for key in ("total_bytes", "file_count", "disk_free_bytes"):
        value = approval[key]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ApprovalError(f"approval {key} is invalid")
    if not isinstance(approval["approved_at"], str) or not approval["approved_at"]:
        raise ApprovalError("approval approved_at is invalid")
    return approval


def check_approval(
    plan: Mapping[str, object], approval: Mapping[str, object]
) -> None:
    """Refuse unless the approval names the plan hash and its summary."""
    validate_plan(plan)
    if not isinstance(approval, Mapping):
        raise ApprovalError("approval must be an object")
    if approval.get("plan_id") != plan["plan_id"]:
        raise ApprovalError("approval does not match this plan hash")
    if approval.get("job_id") != plan["job_id"]:
        raise ApprovalError("approval job_id does not match the plan")
    total = plan_total_bytes(plan)
    if approval.get("total_bytes") != total:
        raise ApprovalError("approval total_bytes does not match the plan")
    if approval.get("file_count") != len(plan["operations"]):  # type: ignore[arg-type]
        raise ApprovalError("approval file_count does not match the plan")
    free = approval.get("disk_free_bytes")
    if not isinstance(free, int) or free < total:
        raise ApprovalError("approval does not include the required disk-space check")


def _journal_line_is_valid(raw: bytes) -> bool:
    try:
        event = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(event, dict):
        return False
    return (
        isinstance(event.get("event"), str)
        and bool(event.get("event"))
        and isinstance(event.get("plan_id"), str)
        and bool(event.get("plan_id"))
    )


def _repair_unterminated_journal_tail(path: Path) -> None:
    """Terminate a complete final event or truncate an ignored partial tail."""
    if not path.is_file():
        return
    with open(path, "r+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            return
        handle.seek(-1, os.SEEK_END)
        if handle.read(1) == b"\n":
            return
        handle.seek(0)
        data = handle.read()
        last_newline = data.rfind(b"\n")
        tail = data[last_newline + 1 :]
        if _journal_line_is_valid(tail):
            handle.seek(0, os.SEEK_END)
            handle.write(b"\n")
        else:
            handle.truncate(last_newline + 1 if last_newline >= 0 else 0)
        handle.flush()
        os.fsync(handle.fileno())


def append_journal_event(
    journal_path: str | Path,
    event: Mapping[str, object],
    *,
    backend_fingerprint: str | None = None,
) -> None:
    """Repair an unterminated tail, then append one event and fsync it."""
    if not isinstance(event.get("event"), str) or not event.get("event"):
        raise PipelineError("journal event needs an event name")
    if not isinstance(event.get("plan_id"), str) or not event.get("plan_id"):
        raise PipelineError("journal event needs a plan_id")
    payload: dict[str, object] = dict(event)
    if backend_fingerprint is not None:
        payload["backend_fingerprint"] = backend_fingerprint
    path = Path(journal_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _repair_unterminated_journal_tail(path)
    line = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_journal(journal_path: str | Path) -> list[dict[str, object]]:
    """Read journal events.

    A missing journal is empty. A malformed final line without a trailing
    newline is ignored as an interrupted append. Any other malformed line
    raises ``PipelineError`` because silent journal damage is unsafe.
    """
    path = Path(journal_path)
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return []
    lines = text.splitlines()
    complete_final_line = text.endswith("\n")
    events: list[dict[str, object]] = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            is_partial_tail = index == len(lines) - 1 and not complete_final_line
            if is_partial_tail:
                break
            raise PipelineError(
                f"malformed journal line {index + 1}: {exc}"
            ) from exc
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("event"), str)
            or not isinstance(data.get("plan_id"), str)
        ):
            raise PipelineError(f"journal line {index + 1} is not a valid event")
        events.append(data)
    return events


def write_report(report_path: str | Path, payload: Mapping[str, object]) -> Path:
    """Write a JSON report atomically."""
    path = Path(report_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
    return path


def _check_sources_unchanged(
    plan: Mapping[str, object], backend: StorageBackend
) -> None:
    for operation in plan["operations"]:  # type: ignore[index]
        source = operation["source_path"]
        try:
            info = backend.stat(source)
        except Exception as exc:
            raise ApplyError(f"cannot read source {source!r}: {exc}") from exc
        if info is None:
            raise ApplyError(f"source is missing: {source!r}")
        if info.size != operation["size"]:
            raise ApplyError(
                f"source size changed for {source!r}: "
                f"plan={operation['size']} remote={info.size}"
            )
        try:
            digest = backend.hash(source)
        except Exception as exc:
            raise ApplyError(f"cannot hash source {source!r}: {exc}") from exc
        if digest is None:
            raise ApplyError(f"cannot confirm source hash for {source!r}")
        if digest != operation["sha256"]:
            raise ApplyError(f"source hash changed for {source!r}")


def apply_plan(
    plan_path: str | Path,
    approval_path: str | Path,
    journal_path: str | Path,
    backend: StorageBackend,
) -> list[dict[str, object]]:
    """Run an approved plan as additive copies into new paths only.

    Refuses a changed plan, a missing or non-matching approval, a changed
    source, an existing target, or a journal from another backend root. On a
    backend failure, journals the failure and stops. Completed outputs stay in
    place for inspection or rollback.
    """
    plan = load_plan(plan_path)
    approval = load_approval(approval_path)
    check_approval(plan, approval)
    plan_id = plan["plan_id"]
    assert isinstance(plan_id, str)
    events = read_journal(journal_path)
    fingerprint = _check_backend_match(
        plan_id,
        events,
        backend,
        error_type=ApplyError,
        action="apply",
    )
    _check_sources_unchanged(plan, backend)
    completed: list[dict[str, object]] = []
    for index, operation in enumerate(plan["operations"]):  # type: ignore[index]
        source = operation["source_path"]
        target = operation["target_path"]
        base_event: dict[str, object] = {
            "plan_id": plan_id,
            "op_index": index,
            "source_path": source,
            "target_path": target,
            "size": operation["size"],
            "sha256": operation["sha256"],
        }
        try:
            existing_target = backend.stat(target)
        except Exception as exc:
            raise ApplyError(f"cannot check target {target!r}: {exc}") from exc
        if existing_target is not None:
            append_journal_event(
                journal_path,
                {**base_event, "event": "refused", "reason": "target_exists"},
                backend_fingerprint=fingerprint,
            )
            raise ApplyError(f"refusing to overwrite existing target: {target!r}")
        append_journal_event(
            journal_path,
            {**base_event, "event": "started"},
            backend_fingerprint=fingerprint,
        )
        try:
            backend.copy_to_new(source, target)
        except Exception as exc:
            if _is_exclusive_create_refusal(exc):
                append_journal_event(
                    journal_path,
                    {**base_event, "event": "refused", "reason": "target_exists"},
                    backend_fingerprint=fingerprint,
                )
                raise ApplyError(
                    f"refusing to overwrite existing target: {target!r}"
                ) from exc
            append_journal_event(
                journal_path,
                {**base_event, "event": "failed", "error": str(exc)},
                backend_fingerprint=fingerprint,
            )
            raise ApplyError(f"copy failed for {source!r}: {exc}") from exc
        try:
            copied = backend.stat(target)
            digest = None if copied is None else backend.hash(target)
        except Exception as exc:
            append_journal_event(
                journal_path,
                {**base_event, "event": "failed", "error": str(exc)},
                backend_fingerprint=fingerprint,
            )
            raise ApplyError(
                f"cannot check copied output {target!r}: {exc}"
            ) from exc
        if (
            copied is None
            or copied.size != operation["size"]
            or digest != operation["sha256"]
        ):
            append_journal_event(
                journal_path,
                {
                    **base_event,
                    "event": "failed",
                    "error": "copied output does not match the plan",
                },
                backend_fingerprint=fingerprint,
            )
            raise ApplyError(
                f"copied output does not match the plan: {target!r}"
            )
        append_journal_event(
            journal_path,
            {**base_event, "event": "finished"},
            backend_fingerprint=fingerprint,
        )
        completed.append(dict(operation))
    return completed


def verify_plan(
    plan_path: str | Path,
    journal_path: str | Path,
    verify_path: str | Path,
    backend: StorageBackend,
) -> dict[str, object]:
    """Check the plan, journal, and remote outputs independently.

    Writes ``verify.json``. The plan is marked complete only when every
    required check passes.
    """
    plan = load_plan(plan_path)
    plan_id = plan["plan_id"]
    assert isinstance(plan_id, str)
    events = read_journal(journal_path)
    finished_targets = {
        event.get("target_path")
        for event in events
        if event.get("plan_id") == plan_id and event.get("event") == "finished"
    }
    job_root = f"{WRITE_AREA_DIR}/{plan['job_id']}"
    listed = {item.path: item for item in backend.list(job_root)}
    planned = {
        operation["target_path"]: operation
        for operation in plan["operations"]  # type: ignore[union-attr]
    }
    missing: list[str] = []
    mismatched: list[dict[str, object]] = []
    not_finished: list[str] = []
    for target in sorted(planned):
        operation = planned[target]
        if target not in finished_targets:
            not_finished.append(target)
        item = listed.get(target)
        if item is None:
            missing.append(target)
            continue
        digest = backend.hash(target)
        if item.size != operation["size"] or digest != operation["sha256"]:
            mismatched.append(
                {
                    "path": target,
                    "expected_size": operation["size"],
                    "actual_size": item.size,
                    "expected_sha256": operation["sha256"],
                    "actual_sha256": digest,
                }
            )
    unexpected = sorted(path for path in listed if path not in planned)
    checks = {
        "plan_hash": True,
        "journal_finished": not not_finished,
        "targets_present": not missing,
        "target_sha256": not mismatched,
        "no_unexpected_outputs": not unexpected,
    }
    ok = all(checks.values())
    report: dict[str, object] = {
        "schema_version": PIPELINE_SCHEMA_VERSION,
        "plan_id": plan_id,
        "job_id": plan["job_id"],
        "ok": ok,
        "complete": ok,
        "checks": checks,
        "counts": {
            "planned": len(planned),
            "present": len(planned) - len(missing),
            "missing": len(missing),
            "mismatched": len(mismatched),
            "not_finished": len(not_finished),
            "unexpected": len(unexpected),
        },
        "missing": missing,
        "mismatched": mismatched,
        "not_finished": sorted(not_finished),
        "unexpected": unexpected,
    }
    write_report(verify_path, report)
    return report


def _rollback_targets(
    plan: Mapping[str, object], events: list[dict[str, object]]
) -> list[str]:
    """Return plan targets that still have an owned output.

    Copy events add a target. ``finished`` and ``failed`` mark it as an owned
    output. ``refused`` retires only a started target that was never finished
    or failed, so a refused repeated apply does not discard an earlier owned
    output. ``rollback_removed`` and ``rollback_skipped_missing`` retire a
    target too, so later rollback runs do not re-target historical outputs.
    """
    plan_id = plan["plan_id"]
    planned_targets = {
        operation["target_path"]
        for operation in plan["operations"]  # type: ignore[union-attr]
    }
    targets: list[str] = []
    owned: set[str] = set()
    confirmed_owned: set[str] = set()
    for event in events:
        if event.get("plan_id") != plan_id:
            continue
        event_name = event.get("event")
        if (
            event_name not in ROLLBACK_EVENTS
            and event_name not in ROLLBACK_RETIRE_EVENTS
        ):
            continue
        target = event.get("target_path")
        if not isinstance(target, str) or target not in planned_targets:
            raise RollbackError(
                f"journal lists a target that is not in this plan: {target!r}"
            )
        if event_name == "refused":
            if target not in confirmed_owned and target in owned:
                owned.remove(target)
                targets.remove(target)
        elif event_name in ROLLBACK_RETIRE_EVENTS:
            owned.discard(target)
            confirmed_owned.discard(target)
            if target in targets:
                targets.remove(target)
        else:
            if target not in owned:
                owned.add(target)
                targets.append(target)
            if event_name in {"finished", "failed"}:
                confirmed_owned.add(target)
    return targets


def _check_backend_match(
    plan_id: str,
    events: list[dict[str, object]],
    backend: StorageBackend,
    *,
    error_type: type[PipelineError] = RollbackError,
    action: str = "rollback",
) -> str:
    """Check the supplied backend root against journal fingerprints."""
    current = backend_fingerprint(backend)
    for event in events:
        if event.get("plan_id") != plan_id:
            continue
        recorded = event.get("backend_fingerprint")
        if recorded is None:
            continue
        if not isinstance(recorded, str) or recorded != current:
            raise error_type(
                f"{action} refused: backend fingerprint does not match "
                f"the journal for plan {plan_id}"
            )
    return current


def preview_apply(
    plan_path: str | Path,
    approval_path: str | Path,
    backend: StorageBackend,
) -> dict[str, object]:
    """Check an approved plan against the backend without writing files."""
    plan = load_plan(plan_path)
    approval = load_approval(approval_path)
    check_approval(plan, approval)
    items: list[dict[str, object]] = []
    for operation in plan["operations"]:  # type: ignore[union-attr]
        source = operation["source_path"]
        target = operation["target_path"]
        status = "ready"
        try:
            info = backend.stat(source)
            if info is None:
                status = "source_missing"
            elif (
                info.size != operation["size"]
                or backend.hash(source) != operation["sha256"]
            ):
                status = "source_changed"
            elif backend.stat(target) is not None:
                status = "target_exists"
        except Exception as exc:
            raise ApplyError(f"cannot preview {source!r}: {exc}") from exc
        items.append(
            {
                "source_path": source,
                "target_path": target,
                "size": operation["size"],
                "status": status,
            }
        )
    ok = all(item["status"] == "ready" for item in items)
    return {
        "schema_version": PIPELINE_SCHEMA_VERSION,
        "plan_id": plan["plan_id"],
        "job_id": plan["job_id"],
        "dry_run": True,
        "ok": ok,
        "total_bytes": plan_total_bytes(plan),
        "items": items,
    }


def preview_rollback(
    plan_path: str | Path,
    journal_path: str | Path,
    backend: StorageBackend,
) -> dict[str, object]:
    """List outputs that rollback would remove, without deleting anything."""
    plan = load_plan(plan_path)
    plan_id = plan["plan_id"]
    assert isinstance(plan_id, str)
    events = read_journal(journal_path)
    _check_backend_match(plan_id, events, backend)
    targets = _rollback_targets(plan, events)
    items: list[dict[str, object]] = []
    for target in targets:
        try:
            exists = backend.stat(target) is not None
        except Exception as exc:
            raise RollbackError(f"cannot check output {target!r}: {exc}") from exc
        items.append({"target_path": target, "exists": exists})
    return {
        "schema_version": PIPELINE_SCHEMA_VERSION,
        "plan_id": plan["plan_id"],
        "job_id": plan["job_id"],
        "dry_run": True,
        "targets": items,
        "count": len(items),
    }


def rollback_plan(
    plan_path: str | Path,
    journal_path: str | Path,
    rollback_path: str | Path,
    backend: StorageBackend,
) -> dict[str, object]:
    """Remove only outputs that this plan's journal lists as started, finished, or failed.

    Original files are never touched: refused events are ignored, and every
    target must be a plan target inside ``_code-sorter/<job_id>/``. The
    supplied backend must match the root fingerprint in the journal. Every
    removal is journaled with fsync, and ``rollback.json`` is written. A
    delete failure stops rollback and raises ``RollbackError``.
    """
    plan = load_plan(plan_path)
    plan_id = plan["plan_id"]
    assert isinstance(plan_id, str)
    events = read_journal(journal_path)
    fingerprint = _check_backend_match(plan_id, events, backend)
    created = _rollback_targets(plan, events)

    removed: list[str] = []
    missing: list[str] = []
    failed: list[dict[str, object]] = []
    for target in created:
        try:
            existing_output = backend.stat(target)
        except Exception as exc:
            failed.append({"path": target, "error": str(exc)})
            append_journal_event(
                journal_path,
                {
                    "event": "rollback_failed",
                    "plan_id": plan_id,
                    "target_path": target,
                    "error": str(exc),
                },
                backend_fingerprint=fingerprint,
            )
            break
        if existing_output is None:
            missing.append(target)
            append_journal_event(
                journal_path,
                {
                    "event": "rollback_skipped_missing",
                    "plan_id": plan_id,
                    "target_path": target,
                },
                backend_fingerprint=fingerprint,
            )
            continue
        try:
            backend.delete_output(target)
        except Exception as exc:
            failed.append({"path": target, "error": str(exc)})
            append_journal_event(
                journal_path,
                {
                    "event": "rollback_failed",
                    "plan_id": plan_id,
                    "target_path": target,
                    "error": str(exc),
                },
                backend_fingerprint=fingerprint,
            )
            break
        try:
            still_there = backend.stat(target)
        except Exception as exc:
            failed.append({"path": target, "error": str(exc)})
            append_journal_event(
                journal_path,
                {
                    "event": "rollback_failed",
                    "plan_id": plan_id,
                    "target_path": target,
                    "error": str(exc),
                },
                backend_fingerprint=fingerprint,
            )
            break
        if still_there is not None:
            error = "output still exists after delete"
            failed.append({"path": target, "error": error})
            append_journal_event(
                journal_path,
                {
                    "event": "rollback_failed",
                    "plan_id": plan_id,
                    "target_path": target,
                    "error": error,
                },
                backend_fingerprint=fingerprint,
            )
            break
        removed.append(target)
        append_journal_event(
            journal_path,
            {
                "event": "rollback_removed",
                "plan_id": plan_id,
                "target_path": target,
            },
            backend_fingerprint=fingerprint,
        )

    ok = not failed
    report: dict[str, object] = {
        "schema_version": PIPELINE_SCHEMA_VERSION,
        "plan_id": plan_id,
        "job_id": plan["job_id"],
        "ok": ok,
        "removed": removed,
        "missing": missing,
        "failed": failed,
        "counts": {
            "planned_outputs": len(created),
            "removed": len(removed),
            "missing": len(missing),
            "failed": len(failed),
        },
    }
    write_report(rollback_path, report)
    if not ok:
        raise RollbackError(
            f"rollback failed for {len(failed)} output(s); see {rollback_path}"
        )
    return report
