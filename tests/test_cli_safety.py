from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sorter.cli import main
from sorter.hopper import default_manifest_path, read_hopper_manifest
from sorter.ingestor import RemoteEntry, execute_batch as real_execute_batch


class SafetyCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.hopper = self.base / "hopper"
        self.manifest = default_manifest_path(self.hopper)
        self.source = {
            "a.py": b"aaaaa",
            "b.py": b"bbbbbbb",
            ".env": b"secret",
            "CON.txt": b"x",
            "Docs/x.py": b"d",
            "docs/X.py": b"d",
        }
        self.entries = [
            RemoteEntry("b.py", len(self.source["b.py"])),
            RemoteEntry("a.py", len(self.source["a.py"])),
            RemoteEntry(".env", len(self.source[".env"])),
            RemoteEntry("CON.txt", len(self.source["CON.txt"])),
            RemoteEntry("Docs/x.py", len(self.source["Docs/x.py"])),
            RemoteEntry("docs/X.py", len(self.source["docs/X.py"])),
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, argv: list[str]):
        def fake_runner(cmd: list[str]) -> str:
            self.assertEqual(cmd[0:2], ["rclone", "copyto"])
            self.assertTrue(cmd[2].startswith("cloud:root/"))
            rel = cmd[2][len("cloud:root/") :]
            Path(cmd[3]).write_bytes(self.source[rel])
            return ""

        def fake_execute(
            remote,
            plan,
            hopper,
            dry_run=True,
            runner=None,
            manifest_path=None,
        ):
            return real_execute_batch(
                remote,
                plan,
                hopper,
                dry_run=dry_run,
                runner=fake_runner,
                manifest_path=manifest_path,
            )

        out = io.StringIO()
        err = io.StringIO()
        code = None
        raised = False
        with mock.patch("sorter.cli.list_remote", return_value=list(self.entries)), mock.patch(
            "sorter.cli.execute_batch", side_effect=fake_execute
        ):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    code = main(argv)
                except SystemExit as exc:
                    code = exc.code
                    raised = True
        return code, raised, out.getvalue(), err.getvalue()

    def _base_args(self, command: str) -> list[str]:
        return [
            "ingest",
            command,
            "--remote",
            "cloud:root",
            "--hopper",
            str(self.hopper),
        ]

    def test_plan_is_read_only_and_reports_safety_failures(self) -> None:
        code, raised, out, _ = self._run(self._base_args("plan") + ["--json"])
        self.assertEqual(code, 0)
        self.assertFalse(raised)
        data = json.loads(out)
        self.assertEqual(
            data["counts"],
            {
                "new": 2,
                "skip_excluded": 1,
                "reject_unsafe_path": 1,
                "reject_path_conflict": 2,
            },
        )
        reasons = {item["path"]: item["reason"] for item in data["items"]}
        self.assertEqual(reasons["CON.txt"], "reject_unsafe_path")
        self.assertEqual(reasons["Docs/x.py"], "reject_path_conflict")
        self.assertEqual(reasons["docs/X.py"], "reject_path_conflict")
        self.assertFalse(self.hopper.exists())
        self.assertFalse(self.manifest.exists())

    def test_pull_defaults_to_dry_run_and_writes_nothing(self) -> None:
        code, raised, out, _ = self._run(self._base_args("pull") + ["--json"])
        self.assertEqual(code, 0)
        self.assertFalse(raised)
        data = json.loads(out)
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["downloaded"], [])
        self.assertEqual(data["batch_reports"][0]["new"], ["a.py", "b.py"])
        self.assertFalse(self.hopper.exists())
        self.assertFalse(self.manifest.exists())

    def test_pull_execute_downloads_in_batches_and_records_hashes(self) -> None:
        code, raised, out, _ = self._run(
            self._base_args("pull")
            + ["--execute", "--batch-size", "1", "--batches", "2", "--json"]
        )
        self.assertEqual(code, 0)
        self.assertFalse(raised)
        data = json.loads(out)
        self.assertFalse(data["dry_run"])
        self.assertEqual(data["downloaded"], ["a.py", "b.py"])
        self.assertEqual(data["batches_run"], 2)
        self.assertEqual((self.hopper / "a.py").read_bytes(), self.source["a.py"])
        self.assertEqual((self.hopper / "b.py").read_bytes(), self.source["b.py"])
        self.assertFalse((self.hopper / "CON.txt").exists())
        self.assertFalse((self.hopper / "Docs" / "x.py").exists())
        records = read_hopper_manifest(self.manifest)
        self.assertEqual(set(records), {"a.py", "b.py"})
        for name in ("a.py", "b.py"):
            self.assertEqual(
                records[name].sha256, hashlib.sha256(self.source[name]).hexdigest()
            )

    def test_tampered_local_file_is_not_overwritten(self) -> None:
        self._run(self._base_args("pull") + ["--execute", "--batch-size", "5", "--batches", "1"])
        tampered = b"BBBBBBB"
        self.assertEqual(len(tampered), len(self.source["b.py"]))
        (self.hopper / "b.py").write_bytes(tampered)

        code, raised, out, _ = self._run(
            self._base_args("pull") + ["--execute", "--batch-size", "5", "--batches", "1", "--json"]
        )
        self.assertEqual(code, 0)
        self.assertFalse(raised)
        data = json.loads(out)
        self.assertEqual(data["downloaded"], [])
        self.assertEqual(data["batch_reports"][0]["counts"]["needs_verify"], 1)
        self.assertEqual(data["batch_reports"][0]["counts"]["skip_existing"], 1)
        self.assertEqual((self.hopper / "b.py").read_bytes(), tampered)

    def test_negative_batches_is_rejected(self) -> None:
        code, raised, _, err = self._run(self._base_args("pull") + ["--batches", "-1"])
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("--batches must be 0 or more", err)

    def test_zero_batch_size_is_rejected(self) -> None:
        code, raised, _, err = self._run(self._base_args("plan") + ["--batch-size", "0"])
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("batch_size must be at least 1", err)


if __name__ == "__main__":
    unittest.main()
