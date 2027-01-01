from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sorter.cli import main
from sorter.hopper import (
    HopperRecord,
    append_hopper_record,
    default_manifest_path,
    read_hopper_manifest,
)
from sorter.ingestor import IngestError, IngestPlanItem, execute_batch
from sorter.pipeline import (
    APPROVAL_FILENAME,
    PLAN_FILENAME,
    ROLLBACK_FILENAME,
    ApplyError,
    RemoteFile,
    RollbackError,
    append_journal_event,
    apply_plan,
    approve_plan,
    build_plan,
    preview_rollback,
    read_journal,
    rollback_plan,
    write_plan,
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_cli(argv: list[str]):
    out = io.StringIO()
    err = io.StringIO()
    code = None
    raised = False
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
            raised = True
    return code, raised, out.getvalue(), err.getvalue()


class MemoryBackend:
    """In-memory backend with a root fingerprint for pipeline tests."""

    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        *,
        fingerprint: str = "fake:root-a",
    ) -> None:
        self.files = {path: bytes(data) for path, data in (files or {}).items()}
        self.fingerprint_value = fingerprint
        self.race_on: set[str] = set()
        self.delete_calls: list[str] = []

    def fingerprint(self) -> str:
        return self.fingerprint_value

    def list(self, root: str) -> list[RemoteFile]:
        prefix = root.rstrip("/") + "/" if root else ""
        result: list[RemoteFile] = []
        for path in sorted(self.files):
            if prefix and not path.startswith(prefix):
                continue
            data = self.files[path]
            result.append(RemoteFile(path, len(data), sha256_bytes(data)))
        return result

    def stat(self, path: str) -> RemoteFile | None:
        data = self.files.get(path)
        if data is None:
            return None
        return RemoteFile(path, len(data), sha256_bytes(data))

    def hash(self, path: str) -> str | None:
        data = self.files.get(path)
        return None if data is None else sha256_bytes(data)

    def copy_to_new(self, source_path: str, target_path: str) -> None:
        if target_path in self.files:
            raise FileExistsError(
                f"refusing to overwrite existing target: {target_path}"
            )
        if source_path not in self.files:
            raise RuntimeError("source missing")
        if target_path in self.race_on:
            self.files[target_path] = b"other writer's file"
            raise FileExistsError(
                f"refusing to overwrite existing target: {target_path}"
            )
        self.files[target_path] = self.files[source_path]

    def delete_output(self, target_path: str) -> None:
        self.delete_calls.append(target_path)
        self.files.pop(target_path, None)


class OfflineRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.hopper = self.base / "hopper"
        self.hopper.mkdir()
        self.manifest = default_manifest_path(self.hopper)
        self.remote = "gdrive:src"
        self.remote_files = {
            "a.py": b"print('a')\n",
            "pkg/b.py": b"print('b')\n",
        }
        self.backend = MemoryBackend(self.remote_files)
        self.job = self.base / "jobs" / "001-sort"
        self.plan_path = self.job / PLAN_FILENAME
        self.approval_path = self.job / APPROVAL_FILENAME
        self.journal_path = self.job / "journal.jsonl"
        self.rollback_path = self.job / ROLLBACK_FILENAME

    def _add_hopper_file(self, path: str, data: bytes) -> None:
        dest = self.hopper / Path(*path.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        append_hopper_record(
            self.manifest,
            HopperRecord(self.remote, path, len(data), sha256_bytes(data)),
        )

    def _make_approved_job(self) -> dict[str, object]:
        plan = build_plan(self.remote, self.hopper, self.manifest, "job-001")
        write_plan(self.job, plan)
        approve_plan(
            self.job,
            str(plan["plan_id"]),
            free_bytes=10**6,
            approved_at="2026-01-01T00:00:00+00:00",
        )
        return plan

    def test_append_hopper_repairs_unterminated_partial_tail(self) -> None:
        first = HopperRecord("cloud:root", "a.py", 3, "a" * 64)
        second = HopperRecord("cloud:root", "b.py", 4, "b" * 64)
        append_hopper_record(self.manifest, first)
        with open(self.manifest, "a", encoding="utf-8") as handle:
            handle.write('{"remote": "cloud:root", "path": "partial')
        append_hopper_record(self.manifest, second)
        self.assertEqual(
            read_hopper_manifest(self.manifest), {"a.py": first, "b.py": second}
        )
        text = self.manifest.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        lines = text.splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            json.loads(line)

        no_newline = self.base / "no-newline.hopper.jsonl"
        append_hopper_record(no_newline, first)
        no_newline.write_text(
            no_newline.read_text(encoding="utf-8").rstrip("\n"),
            encoding="utf-8",
        )
        append_hopper_record(no_newline, second)
        self.assertEqual(
            read_hopper_manifest(no_newline), {"a.py": first, "b.py": second}
        )
        self.assertEqual(
            len(no_newline.read_text(encoding="utf-8").splitlines()), 2
        )

        partial_only = self.base / "partial-only.hopper.jsonl"
        partial_only.write_text('{"remote": "cloud', encoding="utf-8")
        append_hopper_record(partial_only, first)
        self.assertEqual(read_hopper_manifest(partial_only), {"a.py": first})

    def test_ingestor_race_refusal_keeps_existing_file_and_cleans_temp(self) -> None:
        data = b"new download"
        other = b"other writer"

        def fake_runner(cmd: list[str]) -> str:
            Path(cmd[3]).write_bytes(data)
            return ""

        if hasattr(os, "link"):
            real_link = os.link

            def racing_link(src, dst, *args, **kwargs):
                Path(dst).write_bytes(other)
                return real_link(src, dst, *args, **kwargs)

            patch_ctx = mock.patch("sorter.ingestor.os.link", side_effect=racing_link)
        else:
            real_open = os.open

            def racing_open(path, flags, *args, **kwargs):
                if (flags & os.O_EXCL) and Path(path) == self.hopper / "a.py":
                    Path(path).write_bytes(other)
                return real_open(path, flags, *args, **kwargs)

            patch_ctx = mock.patch("sorter.ingestor.os.open", side_effect=racing_open)

        with patch_ctx:
            with self.assertRaises(IngestError) as caught:
                execute_batch(
                    "cloud:root",
                    [IngestPlanItem("a.py", len(data), "new")],
                    self.hopper,
                    dry_run=False,
                    runner=fake_runner,
                    manifest_path=self.manifest,
                )
        self.assertIn("refusing to overwrite", str(caught.exception))
        self.assertEqual((self.hopper / "a.py").read_bytes(), other)
        self.assertEqual(list(self.hopper.rglob(".sorter-part-*")), [])
        self.assertFalse(self.manifest.exists())

    def test_cli_rejects_manifest_inside_hopper(self) -> None:
        inside = self.hopper / "manifest.jsonl"
        code, raised, _, err = run_cli(
            [
                "ingest",
                "pull",
                "--remote",
                "cloud:root",
                "--hopper",
                str(self.hopper),
                "--manifest",
                str(inside),
                "--execute",
            ]
        )
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("outside the hopper directory", err)
        self.assertFalse(inside.exists())
        self.assertFalse((self.hopper / "a.py").exists())

        nested = self.hopper / "nested" / ".." / "manifest.jsonl"
        code, raised, _, err = run_cli(
            [
                "ingest",
                "plan",
                "--remote",
                "cloud:root",
                "--hopper",
                str(self.hopper),
                "--manifest",
                str(nested),
            ]
        )
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("outside the hopper directory", err)

        code, raised, _, err = run_cli(
            [
                "job",
                "plan",
                "--remote",
                "cloud:root",
                "--hopper",
                str(self.hopper),
                "--manifest",
                str(inside),
                "--job-id",
                "job-001",
            ]
        )
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("outside the hopper directory", err)
        self.assertFalse((self.base / "jobs" / "job-001" / PLAN_FILENAME).exists())

    def test_cli_rollback_refuses_wrong_root(self) -> None:
        root = self.base / "remote"
        root.mkdir()
        data = b"print('a')\n"
        (root / "a.py").write_bytes(data)
        (self.hopper / "a.py").write_bytes(data)
        append_hopper_record(
            self.manifest,
            HopperRecord("test:src", "a.py", len(data), sha256_bytes(data)),
        )
        job_dir = self.base / "jobs" / "cli-job"
        code, raised, _, err = run_cli(
            [
                "job",
                "plan",
                "--remote",
                "test:src",
                "--hopper",
                str(self.hopper),
                "--job-id",
                "cli-job",
                "--job-dir",
                str(job_dir),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        plan = json.loads((job_dir / PLAN_FILENAME).read_text(encoding="utf-8"))
        code, raised, _, err = run_cli(
            [
                "job",
                "approve",
                "--job-dir",
                str(job_dir),
                "--plan-id",
                str(plan["plan_id"]),
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        backend_args = [
            "--job-dir",
            str(job_dir),
            "--backend",
            "local",
            "--root",
            str(root),
        ]
        code, raised, _, err = run_cli(
            ["job", "apply"] + backend_args + ["--execute"]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        target = root / "_code-sorter" / "cli-job" / "a.py"
        self.assertTrue(target.is_file())

        wrong_root = self.base / "remote-wrong"
        wrong_root.mkdir()
        wrong_args = [
            "--job-dir",
            str(job_dir),
            "--backend",
            "local",
            "--root",
            str(wrong_root),
        ]
        for extra in (["--execute"], []):
            code, raised, _, err = run_cli(
                ["job", "rollback"] + wrong_args + extra
            )
            self.assertTrue(raised)
            self.assertEqual(code, 2)
            self.assertIn("does not match", err)
        self.assertTrue(target.is_file())
        self.assertEqual(list(wrong_root.rglob("*")), [])

        code, raised, out, err = run_cli(
            ["job", "rollback"] + backend_args + ["--execute"]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        self.assertIn("removed=1", out)
        self.assertFalse(target.exists())

    def test_append_journal_repairs_unterminated_partial_tail(self) -> None:
        first = {"event": "started", "plan_id": "0" * 64, "target_path": "x"}
        second = {"event": "finished", "plan_id": "0" * 64, "target_path": "x"}
        journal = self.journal_path
        append_journal_event(journal, first)
        with open(journal, "a", encoding="utf-8") as handle:
            handle.write('{"event": "fin')
        append_journal_event(journal, second)
        events = read_journal(journal)
        self.assertEqual(
            [event["event"] for event in events], ["started", "finished"]
        )
        text = journal.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        lines = text.splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            json.loads(line)

        no_newline = self.base / "journal-no-newline.jsonl"
        append_journal_event(no_newline, first)
        no_newline.write_text(
            no_newline.read_text(encoding="utf-8").rstrip("\n"),
            encoding="utf-8",
        )
        append_journal_event(no_newline, second)
        self.assertEqual(
            [event["event"] for event in read_journal(no_newline)],
            ["started", "finished"],
        )
        self.assertEqual(
            len(no_newline.read_text(encoding="utf-8").splitlines()), 2
        )

    def test_refused_copy_race_is_not_owned_by_rollback(self) -> None:
        self._add_hopper_file("a.py", self.remote_files["a.py"])
        self._add_hopper_file("pkg/b.py", self.remote_files["pkg/b.py"])
        plan = self._make_approved_job()
        target = "_code-sorter/job-001/pkg/b.py"
        other = b"other writer's file"
        self.backend.race_on.add(target)
        with self.assertRaises(ApplyError) as caught:
            apply_plan(
                self.plan_path,
                self.approval_path,
                self.journal_path,
                self.backend,
            )
        self.assertIn("refusing to overwrite", str(caught.exception))
        self.assertEqual(self.backend.files[target], other)
        events = read_journal(self.journal_path)
        self.assertEqual(
            [event["event"] for event in events],
            ["started", "finished", "started", "refused"],
        )
        self.assertEqual(events[-1]["reason"], "target_exists")
        self.assertTrue(all(event["plan_id"] == plan["plan_id"] for event in events))

        report = rollback_plan(
            self.plan_path,
            self.journal_path,
            self.rollback_path,
            self.backend,
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["removed"], ["_code-sorter/job-001/a.py"])
        self.assertEqual(self.backend.files[target], other)
        self.assertNotIn(target, self.backend.delete_calls)

    def test_reapply_refusal_keeps_owned_targets_for_rollback(self) -> None:
        self._add_hopper_file("a.py", self.remote_files["a.py"])
        self._add_hopper_file("pkg/b.py", self.remote_files["pkg/b.py"])
        self._make_approved_job()
        apply_plan(
            self.plan_path,
            self.approval_path,
            self.journal_path,
            self.backend,
        )
        target_a = "_code-sorter/job-001/a.py"
        target_b = "_code-sorter/job-001/pkg/b.py"
        with self.assertRaises(ApplyError) as caught:
            apply_plan(
                self.plan_path,
                self.approval_path,
                self.journal_path,
                self.backend,
            )
        self.assertIn("refusing to overwrite", str(caught.exception))
        events = read_journal(self.journal_path)
        self.assertEqual(events[-1]["event"], "refused")
        self.assertEqual(events[-1]["target_path"], target_a)
        self.assertIn(target_a, self.backend.files)

        report = rollback_plan(
            self.plan_path,
            self.journal_path,
            self.rollback_path,
            self.backend,
        )
        self.assertTrue(report["ok"])
        self.assertEqual(sorted(report["removed"]), [target_a, target_b])
        self.assertEqual(sorted(self.backend.delete_calls), [target_a, target_b])
        self.assertNotIn(target_a, self.backend.files)
        self.assertNotIn(target_b, self.backend.files)
        for source, data in self.remote_files.items():
            self.assertEqual(self.backend.files[source], data)

    def test_apply_rejects_journal_backend_fingerprint_mismatch(self) -> None:
        self._add_hopper_file("a.py", self.remote_files["a.py"])
        self._add_hopper_file("pkg/b.py", self.remote_files["pkg/b.py"])
        self._make_approved_job()
        apply_plan(
            self.plan_path,
            self.approval_path,
            self.journal_path,
            self.backend,
        )
        events_before = read_journal(self.journal_path)
        other = MemoryBackend(self.remote_files, fingerprint="fake:root-b")

        with self.assertRaises(ApplyError) as caught:
            apply_plan(
                self.plan_path,
                self.approval_path,
                self.journal_path,
                other,
            )
        self.assertIn("does not match", str(caught.exception))
        self.assertEqual(other.files, self.remote_files)
        self.assertEqual(read_journal(self.journal_path), events_before)
        self.assertTrue(
            all(
                event["backend_fingerprint"] == "fake:root-a"
                for event in events_before
            )
        )

        report = rollback_plan(
            self.plan_path,
            self.journal_path,
            self.rollback_path,
            self.backend,
        )
        self.assertTrue(report["ok"])
        self.assertEqual(
            sorted(report["removed"]),
            ["_code-sorter/job-001/a.py", "_code-sorter/job-001/pkg/b.py"],
        )

    def test_rollback_retires_removed_and_missing_targets(self) -> None:
        self._add_hopper_file("a.py", self.remote_files["a.py"])
        self._add_hopper_file("pkg/b.py", self.remote_files["pkg/b.py"])
        self._make_approved_job()
        apply_plan(
            self.plan_path,
            self.approval_path,
            self.journal_path,
            self.backend,
        )
        target_a = "_code-sorter/job-001/a.py"
        target_b = "_code-sorter/job-001/pkg/b.py"
        del self.backend.files[target_a]
        first = rollback_plan(
            self.plan_path,
            self.journal_path,
            self.rollback_path,
            self.backend,
        )
        self.assertEqual(first["removed"], [target_b])
        self.assertEqual(first["missing"], [target_a])

        self.backend.files[target_a] = b"new writer a"
        self.backend.files[target_b] = b"new writer b"
        self.backend.delete_calls.clear()
        second = rollback_plan(
            self.plan_path,
            self.journal_path,
            self.rollback_path,
            self.backend,
        )
        self.assertTrue(second["ok"])
        self.assertEqual(second["removed"], [])
        self.assertEqual(second["missing"], [])
        self.assertEqual(second["counts"]["planned_outputs"], 0)
        self.assertEqual(self.backend.delete_calls, [])
        self.assertEqual(self.backend.files[target_a], b"new writer a")
        self.assertEqual(self.backend.files[target_b], b"new writer b")
        preview = preview_rollback(
            self.plan_path, self.journal_path, self.backend
        )
        self.assertEqual(preview["count"], 0)

    def test_rollback_rejects_backend_fingerprint_mismatch(self) -> None:
        self._add_hopper_file("a.py", self.remote_files["a.py"])
        self._add_hopper_file("pkg/b.py", self.remote_files["pkg/b.py"])
        self._make_approved_job()
        apply_plan(
            self.plan_path,
            self.approval_path,
            self.journal_path,
            self.backend,
        )
        events = read_journal(self.journal_path)
        self.assertTrue(events)
        self.assertTrue(
            all(
                event["backend_fingerprint"] == "fake:root-a"
                for event in events
            )
        )
        other = MemoryBackend(self.backend.files, fingerprint="fake:root-b")
        with self.assertRaises(RollbackError) as caught:
            preview_rollback(self.plan_path, self.journal_path, other)
        self.assertIn("does not match", str(caught.exception))
        with self.assertRaises(RollbackError) as caught:
            rollback_plan(
                self.plan_path,
                self.journal_path,
                self.rollback_path,
                other,
            )
        self.assertIn("does not match", str(caught.exception))
        self.assertEqual(other.delete_calls, [])
        self.assertIn("_code-sorter/job-001/a.py", other.files)
        self.assertIn("_code-sorter/job-001/pkg/b.py", other.files)
        self.assertEqual(len(read_journal(self.journal_path)), len(events))
        self.assertFalse(self.rollback_path.exists())

        report = rollback_plan(
            self.plan_path,
            self.journal_path,
            self.rollback_path,
            self.backend,
        )
        self.assertTrue(report["ok"])
        rollback_events = [
            event
            for event in read_journal(self.journal_path)
            if event.get("event") == "rollback_removed"
        ]
        self.assertTrue(rollback_events)
        self.assertTrue(
            all(
                event["backend_fingerprint"] == "fake:root-a"
                for event in rollback_events
            )
        )

    def test_local_backend_copy_to_new_nofollow_and_mode(self) -> None:
        # Regression test for TOCTOU symlink race fix in copy_to_new
        # Uses O_NOFOLLOW to atomically create without following symlinks.
        from sorter.local_backend import LocalFolderBackend

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            backend = LocalFolderBackend(root)

            # Setup source file
            source = root / "source.txt"
            source.write_text("hello", encoding="utf-8")

            # 1. Normal copy works
            backend.copy_to_new("source.txt", "target.txt")
            target = root / "target.txt"
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_text(encoding="utf-8"), "hello")
            # Check mode is 0o600 (owner rw only)
            mode = target.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

            # 2. Refuses to overwrite existing file
            with self.assertRaises(FileExistsError):
                backend.copy_to_new("source.txt", "target.txt")


if __name__ == "__main__":
    unittest.main()
