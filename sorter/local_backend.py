"""sorter.local_backend -- local-folder StorageBackend for offline pipeline runs.

This backend is for local test folders only. It is not a Google Drive adapter.
All paths stay inside one root folder. Symlinks and traversal are refused, and
new targets use exclusive create so an existing file is never overwritten.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from sorter.hopper import sha256_file
from sorter.pipeline import RemoteFile
from sorter.safe_paths import UnsafePathError, safe_hopper_path

COPY_CHUNK_SIZE = 1024 * 1024


class LocalFolderBackend:
    """Serve the pipeline against one local folder."""

    def __init__(self, root: str | Path) -> None:
        path = Path(root)
        if not path.is_dir():
            raise NotADirectoryError(f"backend root is not a directory: {root}")
        self.root = path.resolve()
        if not self.root.is_dir():
            raise NotADirectoryError(f"backend root is not a directory: {root}")

    def fingerprint(self) -> str:
        """Return a stable identity/root fingerprint for journal records."""
        digest = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()
        return f"local_folder:{digest}"

    def _path(self, relative: str) -> Path:
        try:
            return safe_hopper_path(self.root, relative)
        except UnsafePathError as exc:
            raise ValueError(str(exc)) from exc

    def list(self, root: str) -> list[RemoteFile]:
        base = self.root if not root else self._path(root)
        if not base.is_dir():
            return []
        result: list[RemoteFile] = []
        for dirpath, dirnames, filenames in os.walk(
            base, topdown=True, followlinks=False
        ):
            current = Path(dirpath)
            dirnames[:] = sorted(
                name for name in dirnames if not (current / name).is_symlink()
            )
            for name in sorted(filenames):
                path = current / name
                if path.is_symlink() or not path.is_file():
                    continue
                relative = path.relative_to(self.root).as_posix()
                result.append(
                    RemoteFile(relative, path.stat().st_size, sha256_file(path))
                )
        return sorted(result, key=lambda item: item.path)

    def stat(self, path: str) -> RemoteFile | None:
        candidate = self._path(path)
        if candidate.is_symlink() or not candidate.is_file():
            return None
        return RemoteFile(path, candidate.stat().st_size, sha256_file(candidate))

    def hash(self, path: str) -> str | None:
        candidate = self._path(path)
        if candidate.is_symlink() or not candidate.is_file():
            return None
        return sha256_file(candidate)

    def copy_to_new(self, source_path: str, target_path: str) -> None:
        source = self._path(source_path)
        target = self._path(target_path)
        if source.is_symlink() or not source.is_file():
            raise FileNotFoundError(f"source is missing: {source_path}")
        if target.exists() or target.is_symlink():
            raise FileExistsError(
                f"refusing to overwrite existing target: {target_path}"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        created = False
        try:
            # Use O_NOFOLLOW to avoid TOCTOU symlink race: open the target
            # without following symlinks, then wrap the fd.
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(target, flags, 0o600)
            created = True
            with open(fd, "wb", closefd=True) as dst:
                with open(source, "rb") as src:
                    while True:
                        chunk = src.read(COPY_CHUNK_SIZE)
                        if not chunk:
                            break
                        dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
        except Exception:
            if created:
                target.unlink(missing_ok=True)
            raise

    def delete_output(self, target_path: str) -> None:
        target = self._path(target_path)
        if target.is_symlink() or not target.is_file():
            raise FileNotFoundError(f"output is missing: {target_path}")
        target.unlink()
