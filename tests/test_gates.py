import tempfile
import unittest
from pathlib import Path

from sorter.gates import (
    GateResult,
    gate1_dedup,
    gate2_classify,
    gate3_route,
    route_file,
    QUARANTINE_DUPLICATES,
    QUARANTINE_SYNTAX_BROKEN,
    QUARANTINE_THIRD_PARTY,
    QUARANTINE_UNSLOTTED,
)
from sorter.ledger import Ledger

MOLT_MANIFEST = {
    "target": "molt-engines",
    "slots": [
        {
            "bin": "core",
            "match_symbols": ["Engine", "Judge", "run_ring"],
            "match_imports": ["sqlite3", "hashlib"],
        },
        {"bin": "tests", "filename_patterns": ["test_*.py"]},
        {"bin": "docs", "filename_patterns": ["README.md"]},
    ],
}


class TestGate1Dedup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self._tmp.name))

    def tearDown(self):
        self.ledger.close()
        self._tmp.cleanup()

    def test_new_sha_passes_through(self):
        self.assertIsNone(gate1_dedup("brandnew", self.ledger))

    def test_known_sha_is_quarantined_as_duplicate(self):
        self.ledger.record("seen", "/orig/path.py", 10, "matched", "bins/x/core", "first pass")
        result = gate1_dedup("seen", self.ledger)
        self.assertIsNotNone(result)
        self.assertEqual(result.assigned_bin, QUARANTINE_DUPLICATES)
        self.assertEqual(result.gate_result, "quarantined")

    def test_same_filename_different_hash_is_not_a_duplicate(self):
        self.ledger.record("v1hash", "/x/engine.py", 10, "matched", "bins/x/core", "v1")
        # different content, different sha -- same filename -- must pass gate 1
        self.assertIsNone(gate1_dedup("v2hash", self.ledger))


class TestGate2Classify(unittest.TestCase):
    def test_syntax_broken_python_is_terminal(self):
        broken = "def f(:\n    pass"
        result, target, m_bin = gate2_classify("broken.py", broken, {"molt-engines": MOLT_MANIFEST})
        self.assertIsNotNone(result)
        self.assertEqual(result.assigned_bin, QUARANTINE_SYNTAX_BROKEN)
        self.assertIsNone(target)

    def test_matching_symbols_score_against_manifest(self):
        src = "import sqlite3\n\nclass Engine:\n    def run_ring(self):\n        pass\n"
        result, target, m_bin = gate2_classify("engine.py", src, {"molt-engines": MOLT_MANIFEST})
        self.assertIsNone(result)  # not terminal
        self.assertEqual(target, "molt-engines")
        self.assertEqual(m_bin, "core")

    def test_test_filename_matches_tests_slot(self):
        src = "def test_nothing():\n    assert True\n"
        result, target, m_bin = gate2_classify("test_engine.py", src, {"molt-engines": MOLT_MANIFEST})
        self.assertEqual(target, "molt-engines")
        self.assertEqual(m_bin, "tests")

    def test_no_match_returns_none_target(self):
        src = "x = 1\n"
        result, target, m_bin = gate2_classify("mystery.py", src, {"molt-engines": MOLT_MANIFEST})
        self.assertIsNone(result)
        self.assertIsNone(target)

    def test_import_from_syntax_counts_toward_imports(self):
        src = "from sqlite3 import connect\n\nclass Engine:\n    pass\n"
        result, target, m_bin = gate2_classify("engine2.py", src, {"molt-engines": MOLT_MANIFEST})
        self.assertIsNone(result)
        self.assertEqual(target, "molt-engines")
        self.assertEqual(m_bin, "core")

    def test_text_file_matches_via_keyword_pattern(self):
        manifest = {
            "target": "molt-engines",
            "slots": [{"bin": "core", "keyword_patterns": ["molt-engines-keyword"]}],
        }
        result, target, m_bin = gate2_classify(
            "notes.json", '{"desc": "molt-engines-keyword appears here"}', {"molt-engines": manifest}
        )
        self.assertIsNone(result)
        self.assertEqual(target, "molt-engines")
        self.assertEqual(m_bin, "core")

    def test_text_file_matches_via_filename_pattern(self):
        result, target, m_bin = gate2_classify(
            "README.md", "some molt-engines readme content", {"molt-engines": MOLT_MANIFEST}
        )
        self.assertIsNone(result)
        self.assertEqual(target, "molt-engines")
        self.assertEqual(m_bin, "docs")


class TestGate3Route(unittest.TestCase):
    def test_no_target_quarantines_unslotted(self):
        result = gate3_route("mystery.py", None, None)
        self.assertEqual(result.assigned_bin, QUARANTINE_UNSLOTTED)
        self.assertEqual(result.gate_result, "quarantined")

    def test_third_party_marker_overrides_everything(self):
        result = gate3_route("Adala/some_module.py", "molt-engines", "core")
        self.assertEqual(result.assigned_bin, QUARANTINE_THIRD_PARTY)

    def test_matched_target_with_bin_routes_to_bins(self):
        result = gate3_route("engine.py", "molt-engines", "core")
        self.assertEqual(result.assigned_bin, "bins/molt-engines/core")
        self.assertEqual(result.gate_result, "matched")

    def test_matched_target_no_bin_falls_back_on_filename_heuristic(self):
        result = gate3_route("test_foo.py", "molt-engines", None)
        self.assertEqual(result.assigned_bin, "bins/molt-engines/tests")

        result2 = gate3_route("notes.md", "molt-engines", None)
        self.assertEqual(result2.assigned_bin, "bins/molt-engines/docs")

        result3 = gate3_route("plain.py", "molt-engines", None)
        self.assertEqual(result3.assigned_bin, "bins/molt-engines/core")


class TestRouteFileIntegration(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self._tmp.name))
        self.manifests = {"molt-engines": MOLT_MANIFEST}

    def tearDown(self):
        self.ledger.close()
        self._tmp.cleanup()

    def test_full_pipeline_new_matching_file(self):
        src = "import sqlite3\nclass Engine:\n    def run_ring(self):\n        pass\n"
        result = route_file("hash1", "engine.py", src, self.ledger, self.manifests)
        self.assertEqual(result.assigned_bin, "bins/molt-engines/core")
        self.assertEqual(result.gate_result, "matched")

    def test_full_pipeline_duplicate_short_circuits_before_gate2(self):
        self.ledger.record("hash1", "/already/here.py", 1, "matched", "bins/x/core", "r")
        # even syntactically broken garbage should be caught as a dup before
        # gate 2 ever tries to parse it
        result = route_file("hash1", "whatever.py", "def f(:", self.ledger, self.manifests)
        self.assertEqual(result.assigned_bin, QUARANTINE_DUPLICATES)

    def test_full_pipeline_unslotted(self):
        result = route_file("hash2", "mystery.py", "x = 1\n", self.ledger, self.manifests)
        self.assertEqual(result.assigned_bin, QUARANTINE_UNSLOTTED)

    def test_full_pipeline_syntax_broken_after_passing_gate1(self):
        # new sha (passes gate 1), broken python (gate 2 should short-circuit route_file)
        result = route_file("freshhash", "broken2.py", "def f(:", self.ledger, self.manifests)
        self.assertEqual(result.assigned_bin, QUARANTINE_SYNTAX_BROKEN)


if __name__ == "__main__":
    unittest.main()


class TestGatePerturbations(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self._tmp.name))

    def tearDown(self):
        self.ledger.close()
        self._tmp.cleanup()

    def test_misleading_directory_name_does_not_force_match(self):
        res = route_file(
            "sha_muse_1",
            "/data/data/com.termux/files/home/Musement/muse_sim_v2.md",
            "Wren: scan, index, propose. NOT move, NOT delete.",
            self.ledger,
            {"molt-engines": MOLT_MANIFEST},
        )
        self.assertEqual(res.gate_result, "quarantined")
        self.assertEqual(res.assigned_bin, QUARANTINE_UNSLOTTED)

    def test_perturbation_flips_match_when_manifest_symbol_is_present(self):
        base_code = "def helper():\n    return 1\n"
        perturbed_code = "import sqlite3\n\nclass Judge:\n    def score(self):\n        return 1\n"
        r1 = route_file("sha_p1", "misc_name.py", base_code, self.ledger, {"molt-engines": MOLT_MANIFEST})
        r2 = route_file("sha_p2", "misc_name.py", perturbed_code, self.ledger, {"molt-engines": MOLT_MANIFEST})
        self.assertEqual(r1.assigned_bin, QUARANTINE_UNSLOTTED)
        self.assertEqual(r2.gate_result, "matched")
        self.assertEqual(r2.assigned_bin, "bins/molt-engines/core")

    def test_perturbation_broken_syntax_overrides_matching_filename(self):
        broken_test = "def test_broken(:\n    pass\n"
        res = route_file(
            "sha_brk_test",
            "test_engine.py",
            broken_test,
            self.ledger,
            {"molt-engines": MOLT_MANIFEST},
        )
        self.assertEqual(res.gate_result, "quarantined")
        self.assertEqual(res.assigned_bin, QUARANTINE_SYNTAX_BROKEN)
