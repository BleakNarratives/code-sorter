import contextlib
import hashlib
import io
import sqlite3
import tempfile
import textwrap
import unittest
from pathlib import Path

from sorter.index import (
    DEFAULT_DB_NAME,
    SCHEMA_VERSION,
    build_index,
    decode_python_bytes,
    main,
    outline_file,
    read_index_status,
    search_units,
    update_index,
)
from sorter.units import extract_units


class TestIndexBuild(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        self.db_path = Path(self._tmp.name) / "out" / "sorter_index.db"
        self._write_project()

    def tearDown(self):
        self._tmp.cleanup()

    def _write_project(self):
        pkg = self.root / "pkg"
        pkg.mkdir()
        (pkg / "engine.py").write_text(
            textwrap.dedent(
                """\
                class Engine:
                    \"\"\"Contains a unique_zebra marker.\"\"\"

                    def run_ring(self, value):
                        return value + 1

                    @staticmethod
                    def helper():
                        return "zebra"
                """
            ),
            encoding="utf-8",
        )
        (self.root / "maths.py").write_text(
            "def add(a, b):\n    return a + b\n",
            encoding="utf-8",
        )
        (self.root / "broken.py").write_text(
            "def broken(:\n    pass\n",
            encoding="utf-8",
        )
        (self.root / "README.md").write_text("# docs\n", encoding="utf-8")
        (self.root / "notes.txt").write_text("not python\n", encoding="utf-8")
        cache = self.root / "__pycache__"
        cache.mkdir()
        (cache / "ignored.py").write_text("def ignored():\n    pass\n", encoding="utf-8")
        hidden = self.root / "venv" / "lib"
        hidden.mkdir(parents=True)
        (hidden / "ignored2.py").write_text("def ignored2():\n    pass\n", encoding="utf-8")

    def _connect(self):
        conn = sqlite3.connect(str(self.db_path))
        self.addCleanup(conn.close)
        return conn

    def test_build_index_records_files_units_and_meta(self):
        stats = build_index(self.root, self.db_path)
        self.assertTrue(self.db_path.is_file())
        self.assertEqual(stats.files, 3)
        self.assertEqual(stats.units, 4)
        self.assertEqual(stats.parse_errors, 1)
        self.assertEqual(stats.root, str(self.root.resolve()))
        self.assertEqual(stats.db_path, str(self.db_path))

        conn = self._connect()
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        self.assertEqual(meta["schema_version"], str(SCHEMA_VERSION))
        self.assertEqual(meta["root"], str(self.root.resolve()))

        rows = conn.execute(
            "SELECT path, unit_count, parse_error, line_count, size, sha256 "
            "FROM files ORDER BY path"
        ).fetchall()
        self.assertEqual([row[0] for row in rows], ["broken.py", "maths.py", "pkg/engine.py"])

        broken = rows[0]
        self.assertEqual(broken[1], 0)
        self.assertIsNotNone(broken[2])
        self.assertIn("SyntaxError", broken[2])

        maths = rows[1]
        self.assertEqual(maths[1], 1)
        self.assertIsNone(maths[2])
        self.assertEqual(maths[3], 2)
        maths_raw = (self.root / "maths.py").read_bytes()
        self.assertEqual(maths[4], len(maths_raw))
        self.assertEqual(maths[5], hashlib.sha256(maths_raw).hexdigest())

        engine = rows[2]
        self.assertEqual(engine[1], 3)
        self.assertIsNone(engine[2])

    def test_units_table_matches_extracted_units(self):
        build_index(self.root, self.db_path)
        conn = self._connect()
        rows = conn.execute(
            """
            SELECT f.path, u.kind, u.name, u.qualname, u.start_line, u.end_line,
                   u.is_async, u.source, u.source_sha256, u.normalized_sha256,
                   u.token_count
            FROM units AS u
            JOIN files AS f ON f.id = u.file_id
            ORDER BY f.path, u.start_line, u.id
            """
        ).fetchall()

        source = (self.root / "pkg" / "engine.py").read_text(encoding="utf-8")
        engine_units = extract_units(source, filename="pkg/engine.py")
        maths_unit = extract_units("def add(a, b):\n    return a + b\n", filename="maths.py")[0]
        expected = [
            (
                "maths.py",
                maths_unit.kind,
                maths_unit.name,
                maths_unit.qualname,
                maths_unit.start_line,
                maths_unit.end_line,
                int(maths_unit.is_async),
                maths_unit.source,
                maths_unit.source_sha256,
                maths_unit.normalized_sha256,
                maths_unit.token_count,
            )
        ] + [
            (
                "pkg/engine.py",
                unit.kind,
                unit.name,
                unit.qualname,
                unit.start_line,
                unit.end_line,
                int(unit.is_async),
                unit.source,
                unit.source_sha256,
                unit.normalized_sha256,
                unit.token_count,
            )
            for unit in engine_units
        ]
        self.assertEqual(rows, expected)
        self.assertEqual([row[3] for row in rows], ["add", "Engine", "Engine.run_ring", "Engine.helper"])
        self.assertEqual(rows[3][6], 0)
        self.assertIn("@staticmethod", rows[3][7])

    def test_fts_table_indexes_names_qualnames_and_source(self):
        build_index(self.root, self.db_path)
        conn = self._connect()

        def search(term):
            return [
                row[0]
                for row in conn.execute(
                    """
                    SELECT u.qualname
                    FROM units_fts
                    JOIN units AS u ON u.id = units_fts.rowid
                    WHERE units_fts MATCH ?
                    ORDER BY u.qualname
                    """,
                    (term,),
                )
            ]

        self.assertEqual(search("unique_zebra"), ["Engine"])
        self.assertEqual(search("run_ring"), ["Engine", "Engine.run_ring"])
        self.assertEqual(search("add"), ["add"])

    def test_rebuild_replaces_old_rows(self):
        build_index(self.root, self.db_path)
        (self.root / "maths.py").unlink()
        (self.root / "new_unit.py").write_text(
            "async def wait_for():\n    return 1\n",
            encoding="utf-8",
        )
        stats = build_index(self.root, self.db_path)
        self.assertEqual(stats.files, 3)
        self.assertEqual(stats.units, 4)

        conn = self._connect()
        paths = [row[0] for row in conn.execute("SELECT path FROM files ORDER BY path")]
        self.assertEqual(paths, ["broken.py", "new_unit.py", "pkg/engine.py"])
        old = conn.execute("SELECT COUNT(*) FROM units WHERE qualname = 'add'").fetchone()[0]
        self.assertEqual(old, 0)
        new = conn.execute(
            "SELECT qualname, is_async FROM units WHERE qualname = 'wait_for'"
        ).fetchone()
        self.assertEqual(new, ("wait_for", 1))

    def test_coding_cookie_file_is_decoded(self):
        latin = self.root / "latin.py"
        latin.write_bytes(
            b"# -*- coding: latin-1 -*-\n"
            b"def greet():\n"
            b"    return 'caf\xe9'\n"
        )
        build_index(self.root, self.db_path)
        conn = self._connect()
        row = conn.execute(
            """
            SELECT f.path, f.parse_error, u.source
            FROM files AS f
            JOIN units AS u ON u.file_id = f.id
            WHERE f.path = 'latin.py'
            """
        ).fetchone()
        self.assertEqual(row[0], "latin.py")
        self.assertIsNone(row[1])
        self.assertIn("caf\u00e9", row[2])
        self.assertEqual(decode_python_bytes(b"x = 1\n"), "x = 1\n")

    def test_extra_excluded_dirs_are_skipped(self):
        extra = self.root / "vendor"
        extra.mkdir()
        (extra / "skipme.py").write_text("def skipme():\n    pass\n", encoding="utf-8")
        stats = build_index(self.root, self.db_path, extra_excluded_dirs=["vendor"])
        self.assertEqual(stats.files, 3)
        self.assertEqual(stats.units, 4)

    def test_sidecar_and_temp_files_are_cleaned_up(self):
        build_index(self.root, self.db_path)
        leftovers = [p.name for p in self.db_path.parent.iterdir() if p.name != self.db_path.name]
        self.assertEqual(leftovers, [])

    def test_missing_root_does_not_replace_existing_index(self):
        build_index(self.root, self.db_path)
        before = self.db_path.read_bytes()
        with self.assertRaises(NotADirectoryError):
            build_index(self.root / "does-not-exist", self.db_path)
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_database_integrity_and_foreign_keys(self):
        build_index(self.root, self.db_path)
        conn = self._connect()
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])


class TestIndexCli(unittest.TestCase):
    def test_main_builds_default_db_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main([str(root)])
            self.assertEqual(code, 0)
            db_path = root / DEFAULT_DB_NAME
            self.assertTrue(db_path.is_file())
            self.assertIn("files=1 units=1 parse_errors=0", out.getvalue())
            conn = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(conn.execute("SELECT path FROM files").fetchall(), [("sample.py",)])
            finally:
                conn.close()

    def test_main_rejects_missing_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main([str(Path(tmp) / "missing")])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("not a directory", err.getvalue())


class TestRefsAndSchemaV2(unittest.TestCase):
    def test_refs_are_stored_for_imports_calls_and_bases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            (root / "pkg").mkdir(parents=True)
            (root / "pkg" / "b.py").write_text(
                "def helper():\n    return 1\n", encoding="utf-8"
            )
            (root / "pkg" / "a.py").write_text(
                textwrap.dedent(
                    """\
                    import os
                    from pkg.b import helper

                    class Base:
                        pass

                    class Engine(Base):
                        def run(self):
                            return helper() + self.step()

                        def step(self):
                            return len([])
                    """
                ),
                encoding="utf-8",
            )
            db_path = Path(tmp) / "index.db"
            stats = build_index(root, db_path)
            self.assertEqual(SCHEMA_VERSION, 2)
            self.assertEqual(stats.refs, 6)
            conn = sqlite3.connect(str(db_path))
            try:
                rows = conn.execute(
                    """
                    SELECT f.path, u.qualname, r.kind, r.target_name
                    FROM refs AS r
                    JOIN files AS f ON f.id = r.file_id
                    LEFT JOIN units AS u ON u.id = r.src_unit
                    """
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(
                set(rows),
                {
                    ("pkg/a.py", None, "import", "os"),
                    ("pkg/a.py", None, "import", "pkg.b.helper"),
                    ("pkg/a.py", "Engine", "base", "Base"),
                    ("pkg/a.py", "Engine.run", "call", "pkg.b.helper"),
                    ("pkg/a.py", "Engine.run", "call", "self.step"),
                    ("pkg/a.py", "Engine.step", "call", "len"),
                },
            )

    def test_parse_failed_file_has_no_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            (root / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
            db_path = Path(tmp) / "index.db"
            stats = build_index(root, db_path)
            self.assertEqual(stats.parse_errors, 1)
            self.assertEqual(stats.refs, 0)


class TestIndexUpdateAndStatus(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        self.db_path = Path(self._tmp.name) / "index.db"
        (self.root / "a.py").write_text(
            "import os\n\ndef alpha():\n    return 1\n", encoding="utf-8"
        )
        (self.root / "b.py").write_text(
            "def beta():\n    return 2\n", encoding="utf-8"
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_update_unchanged_leaves_database_untouched(self):
        build_index(self.root, self.db_path)
        before = self.db_path.read_bytes()
        stats = update_index(self.root, self.db_path)
        self.assertFalse(stats.rebuilt)
        self.assertEqual(stats.changed, 0)
        self.assertEqual(stats.files, 2)
        self.assertEqual(stats.units, 2)
        self.assertEqual(stats.refs, 1)
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_update_rebuilds_on_add_modify_remove(self):
        build_index(self.root, self.db_path)
        (self.root / "a.py").write_text(
            "import os\nimport json\n\ndef alpha():\n    return 3\n", encoding="utf-8"
        )
        (self.root / "b.py").unlink()
        (self.root / "c.py").write_text(
            "def gamma():\n    return 4\n", encoding="utf-8"
        )
        stats = update_index(self.root, self.db_path)
        self.assertTrue(stats.rebuilt)
        self.assertEqual((stats.added, stats.modified, stats.removed), (1, 1, 1))
        self.assertEqual(stats.changed, 3)
        conn = sqlite3.connect(str(self.db_path))
        try:
            paths = [row[0] for row in conn.execute("SELECT path FROM files ORDER BY path")]
        finally:
            conn.close()
        self.assertEqual(paths, ["a.py", "c.py"])
        self.assertEqual(read_index_status(self.db_path).refs, 2)

    def test_update_rebuilds_old_schema_index(self):
        build_index(self.root, self.db_path)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
            conn.commit()
        finally:
            conn.close()
        stats = update_index(self.root, self.db_path)
        self.assertTrue(stats.rebuilt)
        self.assertEqual(read_index_status(self.db_path).schema_version, SCHEMA_VERSION)

    def test_status_reports_counts_and_validates_database(self):
        build_index(self.root, self.db_path)
        status = read_index_status(self.db_path)
        self.assertEqual(status.schema_version, SCHEMA_VERSION)
        self.assertEqual(status.files, 2)
        self.assertEqual(status.units, 2)
        self.assertEqual(status.refs, 1)
        self.assertEqual(status.parse_errors, 0)
        self.assertGreater(status.size_bytes, 0)
        with self.assertRaises(FileNotFoundError):
            read_index_status(Path(self._tmp.name) / "missing.db")
        bad = Path(self._tmp.name) / "bad.db"
        bad.write_text("not sqlite", encoding="utf-8")
        with self.assertRaises(ValueError):
            read_index_status(bad)


class TestSearchAndOutline(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "project"
        (self.root / "pkg").mkdir(parents=True)
        (self.root / "pkg" / "a.py").write_text(
            textwrap.dedent(
                """\
                import os
                from pkg.b import helper

                class Engine:
                    \"\"\"Unique marker alpha_zebra.\"\"\"

                    def run_ring(self):
                        return helper() + len([])

                def lonely(value):
                    return value + 1
                """
            ),
            encoding="utf-8",
        )
        (self.root / "pkg" / "b.py").write_text(
            "def helper():\n    return 5\n", encoding="utf-8"
        )
        self.db_path = Path(self._tmp.name) / "index.db"
        build_index(self.root, self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_search_units_and_kind_filter(self):
        before = self.db_path.read_bytes()
        results = search_units(self.db_path, "alpha_zebra")
        self.assertEqual([(unit.kind, unit.qualname) for unit in results], [("class", "Engine")])
        results = search_units(self.db_path, "run_ring")
        self.assertIn("Engine.run_ring", [unit.qualname for unit in results])
        functions = search_units(self.db_path, "helper", kind="function")
        self.assertIn("helper", [unit.qualname for unit in functions])
        self.assertTrue(all(unit.kind == "function" for unit in functions))
        limited = search_units(self.db_path, "helper", limit=1)
        self.assertEqual(len(limited), 1)
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_search_validation(self):
        with self.assertRaises(ValueError):
            search_units(self.db_path, "   ")
        with self.assertRaises(ValueError):
            search_units(self.db_path, "helper", lang="rust")
        with self.assertRaises(ValueError):
            search_units(self.db_path, "helper", kind="module")
        with self.assertRaises(ValueError):
            search_units(self.db_path, "helper", limit=0)
        with self.assertRaises(FileNotFoundError):
            search_units(Path(self._tmp.name) / "missing.db", "helper")

    def test_outline_lists_imports_and_units_in_order(self):
        before = self.db_path.read_bytes()
        outline = outline_file(self.db_path, "pkg/a.py")
        self.assertEqual(outline.path, "pkg/a.py")
        self.assertIsNone(outline.parse_error)
        self.assertEqual(
            [(item["target"], item["line"]) for item in outline.imports],
            [("os", 1), ("pkg.b.helper", 2)],
        )
        self.assertEqual(
            [(unit.kind, unit.qualname) for unit in outline.units],
            [("class", "Engine"), ("method", "Engine.run_ring"), ("function", "lonely")],
        )
        self.assertEqual(outline_file(self.db_path, str(self.root / "pkg" / "a.py")).path, "pkg/a.py")
        self.assertEqual(self.db_path.read_bytes(), before)
        with self.assertRaises(FileNotFoundError):
            outline_file(self.db_path, "pkg/missing.py")


if __name__ == "__main__":
    unittest.main()
