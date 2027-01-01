"""sorter.ingestor -- guarded rclone wrapper for the code-sorter pipeline.

Downloads are staged to a temporary file, checked for the listed byte size,
moved into place atomically, and optionally recorded with SHA-256 in a hopper
manifest. The default mode is dry-run. Remote writes are not implemented.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from sorter.hopper import (
    HopperRecord,
    append_hopper_record,
    sha256_file,
    verify_local_record,
)
from sorter.safe_paths import (
    UnsafePathError,
    conflicting_paths,
    safe_hopper_path,
    validate_remote_path,
)

DEFAULT_BATCH_SIZE = 25
WRITE_AREA_DIR = "_code-sorter"

DEFAULT_EXCLUDE_PATTERNS = (
    "_code-sorter/**",
    ".git/**",
    "node_modules/**",
    "__pycache__/**",
    "*.whl",
    "dist/**",
    "build/**",
    ".env*",
    "*vault.json*",
    "*.key",
    "Adala/**",
    "ScholarScout*/**",
)

RunnerType = Callable[[list[str]], str]


class IngestError(ValueError):
    """Raised when a download cannot be verified safely."""


@dataclass(frozen=True)
class RemoteEntry:
    path: str
    size: int
    is_dir: bool = False


@dataclass(frozen=True)
class IngestPlanItem:
    remote_path: str
    size: int
    reason: str


def default_runner(cmd: list[str]) -> str:
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() or str(exc)
        raise IngestError(f"rclone failed: {detail}") from exc
    return result.stdout


def list_remote(remote: str, runner: RunnerType = default_runner) -> list[RemoteEntry]:
    if is_in_write_area(remote):
        raise IngestError(
            f"refusing to use the {WRITE_AREA_DIR!r} write area as a source: {remote!r}"
        )
    raw = runner(["rclone", "lsjson", "--recursive", remote])
    entries: list[RemoteEntry] = []
    for item in json.loads(raw):
        entries.append(
            RemoteEntry(
                path=item["Path"],
                size=item.get("Size", 0),
                is_dir=item.get("IsDir", False),
            )
        )
    return entries


def _matches_excluded_dir(folded_path: str, dir_glob: str) -> bool:
    """Return True when an ancestor directory matches ``dir_glob`` at any depth."""
    directories = folded_path.split("/")[:-1]
    if "/" in dir_glob:
        return any(
            fnmatch.fnmatchcase("/".join(directories[: index + 1]), dir_glob)
            for index in range(len(directories))
        )
    return any(fnmatch.fnmatchcase(name, dir_glob) for name in directories)


def is_in_write_area(path: str) -> bool:
    """Return True when a remote path or remote root is inside ``_code-sorter``."""
    folded = path.replace("\\", "/").casefold()
    if ":" in folded:
        folded = folded.split(":", 1)[1]
    return WRITE_AREA_DIR.casefold() in [
        part for part in folded.split("/") if part
    ]


def is_excluded(path: str, patterns: tuple[str, ...] = DEFAULT_EXCLUDE_PATTERNS) -> bool:
    folded_path = path.casefold()
    basename = folded_path.rsplit("/", 1)[-1]
    for pattern in patterns:
        folded_pattern = pattern.casefold()
        if folded_pattern.endswith("/**"):
            dir_glob = folded_pattern[: -len("/**")]
            if _matches_excluded_dir(folded_path, dir_glob):
                return True
        elif fnmatch.fnmatchcase(folded_path, folded_pattern) or fnmatch.fnmatchcase(
            basename, folded_pattern
        ):
            return True
    return False


def already_pulled(entry: RemoteEntry, hopper_dir: Path) -> bool:
    """Legacy size-only check. New workflows should pass a verified manifest."""
    try:
        local_path = safe_hopper_path(hopper_dir, entry.path)
    except UnsafePathError:
        return False
    return local_path.is_file() and local_path.stat().st_size == entry.size


def _existing_reason(
    entry: RemoteEntry,
    hopper_dir: Path,
    verified: Mapping[str, HopperRecord],
) -> str | None:
    """Return a skip/verify reason when a local file already exists."""
    try:
        local_path = safe_hopper_path(hopper_dir, entry.path)
    except UnsafePathError:
        return None
    if not local_path.is_file():
        return None
    record = verified.get(entry.path)
    if record is None or record.size != entry.size:
        return "needs_verify"
    ok, _detail = verify_local_record(hopper_dir, record)
    if ok:
        return "skip_existing"
    return "needs_verify"


def plan_batch(
    entries: list[RemoteEntry],
    hopper_dir: Path,
    batch_size: int = DEFAULT_BATCH_SIZE,
    patterns: tuple[str, ...] = DEFAULT_EXCLUDE_PATTERNS,
    *,
    verified: Mapping[str, HopperRecord] | None = None,
) -> list[IngestPlanItem]:
    """Plan one batch of new downloads without touching files.

    ``verified`` enables strict mode with records from a hopper manifest.
    Existing files without a matching record become ``needs_verify``. If
    ``verified`` is omitted, the legacy size-only ``skip_existing`` rule is
    kept for API compatibility.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    candidate_paths = [
        entry.path
        for entry in entries
        if not entry.is_dir
        and not is_in_write_area(entry.path)
        and not is_excluded(entry.path, patterns)
    ]
    conflicts = conflicting_paths(candidate_paths)

    plan: list[IngestPlanItem] = []
    taken = 0
    for entry in sorted(entries, key=lambda e: e.path):
        if entry.is_dir:
            continue
        if is_in_write_area(entry.path):
            plan.append(
                IngestPlanItem(entry.path, entry.size, "reject_write_area")
            )
            continue
        if is_excluded(entry.path, patterns):
            plan.append(IngestPlanItem(entry.path, entry.size, "skip_excluded"))
            continue
        problems = validate_remote_path(entry.path)
        if problems:
            plan.append(IngestPlanItem(entry.path, entry.size, "reject_unsafe_path"))
            continue
        if entry.path in conflicts:
            plan.append(IngestPlanItem(entry.path, entry.size, "reject_path_conflict"))
            continue

        if verified is None:
            if already_pulled(entry, hopper_dir):
                plan.append(IngestPlanItem(entry.path, entry.size, "skip_existing"))
                continue
        else:
            existing = _existing_reason(entry, hopper_dir, verified)
            if existing is not None:
                plan.append(IngestPlanItem(entry.path, entry.size, existing))
                continue

        if taken < batch_size:
            plan.append(IngestPlanItem(entry.path, entry.size, "new"))
            taken += 1
        else:
            plan.append(IngestPlanItem(entry.path, entry.size, "deferred_batch_full"))
    return plan


def execute_batch(
    remote: str,
    plan: list[IngestPlanItem],
    hopper_dir: Path,
    dry_run: bool = True,
    runner: RunnerType = default_runner,
    manifest_path: str | Path | None = None,
) -> list[tuple[str, bool]]:
    """Download the items marked ``new``.

    Each file is copied to a temporary file in the destination folder. The
    size must match the planned size before the file is renamed into place.
    With ``manifest_path``, the verified SHA-256 is appended after the rename.
    The function refuses to overwrite an existing destination.
    """
    if is_in_write_area(remote):
        raise IngestError(
            f"refusing to use the {WRITE_AREA_DIR!r} write area as a source: {remote!r}"
        )
    results: list[tuple[str, bool]] = []
    for item in plan:
        if item.reason != "new":
            continue
        if is_in_write_area(item.remote_path):
            raise IngestError(
                f"refusing to read from the {WRITE_AREA_DIR!r} write area: "
                f"{item.remote_path!r}"
            )
        if dry_run:
            results.append((item.remote_path, False))
            continue

        dest = safe_hopper_path(hopper_dir, item.remote_path)
        if dest.exists() or dest.is_symlink():
            raise IngestError(f"refusing to overwrite existing destination: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)

        fd, temp_name = tempfile.mkstemp(
            prefix=".sorter-part-", suffix=".tmp", dir=str(dest.parent)
        )
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            temp_path.unlink()
            try:
                runner(
                    [
                        "rclone",
                        "copyto",
                        f"{remote}/{item.remote_path}",
                        str(temp_path),
                    ]
                )
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or "").strip() or str(exc)
                raise IngestError(
                    f"rclone copyto failed for {item.remote_path!r}: {detail}"
                ) from exc
            except OSError as exc:
                raise IngestError(
                    f"cannot run rclone for {item.remote_path!r}: {exc}"
                ) from exc

            if not temp_path.is_file():
                raise IngestError(
                    f"rclone reported success but wrote no file: {item.remote_path!r}"
                )
            actual_size = temp_path.stat().st_size
            if actual_size != item.size:
                raise IngestError(
                    f"size mismatch for {item.remote_path!r}: "
                    f"expected {item.size}, got {actual_size}"
                )
            digest = sha256_file(temp_path) if manifest_path is not None else None
            if dest.exists() or dest.is_symlink():
                raise IngestError(
                    f"refusing to overwrite existing destination: {dest}"
                )
            try:
                if hasattr(os, "link"):
                    os.link(temp_path, dest)
                else:
                    fd = os.open(
                        dest,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600,
                    )
                    try:
                        with os.fdopen(fd, "wb") as dst, open(temp_path, "rb") as src:
                            while chunk := src.read(1024 * 1024):
                                dst.write(chunk)
                    except BaseException:
                        try:
                            dest.unlink()
                        except OSError:
                            pass
                        raise
            except FileExistsError as exc:
                raise IngestError(
                    f"refusing to overwrite existing destination: {dest}"
                ) from exc
            except OSError as exc:
                raise IngestError(
                    f"cannot publish downloaded file atomically: {dest}: {exc}"
                ) from exc
            if manifest_path is not None and digest is not None:
                append_hopper_record(
                    manifest_path,
                    HopperRecord(
                        remote=remote,
                        path=item.remote_path,
                        size=item.size,
                        sha256=digest,
                    ),
                )
            results.append((item.remote_path, True))
        finally:
            temp_path.unlink(missing_ok=True)
    return results


_REPO_URL_RE = re.compile(
    r"(?:git\s+clone\s+\S+|https?://(?:www\.)?(?:github|gitlab|bitbucket|codeberg)\.com/[^\s]+)",
    re.IGNORECASE,
)
_TRAILING_JUNK = ">}`\"\x27\x29\x5d.,;"


def extract_repo_origins(text: str, fallback_name: str | None = None) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _REPO_URL_RE.findall(text):
        cleaned = re.sub(r"</[a-zA-Z0-9_-]*>?$", "", match).rstrip(_TRAILING_JUNK + "<")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)
    if not found and fallback_name:
        found.append(f"dir:{fallback_name.strip()}")
    return found
