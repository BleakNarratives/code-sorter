from __future__ import annotations

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sorter.hopper import HopperRecord, read_hopper_manifest
from sorter.ingestor import (
    IngestError,
    IngestPlanItem,
    RemoteEntry,
    default_runner,
    execute_batch,
    is_excluded,
    is_in_write_area,
    list_remote,
    plan_batch,
)


class IngestorSafetyTest(unittest.TestCase):
    def test_secret_exclusions_ignore_case(self) -> None:
        self.assertTrue(is_excluded(".ENV.local"))
        self.assertTrue(is_excluded("dir/Secret.KEY"))
        self.assertTrue(is_excluded(".GIT/config"))
        self.assertFalse(is_excluded("src/app.py"))

    def test_nested_git_and_node_modules_are_excluded_at_any_depth(self) -> None:
        self.assertTrue(is_excluded("repo/.git/config"))
        self.assertTrue(is_excluded("repo/packages/app/.git/config"))
        self.assertTrue(is_excluded("repo/.GIT/hooks/pre-commit"))
        self.assertTrue(is_excluded("repo/node_modules/pkg/index.js"))
        self.assertTrue(is_excluded("repo/packages/app/node_modules/pkg/index.js"))
        self.assertFalse(is_excluded("repo/.github/workflows/ci.yml"))
        self.assertFalse(is_excluded("repo/.gitignore"))
        self.assertFalse(is_excluded("src/git/config.py"))

    def test_write_area_sources_are_refused(self) -> None:
        self.assertTrue(is_excluded("_code-sorter/job/out.py"))
        self.assertTrue(is_excluded("repo/_code-sorter/job/out.py"))
        self.assertTrue(is_excluded("repo/_CODE-SORTER/out.py"))
        self.assertFalse(is_excluded("src/_code-sorter_tools/out.py"))
        self.assertTrue(is_in_write_area("_code-sorter/job/out.py"))
        self.assertTrue(is_in_write_area("repo/nested/_code-sorter/out.py"))
        self.assertTrue(is_in_write_area("gdrive:_code-sorter/job"))
        self.assertFalse(is_in_write_area("gdrive:src/_code-sorter_tools/out.py"))

        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            entries = [
                RemoteEntry("_code-sorter/job/out.py", 10),
                RemoteEntry("repo/_code-sorter/job/out.py", 10),
                RemoteEntry("keep.py", 5),
            ]
            plan = plan_batch(entries, hopper, verified={})
            reasons = {item.remote_path: item.reason for item in plan}
            self.assertEqual(reasons["_code-sorter/job/out.py"], "reject_write_area")
            self.assertEqual(reasons["repo/_code-sorter/job/out.py"], "reject_write_area")
            self.assertEqual(reasons["keep.py"], "new")

            def fail_runner(cmd: list[str]) -> str:
                raise AssertionError("runner should not be called")

            with self.assertRaises(IngestError):
                list_remote("gdrive:_code-sorter/job", runner=fail_runner)
            with self.assertRaises(IngestError):
                execute_batch(
                    "gdrive:root",
                    [IngestPlanItem("_code-sorter/job/out.py", 10, "new")],
                    hopper,
                    dry_run=False,
                    runner=fail_runner,
                )
            self.assertFalse((hopper / "_code-sorter").exists())

    def test_default_runner_turns_rclone_error_into_ingest_error(self) -> None:
        error = subprocess.CalledProcessError(1, ["rclone"], stderr="remote failed")
        with mock.patch("sorter.ingestor.subprocess.run", side_effect=error):
            with self.assertRaises(IngestError) as caught:
                default_runner(["rclone", "lsjson", "cloud:root"])
        self.assertIn("remote failed", str(caught.exception))

    def test_plan_rejects_unsafe_and_conflicting_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            hopper.mkdir()
            (hopper / "same.py").write_bytes(b"12345")
            entries = [
                RemoteEntry("same.py", 5),
                RemoteEntry("keep.py", 5),
                RemoteEntry("CON.txt", 1),
                RemoteEntry("../escape.py", 1),
                RemoteEntry("Docs/A.py", 4),
                RemoteEntry("docs/a.py", 4),
            ]
            plan = plan_batch(entries, hopper, verified={})
            reasons = {item.remote_path: item.reason for item in plan}
            self.assertEqual(reasons["same.py"], "needs_verify")
            self.assertEqual(reasons["keep.py"], "new")
            self.assertEqual(reasons["CON.txt"], "reject_unsafe_path")
            self.assertEqual(reasons["../escape.py"], "reject_unsafe_path")
            self.assertEqual(reasons["Docs/A.py"], "reject_path_conflict")
            self.assertEqual(reasons["docs/a.py"], "reject_path_conflict")

    def test_verified_manifest_allows_skip_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            hopper.mkdir()
            data = b"hello"
            (hopper / "same.py").write_bytes(data)
            record = HopperRecord(
                "cloud:root", "same.py", len(data), hashlib.sha256(data).hexdigest()
            )
            entries = [RemoteEntry("same.py", len(data))]
            plan = plan_batch(entries, hopper, verified={"same.py": record})
            self.assertEqual(plan[0].reason, "skip_existing")
            tampered = HopperRecord("cloud:root", "same.py", len(data), "0" * 64)
            plan = plan_batch(entries, hopper, verified={"same.py": tampered})
            self.assertEqual(plan[0].reason, "needs_verify")

    def test_execute_verifies_size_renames_atomically_and_writes_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            manifest = Path(tmp) / "hopper.hopper.jsonl"
            data = b"print('hello')\n"
            source = {"src/app.py": data}
            calls: list[list[str]] = []

            def fake_runner(cmd: list[str]) -> str:
                calls.append(cmd)
                rel = cmd[2].split("cloud:root/", 1)[1]
                Path(cmd[3]).write_bytes(source[rel])
                return ""

            entries = [RemoteEntry("src/app.py", len(data))]
            plan = plan_batch(entries, hopper, verified={})
            result = execute_batch(
                "cloud:root",
                plan,
                hopper,
                dry_run=False,
                runner=fake_runner,
                manifest_path=manifest,
            )
            self.assertEqual(result, [("src/app.py", True)])
            self.assertEqual(len(calls), 1)
            self.assertNotEqual(calls[0][3], str(hopper / "src" / "app.py"))
            self.assertTrue(calls[0][3].endswith(".tmp"))
            dest = hopper / "src" / "app.py"
            self.assertEqual(dest.read_bytes(), data)
            self.assertEqual(list(hopper.rglob(".sorter-part-*")), [])
            records = read_hopper_manifest(manifest)
            self.assertEqual(records["src/app.py"].size, len(data))
            self.assertEqual(
                records["src/app.py"].sha256, hashlib.sha256(data).hexdigest()
            )

    def test_size_mismatch_leaves_no_file_or_temp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            manifest = Path(tmp) / "hopper.hopper.jsonl"

            def fake_runner(cmd: list[str]) -> str:
                Path(cmd[3]).write_bytes(b"short")
                return ""

            plan = [IngestPlanItem("a.py", 50, "new")]
            with self.assertRaises(IngestError) as caught:
                execute_batch(
                    "cloud:root",
                    plan,
                    hopper,
                    dry_run=False,
                    runner=fake_runner,
                    manifest_path=manifest,
                )
            self.assertIn("size mismatch", str(caught.exception))
            self.assertFalse((hopper / "a.py").exists())
            self.assertEqual(list(hopper.rglob(".sorter-part-*")), [])
            self.assertFalse(manifest.exists())

    def test_execute_refuses_to_overwrite_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            hopper.mkdir()
            (hopper / "a.py").write_bytes(b"old")

            def fail_runner(cmd: list[str]) -> str:
                raise AssertionError("runner should not be called")

            with self.assertRaises(IngestError) as caught:
                execute_batch(
                    "cloud:root",
                    [IngestPlanItem("a.py", 3, "new")],
                    hopper,
                    dry_run=False,
                    runner=fail_runner,
                )
            self.assertIn("refusing to overwrite", str(caught.exception))
            self.assertEqual((hopper / "a.py").read_bytes(), b"old")

    def test_execute_rejects_unsafe_plan_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            with self.assertRaises(ValueError):
                execute_batch(
                    "cloud:root",
                    [IngestPlanItem("../escape.py", 1, "new")],
                    hopper,
                    dry_run=False,
                    runner=lambda cmd: "",
                )
            self.assertFalse((Path(tmp) / "escape.py").exists())

    def test_runner_failure_cleans_temp_and_leaves_no_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"

            def failing_runner(cmd: list[str]) -> str:
                raise subprocess.CalledProcessError(1, cmd, stderr="network down")

            with self.assertRaises(IngestError) as caught:
                execute_batch(
                    "cloud:root",
                    [IngestPlanItem("a.py", 3, "new")],
                    hopper,
                    dry_run=False,
                    runner=failing_runner,
                )
            self.assertIn("network down", str(caught.exception))
            self.assertFalse((hopper / "a.py").exists())
            self.assertEqual(list(hopper.rglob(".sorter-part-*")), [])


if __name__ == "__main__":
    unittest.main()
