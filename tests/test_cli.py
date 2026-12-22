import contextlib
import io
import json
import sqlite3
import tempfile
import textwrap
import unittest
from pathlib import Path

from sorter.cli import main
from sorter.ledger import Ledger


def write_tree(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "project"
        self.root.mkdir()
        self.db = self.base / "index.db"
        write_tree(
            self.root,
            {
                "pkg/util.py": "def helper(value):\n    return value + 1\n",
                "pkg/core.py": """\
                    from .util import helper

                    def shared(value):
                        return helper(value)
                """,
                "pkg/other.py": """\
                    def shared(value):
                        return helper(value)
                """,
            },
        )

    def tearDown(self):
        self._tmp.cleanup()

    def run_cli(self, argv, expect_code=0):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if expect_code == 0:
                code = main(argv)
                self.assertEqual(code, 0)
            else:
                with self.assertRaises(SystemExit) as ctx:
                    main(argv)
                self.assertEqual(ctx.exception.code, expect_code)
                code = ctx.exception.code
        return code, out.getvalue(), err.getvalue()


class TestIndexCli(CliTestBase):
    def test_build_status_update_search_outline_dupes(self):
        _, out, _ = self.run_cli(
            ["index", "build", "--root", str(self.root), "--db", str(self.db)]
        )
        self.assertIn("indexed files=3 units=3 refs=3", out)

        _, out, _ = self.run_cli(
            ["index", "build", "--root", str(self.root), "--db", str(self.db), "--json"]
        )
        data = json.loads(out)
        self.assertEqual(data["files"], 3)
        self.assertEqual(data["units"], 3)
        self.assertEqual(data["refs"], 3)

        _, out, _ = self.run_cli(["index", "status", "--db", str(self.db)])
        self.assertIn("schema_version=2", out)
        self.assertIn("files=3 units=3 refs=3", out)

        _, out, _ = self.run_cli(
            ["index", "update", "--root", str(self.root), "--db", str(self.db)]
        )
        self.assertIn("updated up-to-date changed=0", out)

        (self.root / "new.py").write_text("def new_unit():\n    return 1\n", encoding="utf-8")
        _, out, _ = self.run_cli(
            ["index", "update", "--root", str(self.root), "--db", str(self.db), "--json"]
        )
        data = json.loads(out)
        self.assertTrue(data["rebuilt"])
        self.assertEqual((data["added"], data["modified"], data["removed"]), (1, 0, 0))

        _, out, _ = self.run_cli(["search", "shared", "--db", str(self.db)])
        self.assertIn("search results=", out)
        self.assertIn("function shared", out)

        _, out, _ = self.run_cli(
            ["search", "helper", "--db", str(self.db), "--kind", "function", "--json"]
        )
        data = json.loads(out)
        self.assertGreaterEqual(data["count"], 1)
        self.assertTrue(all(item["kind"] == "function" for item in data["results"]))

        _, out, _ = self.run_cli(
            ["outline", "pkg/core.py", "--db", str(self.db), "--json"]
        )
        data = json.loads(out)
        self.assertEqual(data["path"], "pkg/core.py")
        self.assertEqual(data["imports"][0]["target"], "pkg.util.helper")
        self.assertEqual([unit["qualname"] for unit in data["units"]], ["shared"])

        _, out, _ = self.run_cli(["dupes", "--db", str(self.db), "--json"])
        data = json.loads(out)
        self.assertGreaterEqual(len(data["groups"]), 1)

    def test_cli_errors_exit_2(self):
        _, _, err = self.run_cli(["index", "status", "--db", str(self.base / "missing.db")], 2)
        self.assertIn("index database not found", err)
        _, _, err = self.run_cli(["search", "x", "--db", str(self.db)], 2)
        self.assertIn("index database not found", err)
        self.run_cli(["index", "build", "--root", str(self.root), "--db", str(self.db)])
        _, _, err = self.run_cli(["search", "   ", "--db", str(self.db)], 2)
        self.assertIn("search query is empty", err)
        _, _, err = self.run_cli(["search", "x", "--db", str(self.db), "--lang", "rust"], 2)
        self.assertIn("only python is indexed", err)
        _, _, err = self.run_cli(["outline", "nope.py", "--db", str(self.db)], 2)
        self.assertIn("file not found in index", err)


class TestModulesCli(CliTestBase):
    def test_modules_plan_extract_and_dry_run(self):
        self.run_cli(["index", "build", "--root", str(self.root), "--db", str(self.db)])
        _, out, _ = self.run_cli(["modules", "plan", "1", "--db", str(self.db)])
        self.assertIn("module plan name=group-1", out)
        self.assertIn("units:", out)
        self.assertIn("files:", out)

        _, out, _ = self.run_cli(["modules", "plan", "1", "--db", str(self.db), "--json"])
        data = json.loads(out)
        self.assertIs(data["enabled"], False)
        self.assertEqual(data["name"], "group-1")

        dry_out = self.base / "dry-out"
        _, out, _ = self.run_cli(
            [
                "modules",
                "extract",
                "1",
                "--db",
                str(self.db),
                "--out",
                str(dry_out),
                "--dry-run",
            ]
        )
        self.assertIn("dry-run: no files written", out)
        self.assertFalse(dry_out.exists())

        real_out = self.base / "real-out"
        _, out, _ = self.run_cli(
            [
                "modules",
                "extract",
                "1",
                "--db",
                str(self.db),
                "--out",
                str(real_out),
                "--json",
            ]
        )
        data = json.loads(out)
        self.assertEqual(data["out"], str(real_out))
        self.assertIs(data["dry_run"], False)
        module_json = real_out / "module.json"
        self.assertTrue(module_json.is_file())
        self.assertTrue((real_out / "files" / "pkg" / "core.py").is_file())
        saved = json.loads(module_json.read_text(encoding="utf-8"))
        self.assertIs(saved["enabled"], False)

        _, _, err = self.run_cli(
            [
                "modules",
                "extract",
                "1",
                "--db",
                str(self.db),
                "--out",
                str(real_out),
            ],
            2,
        )
        self.assertIn("output directory is not empty", err)

    def test_modules_errors_exit_2(self):
        self.run_cli(["index", "build", "--root", str(self.root), "--db", str(self.db)])
        _, _, err = self.run_cli(["modules", "plan", "--db", str(self.db)], 2)
        self.assertIn("give exactly one of GROUP or --unit UNIT", err)
        _, _, err = self.run_cli(
            ["modules", "plan", "1", "--unit", "1", "--db", str(self.db)], 2
        )
        self.assertIn("give exactly one", err)
        _, _, err = self.run_cli(["modules", "plan", "99", "--db", str(self.db)], 2)
        self.assertIn("duplicate group 99 not found", err)
        _, _, err = self.run_cli(["modules", "plan", "--unit", "99", "--db", str(self.db)], 2)
        self.assertIn("unit 99 not found", err)


class TestRouteCli(CliTestBase):
    def setUp(self):
        super().setUp()
        self.manifests = self.base / "manifests"
        self.manifests.mkdir()
        (self.manifests / "demo.json").write_text(
            json.dumps(
                {
                    "target": "demo",
                    "slots": [
                        {"bin": "core", "match_symbols": ["Engine"]},
                        {"bin": "tests", "filename_patterns": ["test_*.py"]},
                        {"bin": "docs", "filename_patterns": ["README.md"]},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.hopper = self.base / "hopper"
        self.hopper.mkdir()
        (self.hopper / "good.py").write_text(
            "import sqlite3\n\nclass Engine:\n    pass\n", encoding="utf-8"
        )
        (self.hopper / "mystery.py").write_text("x = 1\n", encoding="utf-8")
        (self.hopper / "test_engine.py").write_text(
            "def test_nothing():\n    assert True\n", encoding="utf-8"
        )
        (self.hopper / "README.md").write_text("# demo docs\n", encoding="utf-8")
        cache = self.hopper / "__pycache__"
        cache.mkdir()
        (cache / "skip.py").write_text("x = 2\n", encoding="utf-8")
        self.ledger_root = self.base / "ledger"

    def test_dry_run_does_not_write_ledger_or_move_files(self):
        before = {p.name: p.read_bytes() for p in self.hopper.iterdir() if p.is_file()}
        _, out, _ = self.run_cli(
            [
                "route",
                str(self.hopper),
                "--root",
                str(self.ledger_root),
                "--manifests",
                str(self.manifests),
                "--dry-run",
                "--json",
            ]
        )
        data = json.loads(out)
        results = {Path(item["path"]).name: item for item in data["results"]}
        self.assertEqual(
            set(results),
            {"good.py", "mystery.py", "test_engine.py", "README.md"},
        )
        self.assertEqual(results["good.py"]["assigned_bin"], "bins/demo/core")
        self.assertEqual(results["good.py"]["gate_result"], "matched")
        self.assertEqual(results["test_engine.py"]["assigned_bin"], "bins/demo/tests")
        self.assertEqual(results["README.md"]["assigned_bin"], "bins/demo/docs")
        self.assertEqual(results["mystery.py"]["assigned_bin"], "quarantine/unslotted")
        self.assertTrue(all(item["recorded"] is False for item in data["results"]))
        self.assertFalse(self.ledger_root.exists())
        after = {p.name: p.read_bytes() for p in self.hopper.iterdir() if p.is_file()}
        self.assertEqual(before, after)

    def test_route_records_ledger_and_flags_duplicate_on_second_run(self):
        argv = [
            "route",
            str(self.hopper / "good.py"),
            "--root",
            str(self.ledger_root),
            "--manifests",
            str(self.manifests),
        ]
        _, out, _ = self.run_cli(argv)
        self.assertIn("matched bins/demo/core", out)
        self.assertTrue((self.hopper / "good.py").is_file())
        self.assertTrue((self.ledger_root / "sorter_ledger.db").is_file())
        with Ledger(self.ledger_root) as ledger:
            entries = ledger.all_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].assigned_bin, "bins/demo/core")

        _, out, _ = self.run_cli(argv)
        self.assertIn("quarantined quarantine/duplicates", out)
        with Ledger(self.ledger_root) as ledger:
            self.assertEqual(len(ledger.all_entries()), 1)

        conn = sqlite3.connect(str(self.ledger_root / "sorter_ledger.db"))
        try:
            count = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)

    def test_route_errors_exit_2(self):
        _, _, err = self.run_cli(
            [
                "route",
                str(self.hopper / "missing.py"),
                "--root",
                str(self.ledger_root),
                "--manifests",
                str(self.manifests),
            ],
            2,
        )
        self.assertIn("path not found", err)
        _, _, err = self.run_cli(
            [
                "route",
                str(self.hopper / "good.py"),
                "--root",
                str(self.ledger_root),
                "--manifests",
                str(self.base / "no-manifests"),
            ],
            2,
        )
        self.assertIn("manifest directory not found", err)


if __name__ == "__main__":
    unittest.main()
