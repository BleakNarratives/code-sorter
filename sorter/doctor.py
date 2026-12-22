"""sorter.doctor -- read-only preflight checks for a Windows or Linux host.

Checks Python, SQLite FTS5, UTF-8 handling, the working directory, free disk
space, rclone availability, and (on Windows) long-path support. The doctor
does not contact any remote and does not change repository files.
"""
from __future__ import annotations

import locale
import os
import platform
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    ok: bool
    required: bool
    detail: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _check_python() -> DoctorCheck:
    version = sys.version_info
    ok = version >= (3, 10)
    detail = f"{version.major}.{version.minor}.{version.micro} (need 3.10+)"
    return DoctorCheck("python", ok, True, detail)


def _check_fts5() -> DoctorCheck:
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE VIRTUAL TABLE probe USING fts5("
            "source, tokenize='unicode61 remove_diacritics 2')"
        )
        conn.execute("INSERT INTO probe(source) VALUES ('run_ring')")
        conn.execute("SELECT source FROM probe WHERE probe MATCH 'run_ring'").fetchall()
        return DoctorCheck("sqlite_fts5", True, True, f"sqlite {sqlite3.sqlite_version}")
    except sqlite3.Error as exc:
        return DoctorCheck("sqlite_fts5", False, True, f"FTS5 unavailable: {exc}")
    finally:
        if conn is not None:
            conn.close()


def _check_filesystem_text() -> DoctorCheck:
    encoding = sys.getfilesystemencoding() or "unknown"
    preferred = locale.getpreferredencoding(False) or "unknown"
    try:
        sample = "caf\u00e9-\u65e5\u672c"
        sample.encode(encoding)
        sample.encode("utf-8")
        ok = True
        detail = f"filesystem={encoding}, preferred={preferred}, explicit IO uses utf-8"
    except (UnicodeEncodeError, LookupError) as exc:
        ok = False
        detail = f"cannot encode non-ASCII path text: {exc}"
    return DoctorCheck("filesystem_encoding", ok, True, detail)


def _check_workdir(root: Path) -> DoctorCheck:
    try:
        if not root.is_dir():
            return DoctorCheck("workdir", False, True, f"not a directory: {root}")
        with tempfile.NamedTemporaryFile(
            dir=str(root), prefix=".sorter-doctor-", delete=True
        ) as handle:
            handle.write(b"ok")
            handle.flush()
        return DoctorCheck("workdir", True, True, f"writable: {root.resolve()}")
    except OSError as exc:
        return DoctorCheck("workdir", False, True, f"not writable: {exc}")


def _check_disk_free(root: Path, min_free_mb: int) -> DoctorCheck:
    try:
        free = shutil.disk_usage(root).free
    except OSError as exc:
        return DoctorCheck("disk_free", False, True, f"cannot read disk usage: {exc}")
    need = max(0, min_free_mb) * 1024 * 1024
    ok = free >= need
    detail = f"{free} bytes free; minimum {need} bytes"
    return DoctorCheck("disk_free", ok, True, detail)


def _check_rclone(require_rclone: bool) -> DoctorCheck:
    found = shutil.which("rclone")
    if found:
        return DoctorCheck("rclone", True, require_rclone, f"found: {found}")
    return DoctorCheck(
        "rclone",
        False,
        require_rclone,
        "not found on PATH" + ("" if require_rclone else " (needed only for Drive steps)"),
    )


def _check_windows_long_paths() -> DoctorCheck:
    if os.name != "nt":
        return DoctorCheck("windows_long_paths", True, False, "not Windows")
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\FileSystem",
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "LongPathsEnabled")
        enabled = str(value).strip() in {"1", "true", "True"}
        return DoctorCheck(
            "windows_long_paths",
            enabled,
            False,
            "LongPathsEnabled is on"
            if enabled
            else "LongPathsEnabled is off; sorter rejects paths over 240 characters",
        )
    except (ImportError, OSError) as exc:
        return DoctorCheck(
            "windows_long_paths",
            False,
            False,
            f"cannot read LongPathsEnabled: {exc}; sorter rejects paths over 240 characters",
        )


def _check_platform() -> DoctorCheck:
    detail = f"{platform.system()} {platform.release()} ({platform.machine()})"
    return DoctorCheck("platform", True, False, detail)


def run_doctor(
    root: str | Path = ".",
    *,
    require_rclone: bool = False,
    min_free_mb: int = 50,
) -> list[DoctorCheck]:
    """Run all preflight checks and return them in a stable order."""
    path = Path(root)
    return [
        _check_python(),
        _check_fts5(),
        _check_filesystem_text(),
        _check_workdir(path),
        _check_disk_free(path, min_free_mb),
        _check_rclone(require_rclone),
        _check_windows_long_paths(),
        _check_platform(),
    ]


def doctor_failed(checks: list[DoctorCheck]) -> bool:
    """Return True when any required check failed."""
    return any(check.required and not check.ok for check in checks)


def status_label(check: DoctorCheck) -> str:
    if check.ok:
        return "PASS"
    if check.required:
        return "FAIL"
    return "WARN"
