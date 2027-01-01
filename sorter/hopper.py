"""sorter.hopper -- content-verified manifest for downloaded remote files.

The manifest is an append-only JSONL file. Each line records one complete,
verified local file: remote name, relative path, size, and SHA-256. Writes are
flushed and fsynced after each completed download so an interrupted job can
resume without trusting an unrecorded or partial file.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_MANIFEST_SUFFIX = ".hopper.jsonl"
HASH_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class HopperRecord:
    remote: str
    path: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def sha256_file(path: str | Path, chunk_size: int = HASH_CHUNK_SIZE) -> str:
    """Return the SHA-256 hex digest of a file without loading it into RAM."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _is_complete_hopper_line(raw: bytes) -> bool:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    try:
        record = HopperRecord(
            remote=str(data["remote"]),
            path=str(data["path"]),
            size=int(data["size"]),
            sha256=str(data["sha256"]),
        )
    except (KeyError, TypeError, ValueError):
        return False
    return len(record.sha256) == 64


def _repair_unterminated_tail(path: Path) -> None:
    """Terminate a complete final line or truncate an ignored partial tail."""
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
        if _is_complete_hopper_line(tail):
            handle.seek(0, os.SEEK_END)
            handle.write(b"\n")
        else:
            handle.truncate(last_newline + 1 if last_newline >= 0 else 0)
        handle.flush()
        os.fsync(handle.fileno())


def append_hopper_record(manifest_path: str | Path, record: HopperRecord) -> None:
    """Repair an unterminated tail, then append one record and fsync it."""
    path = Path(manifest_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _repair_unterminated_tail(path)
    line = json.dumps(record.to_dict(), sort_keys=True, ensure_ascii=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_hopper_manifest(manifest_path: str | Path) -> dict[str, HopperRecord]:
    """Read verified records keyed by remote path.

    A missing manifest is an empty manifest. A malformed final line without a
    trailing newline is ignored as an interrupted append. Any other malformed
    line raises ``ValueError`` because silent manifest damage is unsafe.
    """
    path = Path(manifest_path)
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    lines = text.splitlines()
    complete_final_line = text.endswith("\n")
    records: dict[str, HopperRecord] = {}
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            is_partial_tail = index == len(lines) - 1 and not complete_final_line
            if is_partial_tail:
                break
            raise ValueError(f"malformed hopper manifest line {index + 1}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"hopper manifest line {index + 1} is not an object")
        try:
            record = HopperRecord(
                remote=str(data["remote"]),
                path=str(data["path"]),
                size=int(data["size"]),
                sha256=str(data["sha256"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"hopper manifest line {index + 1} is missing required fields: {exc}"
            ) from exc
        if len(record.sha256) != 64:
            raise ValueError(f"hopper manifest line {index + 1} has an invalid sha256")
        records[record.path] = record
    return records


def default_manifest_path(hopper_dir: str | Path) -> Path:
    """Return the default manifest path beside, not inside, the hopper."""
    hopper = Path(hopper_dir)
    return hopper.with_name(hopper.name + DEFAULT_MANIFEST_SUFFIX)


def verify_local_record(
    hopper_dir: str | Path, record: HopperRecord
) -> tuple[bool, str]:
    """Check that a manifest record matches the current local file."""
    local_path = Path(hopper_dir) / Path(*record.path.split("/"))
    if not local_path.is_file():
        return False, "local file is missing"
    actual_size = local_path.stat().st_size
    if actual_size != record.size:
        return False, f"size changed: manifest={record.size} local={actual_size}"
    actual_hash = sha256_file(local_path)
    if actual_hash != record.sha256:
        return False, "sha256 changed"
    return True, "ok"
