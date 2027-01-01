"""sorter.safe_paths -- portable path checks for downloaded remote files.

Remote file names can contain characters or patterns that Linux accepts but
Windows rejects. This module checks remote paths before anything is written
to a local hopper. It also detects case, Unicode, and file-vs-directory
conflicts that can silently overwrite files on a case-insensitive filesystem.
"""
from __future__ import annotations

import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Iterable

MAX_COMPONENT_LENGTH = 255
DEFAULT_MAX_PATH_LENGTH = 240

WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{number}" for number in range(1, 10)}
    | {f"LPT{number}" for number in range(1, 10)}
)
WINDOWS_INVALID_CHARS = frozenset('<>:"|?*')


class UnsafePathError(ValueError):
    """Raised when a remote path cannot be mapped safely into a hopper."""


def validate_remote_path(
    path: str, *, max_path_length: int = DEFAULT_MAX_PATH_LENGTH
) -> list[str]:
    """Return a list of portable-path problems for one relative remote path.

    An empty list means the path is safe to join under a hopper directory on
    Linux and Windows. The check is deliberately conservative: it rejects any
    name Windows cannot store instead of silently renaming it.
    """
    if not isinstance(path, str) or not path:
        return ["path is empty"]

    problems: list[str] = []
    try:
        path_units = len(path.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        problems.append("path contains invalid Unicode")
        path_units = 0
    if path_units > max_path_length:
        problems.append(
            f"path is {path_units} UTF-16 code units; limit is {max_path_length}"
        )
    if path.startswith("/"):
        problems.append("path must be relative, not absolute")
    if "\\" in path:
        problems.append("path contains a backslash")
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        problems.append("path contains a control character")

    parts = path.split("/")
    for part in parts:
        if part in {"", ".", ".."}:
            problems.append(f"path contains an unsafe component: {part!r}")
            continue
        if any(char in WINDOWS_INVALID_CHARS for char in part):
            problems.append(f"component contains a Windows-invalid character: {part!r}")
        if part.endswith((" ", ".")):
            problems.append(f"component ends with a space or dot: {part!r}")
        try:
            component_units = len(part.encode("utf-16-le")) // 2
        except UnicodeEncodeError:
            component_units = 0
        if component_units > MAX_COMPONENT_LENGTH:
            problems.append(f"component is longer than {MAX_COMPONENT_LENGTH} characters: {part!r}")
        stem = part.rstrip(" .").split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED_NAMES:
            problems.append(f"component uses a Windows reserved name: {part!r}")

    # Remove duplicates while keeping first-seen order.
    return list(dict.fromkeys(problems))


def path_key(path: str) -> str:
    """Return a conservative comparison key for case-insensitive filesystems."""
    normalized = unicodedata.normalize("NFC", path.replace("\\", "/")).casefold()
    return "/".join(part for part in normalized.split("/") if part not in {"", "."})


def find_path_conflicts(paths: Iterable[str]) -> dict[str, list[str]]:
    """Return groups of paths that collide on a case-insensitive filesystem.

    Collisions include case-only differences, Unicode normalization
    differences, and a file that shares its name with a directory prefix of
    another path (for example ``a`` and ``a/b``).
    """
    unique = sorted(set(paths))
    conflicts: dict[str, list[str]] = {}

    by_key: dict[str, list[str]] = defaultdict(list)
    for path in unique:
        by_key[path_key(path)].append(path)
    for key, group in by_key.items():
        if len(group) > 1:
            conflicts[key] = group

    # Map each normalized key to ALL original paths (not just one)
    # so case-variant prefix conflicts (e.g. a/b vs A/b) are detected.
    exact_by_key: dict[str, list[str]] = defaultdict(list)
    for path in unique:
        exact_by_key[path_key(path)].append(path)

    for path in unique:
        parts = path_key(path).split("/")
        for index in range(1, len(parts)):
            ancestor_key = "/".join(parts[:index])
            ancestor_paths = exact_by_key.get(ancestor_key, [])
            for ancestor_path in ancestor_paths:
                if ancestor_path != path:
                    label = f"prefix:{ancestor_key}"
                    conflicts.setdefault(label, sorted({ancestor_path, path}))

    return {key: conflicts[key] for key in sorted(conflicts)}


def conflicting_paths(paths: Iterable[str]) -> set[str]:
    """Return every path that belongs to at least one conflict group."""
    result: set[str] = set()
    for group in find_path_conflicts(paths).values():
        result.update(group)
    return result


def safe_hopper_path(hopper_dir: str | Path, remote_path: str) -> Path:
    """Map a remote path under ``hopper_dir`` or raise ``UnsafePathError``.

    The returned path is checked for lexical traversal, symlink components,
    and containment inside the resolved hopper directory. Parent directories
    are not created here.
    """
    problems = validate_remote_path(remote_path)
    if problems:
        raise UnsafePathError(
            f"unsafe remote path {remote_path!r}: " + "; ".join(problems)
        )

    root = Path(hopper_dir).resolve()
    parts = remote_path.split("/")
    current = root
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise UnsafePathError(
                f"unsafe remote path {remote_path!r}: parent is a symlink"
            )
    candidate = current / parts[-1]
    if candidate.is_symlink():
        raise UnsafePathError(
            f"unsafe remote path {remote_path!r}: destination is a symlink"
        )
    resolved = candidate.resolve()
    if resolved == root or root not in resolved.parents:
        raise UnsafePathError(
            f"unsafe remote path {remote_path!r}: escapes hopper directory"
        )
    return candidate
