from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sorter.cli import main
from sorter.doctor import doctor_failed, run_doctor, status_label


class DoctorTest(unittest.TestCase):
    def test_required_checks_pass_in_this_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checks = run_doctor(tmp, min_free_mb=0)
            by_name = {check.name: check for check in checks}
            for name in ("python", "sqlite_fts5", "filesystem_encoding", "workdir", "disk_free"):
                self.assertIn(name, by_name)
                self.assertTrue(by_name[name].ok, f"{name}: {by_name[name].detail}")
                self.assertTrue(by_name[name].required)
            self.assertFalse(doctor_failed(checks))
            self.assertEqual(status_label(by_name["platform"]), "PASS")

    def test_missing_rclone_is_a_failure_only_when_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("sorter.doctor.shutil.which", return_value=None):
                optional = run_doctor(tmp, require_rclone=False, min_free_mb=0)
                self.assertFalse(doctor_failed(optional))
                optional_rclone = {check.name: check for check in optional}["rclone"]
                self.assertFalse(optional_rclone.ok)
                self.assertEqual(status_label(optional_rclone), "WARN")

                required = run_doctor(tmp, require_rclone=True, min_free_mb=0)
                self.assertTrue(doctor_failed(required))
                required_rclone = {check.name: check for check in required}["rclone"]
                self.assertTrue(required_rclone.required)
                self.assertEqual(status_label(required_rclone), "FAIL")

    def test_doctor_cli_json_and_failure_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["doctor", "--root", tmp, "--min-free-mb", "0", "--json"])
            self.assertEqual(code, 0)
            data = json.loads(out.getvalue())
            self.assertTrue(data["ok"])
            self.assertTrue(any(item["name"] == "sqlite_fts5" for item in data["checks"]))

            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(
                    [
                        "doctor",
                        "--root",
                        tmp,
                        "--min-free-mb",
                        "999999999999",
                    ]
                )
            self.assertEqual(code, 1)
            self.assertIn("FAIL disk_free", out.getvalue())
            self.assertIn("required checks failed", err.getvalue())


if __name__ == "__main__":
    unittest.main()
