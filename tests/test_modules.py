import hashlib
import json
import tempfile
import textwrap
import unittest
from pathlib import Path

from sorter.index import build_index
from sorter.modules import (
    extract_module,
    format_plan,
    plan_module,
)
from sorter.similar import DEFAULT_MIN_SCORE


def write_tree(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")


class ModuleTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "project"
        self.root.mkdir()
        self.db_path = self.base / "index.db"

    def tearDown(self):
        self._tmp.cleanup()


class TestModulePlanning(ModuleTestBase):
    def _build_shared_project(self):
        write_tree(
            self.root,
            {
                "pkg/__init__.py": "",
                "pkg/util.py": """\
                    def helper(value):
                        return value + 1
                """,
                "pkg/core.py": """\
                    from .util import helper as h
                    import os

                    def shared(value):
                        print(os.getcwd())
                        return h(value)

                    def unrelated():
                        return 99
                """,
                "pkg/other.py": """\
                    def shared(value):
                        print(os.getcwd())
                        return h(value)
                """,
            },
        )
        build_index(self.root, self.db_path)

    def test_group_plan_follows_relative_import_alias_and_calls(self):
        self._build_shared_project()
        plan = plan_module(self.db_path, group_id=1, min_score=DEFAULT_MIN_SCORE)
        self.assertEqual(plan.name, "group-1")
        self.assertEqual(plan.seed_type, "group")
        self.assertEqual(plan.seed_group_id, 1)
        self.assertEqual(plan.seed_unit_id, 1)
        self.assertEqual(
            [(unit.path, unit.qualname) for unit in plan.units],
            [("pkg/core.py", "shared"), ("pkg/util.py", "helper")],
        )
        self.assertEqual(
            [(unit.path, unit.qualname) for unit in plan.duplicate_origins],
            [("pkg/other.py", "shared")],
        )
        self.assertEqual([item.path for item in plan.files], ["pkg/core.py", "pkg/util.py"])
        self.assertEqual([item.output_path for item in plan.files], [
            "files/pkg/core.py",
            "files/pkg/util.py",
        ])
        resolved = {(item.kind, item.target, item.to_qualname) for item in plan.resolved}
        self.assertIn(("import", "pkg.util.helper", "helper"), resolved)
        self.assertIn(("call", "pkg.util.helper", "helper"), resolved)
        external = {(item.kind, item.target, item.reason) for item in plan.external}
        self.assertIn(("import", "os", "not found"), external)
        self.assertIn(("call", "print", "not found"), external)
        self.assertIn(("call", "os.getcwd", "not found"), external)
        self.assertNotIn("unrelated", [unit.qualname for unit in plan.units])

        data = plan.to_dict()
        self.assertIs(data["enabled"], False)
        self.assertEqual(data["dependencies"]["external"], [
            item.to_dict() for item in plan.external
        ])
        self.assertEqual(plan, plan_module(self.db_path, group_id=1))

    def test_plan_for_unknown_group_or_bad_arguments(self):
        self._build_shared_project()
        with self.assertRaises(ValueError):
            plan_module(self.db_path, group_id=99)
        with self.assertRaises(ValueError):
            plan_module(self.db_path)
        with self.assertRaises(ValueError):
            plan_module(self.db_path, group_id=1, unit_id=1)
        with self.assertRaises(ValueError):
            plan_module(self.db_path, unit_id=1, min_score=1.5)

    def test_class_plan_expands_method_calls_and_avoids_overlapping_slices(self):
        write_tree(
            self.root,
            {
                "engine.py": """\
                    class Engine:
                        def run(self):
                            return self.step()

                        def step(self):
                            return 2
                """
            },
        )
        build_index(self.root, self.db_path)
        plan = plan_module(self.db_path, unit_id=1)
        self.assertEqual(plan.name, "unit-1-Engine")
        self.assertEqual(
            [(unit.kind, unit.qualname) for unit in plan.units],
            [("class", "Engine"), ("method", "Engine.step")],
        )
        self.assertEqual(len(plan.files), 1)
        self.assertEqual(plan.files[0].unit_ids, (1,))
        engine_source = (self.root / "engine.py").read_text(encoding="utf-8")
        self.assertEqual(plan.files[0].content, engine_source)
        resolved = {(item.kind, item.target, item.to_qualname) for item in plan.resolved}
        self.assertIn(("call", "self.step", "Engine.step"), resolved)

    def test_method_seed_keeps_exact_method_slices(self):
        write_tree(
            self.root,
            {
                "engine.py": """\
                    class Engine:
                        def run(self):
                            return self.step()

                        def step(self):
                            return 2
                """
            },
        )
        build_index(self.root, self.db_path)
        units = {}
        from sorter.similar import load_indexed_units

        for unit in load_indexed_units(self.db_path):
            units[unit.qualname] = unit
        plan = plan_module(self.db_path, unit_id=units["Engine.run"].unit_id)
        self.assertEqual(
            [(unit.kind, unit.qualname) for unit in plan.units],
            [("method", "Engine.run"), ("method", "Engine.step")],
        )
        content = plan.files[0].content
        self.assertTrue(content.startswith(units["Engine.run"].source))
        self.assertIn(units["Engine.step"].source, content)
        self.assertEqual(
            plan.files[0].sha256,
            hashlib.sha256(content.encode("utf-8")).hexdigest(),
        )

    def test_unique_global_call_resolves_and_ambiguous_call_is_external(self):
        write_tree(
            self.root,
            {
                "a.py": """\
                    def caller():
                        return helper()
                """,
                "b.py": """\
                    def helper():
                        return 1
                """,
            },
        )
        build_index(self.root, self.db_path)
        plan = plan_module(self.db_path, unit_id=1)
        self.assertIn(
            ("call", "helper", "helper"),
            {(item.kind, item.target, item.to_qualname) for item in plan.resolved},
        )
        self.assertEqual(plan.external, ())

        write_tree(
            self.root,
            {"c.py": "def helper():\n    return 2\n"},
        )
        build_index(self.root, self.db_path)
        plan = plan_module(self.db_path, unit_id=1)
        self.assertIn(
            ("call", "helper", "ambiguous"),
            {(item.kind, item.target, item.reason) for item in plan.external},
        )
        self.assertNotIn("helper", [unit.qualname for unit in plan.units])

    def test_imports_of_unitless_files_resolve_to_file_dependencies(self):
        write_tree(
            self.root,
            {
                "pkg/consts.py": "LIMIT = 3\n",
                "pkg/a.py": """\
                    import pkg.consts
                    from pkg.consts import LIMIT

                    def f():
                        return LIMIT
                """,
            },
        )
        build_index(self.root, self.db_path)
        plan = plan_module(self.db_path, unit_id=1)
        self.assertEqual([unit.qualname for unit in plan.units], ["f"])
        file_deps = {item.target: item.to_file for item in plan.resolved if item.to_file}
        self.assertEqual(file_deps.get("pkg.consts"), "pkg/consts.py")
        self.assertEqual(file_deps.get("pkg.consts.LIMIT"), "pkg/consts.py")
        self.assertEqual(plan.external, ())


class TestModuleExtraction(ModuleTestBase):
    def setUp(self):
        super().setUp()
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
        build_index(self.root, self.db_path)
        self.plan = plan_module(self.db_path, group_id=1)

    def test_dry_run_writes_nothing(self):
        out = self.base / "dry-out"
        self.assertEqual(extract_module(self.plan, out, dry_run=True), [])
        self.assertFalse(out.exists())

    def test_extract_writes_only_under_out_and_keeps_originals(self):
        originals = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*.py")
        }
        out = self.base / "module-out"
        written = extract_module(self.plan, out)
        self.assertEqual(
            sorted(path.relative_to(out).as_posix() for path in written),
            ["files/pkg/core.py", "files/pkg/util.py", "module.json"],
        )
        for relative, data in originals.items():
            self.assertEqual((self.root / relative).read_bytes(), data)
        data = json.loads((out / "module.json").read_text(encoding="utf-8"))
        self.assertIs(data["enabled"], False)
        self.assertEqual(data["name"], "group-1")
        self.assertEqual(data["seed"]["group_id"], 1)
        self.assertEqual(len(data["units"]), 2)
        self.assertEqual(len(data["files"]), 2)
        for item in data["files"]:
            written_file = out / item["output_path"]
            self.assertTrue(written_file.is_file())
            self.assertEqual(
                hashlib.sha256(written_file.read_bytes()).hexdigest(),
                item["sha256"],
            )
        extracted_core = (out / "files" / "pkg" / "core.py").read_text(encoding="utf-8")
        self.assertEqual(
            extracted_core,
            "def shared(value):\n    return helper(value)\n",
        )
        self.assertNotIn("def helper", extracted_core)
        extracted_util = (out / "files" / "pkg" / "util.py").read_text(encoding="utf-8")
        self.assertEqual(extracted_util, "def helper(value):\n    return value + 1\n")

    def test_extract_refuses_non_empty_output(self):
        out = self.base / "module-out"
        extract_module(self.plan, out)
        with self.assertRaises(FileExistsError):
            extract_module(self.plan, out)
        empty = self.base / "empty-out"
        empty.mkdir()
        self.assertTrue(extract_module(self.plan, empty))

    def test_format_plan_mentions_key_sections(self):
        text = format_plan(self.plan)
        self.assertIn("module plan name=group-1", text)
        self.assertIn("units:", text)
        self.assertIn("files:", text)
        self.assertIn("resolved dependencies:", text)


if __name__ == "__main__":
    unittest.main()
