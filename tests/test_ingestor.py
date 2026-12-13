from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from sorter.ingestor import (
    IngestPlanItem,
    RemoteEntry,
    execute_batch,
    is_excluded,
    list_remote,
    plan_batch,
)


class TestIngestor(unittest.TestCase):
    def test_list_remote_parses_lsjson(self) -> None:
        payload = json.dumps(
            [
                {"Path": "src", "Size": 0, "IsDir": True},
                {"Path": "src/app.py", "Size": 120, "IsDir": False},
            ]
        )
        seen: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> str:
            seen.append(cmd)
            return payload

        entries = list_remote("cloud:repo", runner=fake_runner)
        self.assertEqual(seen, [["rclone", "lsjson", "--recursive", "cloud:repo"]])
        self.assertEqual(entries, [RemoteEntry("src", 0, True), RemoteEntry("src/app.py", 120, False)])

    def test_is_excluded_patterns(self) -> None:
        self.assertTrue(is_excluded("node_modules/pkg/index.js"))
        self.assertTrue(is_excluded(".env.local"))
        self.assertTrue(is_excluded("Adala/engine.py"))
        self.assertTrue(is_excluded("ScholarScout_v2/run.py"))
        self.assertFalse(is_excluded("sorter/ingestor.py"))

    def test_plan_batch_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            hopper.mkdir()
            (hopper / "same.py").write_bytes(b"12345")
            (hopper / "changed.py").write_bytes(b"12")

            entries = [
                RemoteEntry("dir_only", 0, True),
                RemoteEntry(".env", 40, False),
                RemoteEntry("same.py", 5, False),
                RemoteEntry("changed.py", 9, False),
                RemoteEntry("a_new.py", 10, False),
                RemoteEntry("b_new.py", 10, False),
            ]
            plan = plan_batch(entries, hopper, batch_size=2)
            self.assertEqual(
                plan,
                [
                    IngestPlanItem(".env", 40, "skip_excluded"),
                    IngestPlanItem("a_new.py", 10, "new"),
                    IngestPlanItem("b_new.py", 10, "new"),
                    IngestPlanItem("changed.py", 9, "deferred_batch_full"),
                    IngestPlanItem("same.py", 5, "skip_existing"),
                ],
            )

            called: list[list[str]] = []

            def fake_runner(cmd: list[str]) -> str:
                called.append(cmd)
                return ""

            dry_res = execute_batch("cloud:repo", plan, hopper, dry_run=True, runner=fake_runner)
            self.assertEqual(dry_res, [("a_new.py", False), ("b_new.py", False)])
            self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()


class TestIngestorOrigins(unittest.TestCase):
    def test_extract_repo_origins_cleans_trailing_markup(self) -> None:
        from sorter.ingestor import extract_repo_origins

        sample = (
            "git clone https://github.com/seehiong/banana-levelup.git\n"
            "https://github.com/p-e-w/heretic}}\n"
            "https://github.com/kodustech/kodus-ai.git</code>\n"
        )
        origins = extract_repo_origins(sample)
        self.assertEqual(
            origins,
            [
                "git clone https://github.com/seehiong/banana-levelup.git",
                "https://github.com/p-e-w/heretic",
                "https://github.com/kodustech/kodus-ai.git",
            ],
        )
        self.assertEqual(extract_repo_origins("no links here", fallback_name="sample-project"), ["dir:sample-project"])
        self.assertEqual(extract_repo_origins("no links here", fallback_name="sample-project"), ["dir:sample-project"])
