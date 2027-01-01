"""sorter.catalog -- local repository boundary, license, and attribution scan.

Scans a hopper for repository markers, records provenance and detected license
files, and writes ``catalog.json`` plus a human-readable ``ATTRIBUTION.md``.
This is a local heuristic inventory, not legal advice. Originals are never
modified.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

from sorter.ingestor import extract_repo_origins

CATALOG_SCHEMA_VERSION = 1
CATALOG_FILENAME = "catalog.json"
ATTRIBUTION_FILENAME = "ATTRIBUTION.md"

REPO_MARKERS = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "Gemfile",
    "composer.json",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "mix.exs",
    "pubspec.yaml",
)
README_NAMES = ("README.md", "README.rst", "README.txt", "README")
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
    }
)
LICENSE_PREFIXES = ("LICENSE", "LICENCE", "COPYING", "COPYRIGHT")
_SOURCE_TEXT_LIMIT = 256 * 1024


@dataclass(frozen=True)
class RepoInfo:
    name: str
    path: str
    origin: str | None
    origin_source: str
    license: str
    license_file: str | None
    manifests: tuple[str, ...]
    file_count: int
    byte_count: int

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class SourceCatalog:
    repos: tuple[RepoInfo, ...]
    unassigned_files: tuple[str, ...]
    unassigned_bytes: int

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": CATALOG_SCHEMA_VERSION,
            "repos": [repo.to_dict() for repo in self.repos],
            "unassigned": {
                "count": len(self.unassigned_files),
                "bytes": self.unassigned_bytes,
                "files": list(self.unassigned_files),
            },
        }


def _read_text(path: Path, limit: int = _SOURCE_TEXT_LIMIT) -> str:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(limit)
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace")


def _relative_posix(path: Path, root: Path) -> str:
    rel = path.relative_to(root).as_posix()
    return rel if rel else "."


def _readme_file(directory: Path) -> Path | None:
    try:
        names = {entry.name: entry for entry in directory.iterdir() if entry.is_file()}
    except OSError:
        return None
    for candidate in README_NAMES:
        if candidate in names:
            return names[candidate]
    for lower_name, path in sorted(names.items()):
        if lower_name.lower() == "readme" or lower_name.lower().startswith("readme."):
            return path
    return None


def _has_repo_marker(directory: Path, filenames: set[str]) -> bool:
    if ".git" in filenames or (directory / ".git").exists():
        return True
    if any(marker in filenames for marker in REPO_MARKERS):
        return True
    readme = _readme_file(directory)
    if readme is not None:
        text = _read_text(readme)
        if extract_repo_origins(text):
            return True
    return False


def _git_origin(directory: Path) -> str | None:
    config = directory / ".git" / "config"
    if not config.is_file():
        return None
    text = _read_text(config)
    section = ""
    remotes: list[tuple[str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        match = re.match(r'^\[remote\s+"([^"]+)"\]$', line, re.IGNORECASE)
        if match:
            section = match.group(1)
            continue
        if line.startswith("[") and not line.lower().startswith("[remote"):
            section = ""
            continue
        if section and line.lower().startswith("url"):
            match = re.match(r"^url\s*=\s*(.+)$", line, re.IGNORECASE)
            if match:
                remotes.append((section, match.group(1).strip()))
    for name, url in remotes:
        if name.lower() == "origin":
            return url
    return remotes[0][1] if remotes else None


def _readme_origin(directory: Path) -> str | None:
    readme = _readme_file(directory)
    if readme is None:
        return None
    origins = extract_repo_origins(_read_text(readme))
    if not origins:
        return None
    origin = origins[0]
    if origin.lower().startswith("git clone "):
        origin = origin.split(None, 2)[-1]
    return origin


def _detect_license_text(text: str) -> str:
    upper = re.sub(r"\s+", " ", text.upper())
    if "MIT LICENSE" in upper or "PERMISSION IS HEREBY GRANTED, FREE OF CHARGE" in upper:
        return "MIT"
    if "APACHE LICENSE" in upper and "VERSION 2.0" in upper:
        return "Apache-2.0"
    if "GNU AFFERO GENERAL PUBLIC LICENSE" in upper:
        return "AGPL-3.0" if "VERSION 3" in upper else "NOASSERTION"
    if "GNU LESSER GENERAL PUBLIC LICENSE" in upper:
        if "VERSION 3" in upper:
            return "LGPL-3.0"
        if "VERSION 2.1" in upper:
            return "LGPL-2.1"
        return "NOASSERTION"
    if "GNU GENERAL PUBLIC LICENSE" in upper:
        if "VERSION 3" in upper:
            return "GPL-3.0"
        if "VERSION 2" in upper:
            return "GPL-2.0"
        return "NOASSERTION"
    if "MOZILLA PUBLIC LICENSE" in upper and "VERSION 2.0" in upper:
        return "MPL-2.0"
    if "REDISTRIBUTION AND USE IN SOURCE AND BINARY FORMS" in upper:
        return "BSD-style"
    if "THIS IS FREE AND UNENCUMBERED SOFTWARE RELEASED INTO THE PUBLIC DOMAIN" in upper:
        return "Unlicense"
    if "CC0 1.0 UNIVERSAL" in upper:
        return "CC0-1.0"
    return "NOASSERTION"


def _license_from_manifest(directory: Path) -> tuple[str, str] | None:
    package_json = directory / "package.json"
    if package_json.is_file():
        try:
            data = json.loads(_read_text(package_json))
            value = data.get("license") if isinstance(data, dict) else None
            if isinstance(value, dict):
                value = value.get("type")
            if isinstance(value, str) and value.strip():
                return value.strip(), "package.json"
        except json.JSONDecodeError:
            pass
    for name, key in (("pyproject.toml", "project"), ("Cargo.toml", "package")):
        manifest = directory / name
        if not manifest.is_file():
            continue
        text = _read_text(manifest)
        match = re.search(r"(?im)^\s*license\s*=\s*[\"']([^\"']+)[\"']", text)
        if match:
            return match.group(1).strip(), name
    return None


def _detect_license(directory: Path) -> tuple[str, str | None]:
    try:
        candidates = sorted(
            (
                entry
                for entry in directory.iterdir()
                if entry.is_file()
                and entry.name.upper().startswith(LICENSE_PREFIXES)
            ),
            key=lambda entry: entry.name,
        )
    except OSError:
        candidates = []
    for candidate in candidates:
        detected = _detect_license_text(_read_text(candidate))
        if detected != "NOASSERTION":
            return detected, candidate.name
    from_manifest = _license_from_manifest(directory)
    if from_manifest is not None:
        return from_manifest
    if candidates:
        return "NOASSERTION", candidates[0].name
    return "NOASSERTION", None


def _walk(root: Path) -> tuple[list[Path], list[Path]]:
    repo_roots: list[Path] = []
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIP_DIRS and not (base / name).is_symlink()
        )
        visible_names = {name for name in filenames if name != ".git"}
        if _has_repo_marker(base, visible_names):
            repo_roots.append(base)
        for name in sorted(filenames):
            path = base / name
            if name == ".git" or path.is_symlink() or not path.is_file():
                continue
            files.append(path)
    repo_roots.sort(key=lambda path: (len(path.parts), path.as_posix()))
    files.sort(key=lambda path: path.relative_to(root).as_posix())
    return repo_roots, files


def _owner_repo(path: Path, repo_roots: Iterable[Path]) -> Path | None:
    best: Path | None = None
    for candidate in repo_roots:
        if path == candidate or candidate in path.parents:
            if best is None or len(candidate.parts) > len(best.parts):
                best = candidate
    return best


def build_catalog(root: str | Path) -> SourceCatalog:
    """Scan a local hopper and return repository and attribution metadata."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"catalog root is not a directory: {root}")
    repo_roots, files = _walk(root_path)

    stats: dict[Path, list[int]] = {repo: [0, 0] for repo in repo_roots}
    unassigned: list[str] = []
    unassigned_bytes = 0
    for path in files:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        owner = _owner_repo(path, repo_roots)
        if owner is None:
            unassigned.append(path.relative_to(root_path).as_posix())
            unassigned_bytes += size
        else:
            stats[owner][0] += 1
            stats[owner][1] += size

    repos: list[RepoInfo] = []
    for directory in repo_roots:
        rel = _relative_posix(directory, root_path)
        git_origin = _git_origin(directory)
        if git_origin:
            origin, origin_source = git_origin, "git_config"
        else:
            readme_origin = _readme_origin(directory)
            origin, origin_source = (
                (readme_origin, "readme") if readme_origin else (None, "none")
            )
        license_name, license_file = _detect_license(directory)
        try:
            visible = {entry.name for entry in directory.iterdir() if entry.is_file()}
        except OSError:
            visible = set()
        manifests = tuple(marker for marker in REPO_MARKERS if marker in visible)
        file_count, byte_count = stats[directory]
        repos.append(
            RepoInfo(
                name=rel,
                path=rel,
                origin=origin,
                origin_source=origin_source,
                license=license_name,
                license_file=license_file,
                manifests=manifests,
                file_count=file_count,
                byte_count=byte_count,
            )
        )

    repos.sort(key=lambda repo: repo.path)
    return SourceCatalog(
        repos=tuple(repos),
        unassigned_files=tuple(sorted(unassigned)),
        unassigned_bytes=unassigned_bytes,
    )


def _code_span(text: str) -> str:
    fence = "``" if "`" in text else "`"
    padding = " " if "`" in text else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def format_attribution(catalog: SourceCatalog) -> str:
    """Build a human-readable attribution report from a source catalog."""
    lines = [
        "# Source Attribution",
        "",
        "Generated by `sorter catalog` from local files. This is a heuristic",
        "inventory, not legal advice. Check each license before redistribution.",
        "",
    ]
    if not catalog.repos:
        lines.extend(["No repository markers were found.", ""])
    for repo in catalog.repos:
        title = "(hopper root)" if repo.path == "." else repo.name
        lines.append(f"## {title}")
        lines.append("")
        lines.append(f"- Local path: {_code_span(repo.path)}")
        lines.append(f"- Origin: {repo.origin or 'not recorded'}")
        lines.append(
            f"- License: {repo.license}"
            + (f" ({_code_span(repo.license_file)})" if repo.license_file else "")
        )
        lines.append(f"- Files: {repo.file_count} ({repo.byte_count} bytes)")
        if repo.manifests:
            lines.append(
                "- Manifest files: "
                + ", ".join(_code_span(item) for item in repo.manifests)
            )
        else:
            lines.append("- Manifest files: none")
        lines.append("")
    lines.append("## Unassigned files")
    lines.append("")
    lines.append(
        f"{len(catalog.unassigned_files)} files ({catalog.unassigned_bytes} bytes) "
        "are not inside a detected repository. The full list is in catalog.json."
    )
    lines.append("")
    return "\n".join(lines)


def write_catalog(
    catalog: SourceCatalog, out_dir: str | Path, *, dry_run: bool = False
) -> list[Path]:
    """Write catalog.json and ATTRIBUTION.md under ``out_dir``."""
    if dry_run:
        return []
    out = Path(out_dir)
    if out.exists() and not out.is_dir():
        raise ValueError(f"output path is not a directory: {out}")
    if out.is_dir() and any(out.iterdir()):
        raise ValueError(f"output directory is not empty: {out}")
    out.mkdir(parents=True, exist_ok=True)

    catalog_path = out / CATALOG_FILENAME
    attribution_path = out / ATTRIBUTION_FILENAME
    contents = {
        catalog_path: json.dumps(
            catalog.to_dict(), indent=2, sort_keys=True, ensure_ascii=False
        )
        + "\n",
        attribution_path: format_attribution(catalog),
    }
    temp_paths: list[tuple[Path, Path]] = []
    try:
        for target, text in contents.items():
            temp = out / f".{target.name}.tmp"
            temp.write_text(text, encoding="utf-8")
            temp_paths.append((temp, target))
        for temp, target in temp_paths:
            os.replace(temp, target)
    finally:
        for temp, _target in temp_paths:
            temp.unlink(missing_ok=True)
    return [catalog_path, attribution_path]
