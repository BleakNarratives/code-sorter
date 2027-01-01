from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from sorter.cli import main
from sorter.hopper import HopperRecord, append_hopper_record, default_manifest_path
from sorter.pipeline import APPROVAL_FILENAME, PLAN_FILENAME


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class JobCliTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "remote"
        self.root.mkdir()
        self.hopper = self.base / "hopper"
        self.hopper.mkdir()
        self.manifest = default_manifest_path(self.hopper)
        self.remote = "test:src"
        self.files = {
            "a.py": b"print('a')\n",
            "pkg/b.py": b"print('b')\n",
        }
        for path, data in self.files.items():
            target = self.root / Path(*path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            local = self.hopper / Path(*path.split("/"))
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(data)
            append_hopper_record(
                self.manifest,
                HopperRecord(self.remote, path, len(data), sha256_bytes(data)),
            )
        self.job_dir = self.base / "jobs" / "job-001"

    def _run(self, argv: list[str]):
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

    def _plan(self) -> str:
        code, raised, out, err = self._run(
            [
                "job",
                "plan",
                "--remote",
                self.remote,
                "--hopper",
                str(self.hopper),
                "--job-id",
                "job-001",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        self.assertIn("next: python3 -m sorter job approve", out)
        plan = json.loads((self.job_dir / PLAN_FILENAME).read_text(encoding="utf-8"))
        plan_id = str(plan["plan_id"])
        self.assertIn(plan_id, out)
        return plan_id

    def _approve(self, plan_id: str) -> None:
        code, raised, out, err = self._run(
            [
                "job",
                "approve",
                "--job-dir",
                str(self.job_dir),
                "--plan-id",
                plan_id,
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        self.assertIn("approved", out)
        self.assertTrue((self.job_dir / APPROVAL_FILENAME).is_file())

    def test_job_cli_full_flow_with_local_backend(self) -> None:
        plan_id = self._plan()
        code, raised, _, err = self._run(
            [
                "job",
                "approve",
                "--job-dir",
                str(self.job_dir),
                "--plan-id",
                "0" * 64,
            ]
        )
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("does not match", err)
        self.assertFalse((self.job_dir / APPROVAL_FILENAME).exists())

        self._approve(plan_id)
        backend_args = [
            "--job-dir",
            str(self.job_dir),
            "--backend",
            "local",
            "--root",
            str(self.root),
        ]

        code, raised, out, err = self._run(["job", "apply"] + backend_args)
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        self.assertIn("dry-run", out)
        self.assertFalse((self.root / "_code-sorter").exists())

        code, raised, out, err = self._run(
            ["job", "apply"] + backend_args + ["--execute"]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        target = self.root / "_code-sorter" / "job-001" / "a.py"
        target_b = self.root / "_code-sorter" / "job-001" / "pkg" / "b.py"
        self.assertEqual(target.read_bytes(), self.files["a.py"])
        self.assertEqual(target_b.read_bytes(), self.files["pkg/b.py"])
        self.assertEqual((self.root / "a.py").read_bytes(), self.files["a.py"])
        self.assertIn("next: python3 -m sorter job verify", out)

        code, raised, out, err = self._run(
            ["job", "verify"] + backend_args + ["--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertTrue(report["complete"])

        target.write_bytes(b"X" * len(self.files["a.py"]))
        code, raised, out, err = self._run(
            ["job", "verify"] + backend_args + ["--json"]
        )
        self.assertEqual(code, 1)
        self.assertFalse(raised)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["target_sha256"])
        self.assertEqual(report["mismatched"][0]["path"], "_code-sorter/job-001/a.py")

        code, raised, out, err = self._run(["job", "rollback"] + backend_args)
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        self.assertIn("dry-run", out)
        self.assertTrue(target.exists())

        code, raised, out, err = self._run(
            ["job", "rollback"] + backend_args + ["--execute"]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        self.assertIn("removed=2", out)
        self.assertFalse(target.exists())
        self.assertFalse(target_b.exists())
        self.assertEqual((self.root / "a.py").read_bytes(), self.files["a.py"])
        self.assertEqual(
            (self.root / "pkg" / "b.py").read_bytes(), self.files["pkg/b.py"]
        )
        rollback = json.loads(
            (self.job_dir / "rollback.json").read_text(encoding="utf-8")
        )
        self.assertTrue(rollback["ok"])
        self.assertEqual(len(rollback["removed"]), 2)

        (self.root / "a.py").write_bytes(b"changed")
        code, raised, out, err = self._run(
            ["job", "apply"] + backend_args + ["--json"]
        )
        self.assertEqual(code, 1)
        self.assertFalse(raised)
        preview = json.loads(out)
        self.assertFalse(preview["ok"])
        self.assertEqual(preview["items"][0]["status"], "source_changed")

    def test_job_cli_refuses_tampered_plan_and_missing_root(self) -> None:
        plan_id = self._plan()
        self._approve(plan_id)
        plan_path = self.job_dir / PLAN_FILENAME
        plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
        plan_data["operations"][0]["size"] += 1
        plan_path.write_text(json.dumps(plan_data), encoding="utf-8")
        code, raised, _, err = self._run(
            [
                "job",
                "apply",
                "--job-dir",
                str(self.job_dir),
                "--backend",
                "local",
                "--root",
                str(self.root),
                "--execute",
            ]
        )
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("hash mismatch", err)
        self.assertFalse((self.root / "_code-sorter").exists())

        code, raised, _, err = self._run(
            [
                "job",
                "verify",
                "--job-dir",
                str(self.job_dir),
                "--backend",
                "local",
                "--root",
                str(self.base / "missing-root"),
            ]
        )
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("backend root", err)

    def test_job_cli_plan_json_and_duplicate_plan_refusal(self) -> None:
        code, raised, out, err = self._run(
            [
                "job",
                "plan",
                "--remote",
                self.remote,
                "--hopper",
                str(self.hopper),
                "--job-id",
                "job-001",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(raised)
        data = json.loads(out)
        self.assertEqual(data["plan_id"], data["plan"]["plan_id"])
        self.assertTrue(Path(data["plan_path"]).is_file())

        code, raised, _, err = self._run(
            [
                "job",
                "plan",
                "--remote",
                self.remote,
                "--hopper",
                str(self.hopper),
                "--job-id",
                "job-001",
            ]
        )
        self.assertTrue(raised)
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)


if __name__ == "__main__":
    unittest.main()
