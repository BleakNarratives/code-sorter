"""sorter.ingestor -- incremental rclone wrapper for the code-sorter pipeline."""
from __future__ import annotations

import fnmatch
import re
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

DEFAULT_BATCH_SIZE = 25

DEFAULT_EXCLUDE_PATTERNS = (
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
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return result.stdout


def list_remote(remote: str, runner: RunnerType = default_runner) -> list[RemoteEntry]:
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


def is_excluded(path: str, patterns: tuple[str, ...] = DEFAULT_EXCLUDE_PATTERNS) -> bool:
    top_dir = path.split("/", 1)[0]
    for pattern in patterns:
        if pattern.endswith("/**"):
            dir_glob = pattern[: -len("/**")]
            if "/" in path and fnmatch.fnmatch(top_dir, dir_glob):
                return True
        elif fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(Path(path).name, pattern):
            return True
    return False


def already_pulled(entry: RemoteEntry, hopper_dir: Path) -> bool:
    local_path = hopper_dir / entry.path
    return local_path.is_file() and local_path.stat().st_size == entry.size


def plan_batch(
    entries: list[RemoteEntry],
    hopper_dir: Path,
    batch_size: int = DEFAULT_BATCH_SIZE,
    patterns: tuple[str, ...] = DEFAULT_EXCLUDE_PATTERNS,
) -> list[IngestPlanItem]:
    plan: list[IngestPlanItem] = []
    taken = 0
    for entry in sorted(entries, key=lambda e: e.path):
        if entry.is_dir:
            continue
        if is_excluded(entry.path, patterns):
            plan.append(IngestPlanItem(entry.path, entry.size, "skip_excluded"))
        elif already_pulled(entry, hopper_dir):
            plan.append(IngestPlanItem(entry.path, entry.size, "skip_existing"))
        elif taken < batch_size:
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
) -> list[tuple[str, bool]]:
    results: list[tuple[str, bool]] = []
    for item in plan:
        if item.reason != "new":
            continue
        dest = hopper_dir / item.remote_path
        if dry_run:
            results.append((item.remote_path, False))
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        runner(["rclone", "copyto", f"{remote}/{item.remote_path}", str(dest)])
        results.append((item.remote_path, True))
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
