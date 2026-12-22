import contextlib
import io
import json
import tempfile
import textwrap
import unittest
from pathlib import Path

from sorter.index import build_index
from sorter.similar import (
    DEFAULT_MIN_SCORE,
    REASON_EXACT,
    REASON_NEAR,
    REASON_NORMALIZED,
    SHINGLE_SIZE,
    find_duplicate_groups,
    find_duplicates,
    load_indexed_units,
    main,
    shingle_hashes,
    token_similarity,
)
from sorter.units import code_tokens


class SimilarityTestBase(unittest.TestCase):
    def _build(self, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "project"
        root.mkdir()
        for relative, text in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
        db_path = Path(tmp.name) / "sorter_index.db"
        build_index(root, db_path)
        return db_path


class TestShinglesAndScoring(unittest.TestCase):
    def test_five_token_shingles_are_hashed_windows(self):
        self.assertEqual(SHINGLE_SIZE, 5)
        tokens = ["a", "b", "c", "d", "e", "f"]
        hashes = shingle_hashes(tokens)
        self.assertEqual(len(hashes), 2)
        self.assertEqual(hashes, shingle_hashes(tokens))
        self.assertEqual(len(shingle_hashes(tokens[:5])), 1)
        self.assertEqual(shingle_hashes(tokens[:4]), set())
        self.assertNotEqual(hashes, shingle_hashes(["a", "b", "c", "d", "x"]))

    def test_invalid_shingle_size_is_rejected(self):
        with self.assertRaises(ValueError):
            shingle_hashes(["a"], size=0)

    def test_token_similarity_uses_sequence_matcher(self):
        self.assertEqual(token_similarity(["def", "a"], ["def", "a"]), 1.0)
        self.assertEqual(token_similarity(["def", "a"], ["def", "b"]), 0.5)
        self.assertAlmostEqual(
            token_similarity(
                ["def", "a", "(", ")", ":", "pass"],
                ["def", "b", "(", ")", ":", "pass"],
            ),
            10.0 / 12.0,
        )


class TestFindDuplicates(SimilarityTestBase):
    def test_normalized_duplicates_ignore_comments_and_layout(self):
        db_path = self._build(
            {
                "a.py": """\
                    def add(a, b):
                        # first copy
                        return a + b
                """,
                "b.py": """\
                    def add(a, b):
                        return a + b
                """,
                "c.py": """\
                    def add(a, b):
                        # a different comment
                        return a + b
                """,
            }
        )
        report = find_duplicates(db_path)
        self.assertEqual(report.units_scanned, 3)
        self.assertEqual(len(report.groups), 1)
        group = report.groups[0]
        self.assertEqual(group.reason, REASON_NORMALIZED)
        self.assertEqual(group.score, 1.0)
        self.assertEqual([unit.path for unit in group.members], ["a.py", "b.py", "c.py"])
        self.assertEqual(len({unit.normalized_sha256 for unit in group.members}), 1)
        self.assertGreater(len({unit.source_sha256 for unit in group.members}), 1)

    def test_exact_duplicates_have_exact_reason(self):
        source = """\
            def same(value):
                return value + 1
        """
        db_path = self._build({"one.py": source, "two.py": source})
        report = find_duplicates(db_path)
        self.assertEqual(len(report.groups), 1)
        group = report.groups[0]
        self.assertEqual(group.reason, REASON_EXACT)
        self.assertEqual(group.score, 1.0)
        self.assertEqual([unit.path for unit in group.members], ["one.py", "two.py"])

    def test_near_duplicates_use_shared_shingles_and_sequence_matcher(self):
        original = """\
            def clamp(value, cap):
                doubled = value * 2
                if doubled > cap:
                    return cap
                return doubled
        """
        changed = """\
            def clamp(value, cap):
                doubled = value * 2
                if doubled > cap:
                    return cap - 1
                return doubled
        """
        unrelated = """\
            def greet(name):
                return f"hello {name}"
        """
        db_path = self._build(
            {"orig.py": original, "near.py": changed, "other.py": unrelated}
        )
        expected_score = token_similarity(
            code_tokens(textwrap.dedent(original)),
            code_tokens(textwrap.dedent(changed)),
        )
        self.assertGreaterEqual(expected_score, DEFAULT_MIN_SCORE)
        self.assertLess(expected_score, 1.0)

        report = find_duplicates(db_path)
        self.assertEqual(report.units_scanned, 3)
        self.assertEqual(len(report.groups), 1)
        group = report.groups[0]
        self.assertEqual(group.reason, REASON_NEAR)
        self.assertAlmostEqual(group.score, expected_score)
        self.assertEqual([unit.path for unit in group.members], ["near.py", "orig.py"])

        strict = find_duplicates(db_path, min_score=expected_score + 0.01)
        self.assertEqual(strict.groups, ())

    def test_five_token_shingle_bucket_is_required_for_near_matches(self):
        left = "def a(): pass\n"
        right = "def b(): pass\n"
        left_tokens = code_tokens(left)
        right_tokens = code_tokens(right)
        self.assertEqual(shingle_hashes(left_tokens) & shingle_hashes(right_tokens), set())
        self.assertGreater(token_similarity(left_tokens, right_tokens), DEFAULT_MIN_SCORE)

        db_path = self._build({"a.py": left, "b.py": right})
        report = find_duplicates(db_path)
        self.assertEqual(report.groups, ())

    def test_units_shorter_than_five_tokens_do_not_crash(self):
        db_path = self._build({"a.py": "class A: pass\n", "b.py": "class B: pass\n"})
        units = load_indexed_units(db_path)
        self.assertEqual(len(units), 2)
        for unit in units:
            self.assertLess(len(code_tokens(unit.source)), SHINGLE_SIZE)
            self.assertEqual(shingle_hashes(code_tokens(unit.source)), set())
        self.assertEqual(find_duplicates(db_path).groups, ())

    def test_class_is_not_grouped_with_its_own_method(self):
        db_path = self._build(
            {
                "solo.py": """\
                    class Solo:
                        def run(self):
                            return 1
                """
            }
        )
        units = load_indexed_units(db_path)
        self.assertEqual(len(units), 2)
        self.assertEqual(find_duplicates(db_path).groups, ())

    def test_multiple_groups_have_stable_ids_and_order(self):
        db_path = self._build(
            {
                "exact_a.py": "def same():\n    return 1\n",
                "exact_b.py": "def same():\n    return 1\n",
                "norm_a.py": "def add(a, b):\n    # one\n    return a + b\n",
                "norm_b.py": "def add(a, b):\n    # two\n    return a + b\n",
                "near_a.py": (
                    "def clamp(value, cap):\n"
                    "    doubled = value * 2\n"
                    "    if doubled > cap:\n"
                    "        return cap\n"
                    "    return doubled\n"
                ),
                "near_b.py": (
                    "def clamp(value, cap):\n"
                    "    doubled = value * 2\n"
                    "    if doubled > cap:\n"
                    "        return cap - 1\n"
                    "    return doubled\n"
                ),
            }
        )
        report = find_duplicates(db_path)
        self.assertEqual([group.reason for group in report.groups], [
            REASON_EXACT,
            REASON_NORMALIZED,
            REASON_NEAR,
        ])
        self.assertEqual([group.group_id for group in report.groups], [1, 2, 3])
        self.assertEqual([len(group.members) for group in report.groups], [2, 2, 2])

    def test_search_is_read_only(self):
        db_path = self._build(
            {
                "a.py": "def add(a, b):\n    return a + b\n",
                "b.py": "def add(a, b):\n    return a + b\n",
            }
        )
        before = db_path.read_bytes()
        find_duplicates(db_path)
        self.assertEqual(db_path.read_bytes(), before)

    def test_validation_and_missing_database(self):
        with self.assertRaises(ValueError):
            find_duplicate_groups([], min_score=-0.1)
        with self.assertRaises(ValueError):
            find_duplicate_groups([], min_score=1.1)
        with self.assertRaises(ValueError):
            find_duplicate_groups([], min_score=float("nan"))
        with self.assertRaises(FileNotFoundError):
            find_duplicates("/does/not/exist/sorter_index.db")
        self.assertEqual(find_duplicate_groups([]).units_scanned, 0)


class TestSimilarCli(SimilarityTestBase):
    def test_cli_text_and_json_output(self):
        db_path = self._build(
            {
                "a.py": "def clamp(value):\n    return value + 1\n",
                "b.py": "def clamp(value):\n    return value + 2\n",
            }
        )
        text_out = io.StringIO()
        with contextlib.redirect_stdout(text_out):
            self.assertEqual(main(["--db", str(db_path)]), 0)
        output = text_out.getvalue()
        self.assertIn("duplicate groups=1", output)
        self.assertIn("reason=near", output)
        self.assertIn("a.py:1-2 function clamp", output)

        json_out = io.StringIO()
        with contextlib.redirect_stdout(json_out):
            self.assertEqual(main([str(db_path), "--json"]), 0)
        data = json.loads(json_out.getvalue())
        self.assertEqual(data["units_scanned"], 2)
        self.assertEqual(len(data["groups"]), 1)
        group = data["groups"][0]
        self.assertEqual(group["reason"], REASON_NEAR)
        self.assertEqual([member["path"] for member in group["members"]], ["a.py", "b.py"])
        self.assertNotIn("source", group["members"][0])

    def test_cli_reports_no_groups(self):
        db_path = self._build({"a.py": "def only_one():\n    return 1\n"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--db", str(db_path)]), 0)
        self.assertIn("no duplicate groups found", out.getvalue())

    def test_cli_rejects_bad_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.db"
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--db", str(missing)])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("index database not found", err.getvalue())

            db_path = Path(tmp) / "index.db"
            build_index(Path(tmp), db_path)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main(["--db", str(db_path), "--min-score", "1.5"])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("min_score must be between 0.0 and 1.0", err.getvalue())


if __name__ == "__main__":
    unittest.main()
