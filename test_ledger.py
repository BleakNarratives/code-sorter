import json
import tempfile
import unittest
from pathlib import Path

from sorter.ledger import Ledger


class TestLedger(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ledger = Ledger(self.root)

    def tearDown(self):
        self.ledger.close()
        self._tmp.cleanup()

    def test_record_creates_db_and_jsonl(self):
        self.assertTrue((self.root / "sorter_ledger.db").exists())
        entry = self.ledger.record(
            sha256="abc123", source_path="/foo/bar.py", size=42,
            gate_result="matched", assigned_bin="modmind", reason="ast match",
        )
        self.assertEqual(entry.sha256, "abc123")
        self.assertTrue((self.root / "sorter_events.jsonl").exists())

    def test_jsonl_line_round_trips(self):
        self.ledger.record("deadbeef", "/x.py", 10, "matched", "molt", "dup check")
        lines = (self.root / "sorter_events.jsonl").read_text().strip().splitlines()
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(payload["sha256"], "deadbeef")
        self.assertEqual(payload["assigned_bin"], "molt")

    def test_get_by_sha256_roundtrip(self):
        self.ledger.record("cafef00d", "/y.ts", 5, "matched", "quarantine", "no match")
        got = self.ledger.get_by_sha256("cafef00d")
        self.assertIsNotNone(got)
        self.assertEqual(got.source_path, "/y.ts")

    def test_get_by_sha256_missing_returns_none(self):
        self.assertIsNone(self.ledger.get_by_sha256("nonexistent"))

    def test_record_upserts_on_same_sha(self):
        self.ledger.record("same", "/first.py", 1, "matched", "a", "first")
        self.ledger.record("same", "/second.py", 2, "matched", "b", "second")
        self.assertEqual(len(self.ledger.all_entries()), 1)
        got = self.ledger.get_by_sha256("same")
        self.assertEqual(got.source_path, "/second.py")
        # both events still logged in the jsonl, even though sqlite upserted
        lines = (self.root / "sorter_events.jsonl").read_text().strip().splitlines()
        self.assertEqual(len(lines), 2)

    def test_all_entries_ordered_by_timestamp(self):
        self.ledger.record("a", "/a.py", 1, "matched", "x", "r1")
        self.ledger.record("b", "/b.py", 1, "matched", "x", "r2")
        entries = self.ledger.all_entries()
        self.assertEqual([e.sha256 for e in entries], ["a", "b"])

    def test_context_manager_closes(self):
        with Ledger(self.root) as l2:
            l2.record("ctx", "/c.py", 1, "matched", "x", "r")
        l3 = Ledger(self.root)
        self.assertIsNotNone(l3.get_by_sha256("ctx"))
        l3.close()


if __name__ == "__main__":
    unittest.main()
