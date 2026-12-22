from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from sorter.hopper import (
    HopperRecord,
    append_hopper_record,
    default_manifest_path,
    read_hopper_manifest,
    sha256_file,
    verify_local_record,
)


class HopperTest(unittest.TestCase):
    def test_sha256_file_matches_hashlib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blob.bin"
            data = b"abcdef" * 10000
            path.write_bytes(data)
            self.assertEqual(sha256_file(path), hashlib.sha256(data).hexdigest())

    def test_append_and_read_records_latest_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "hopper.hopper.jsonl"
            first = HopperRecord("cloud:root", "a.py", 3, "a" * 64)
            second = HopperRecord("cloud:root", "b.py", 4, "b" * 64)
            updated = HopperRecord("cloud:root", "a.py", 5, "c" * 64)
            for record in (first, second, updated):
                append_hopper_record(manifest, record)
            loaded = read_hopper_manifest(manifest)
            self.assertEqual(set(loaded), {"a.py", "b.py"})
            self.assertEqual(loaded["a.py"], updated)
            self.assertEqual(len(manifest.read_text(encoding="utf-8").splitlines()), 3)

    def test_missing_and_partial_tail_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "hopper.hopper.jsonl"
            self.assertEqual(read_hopper_manifest(manifest), {})
            first = HopperRecord("cloud:root", "a.py", 3, "a" * 64)
            append_hopper_record(manifest, first)
            with open(manifest, "a", encoding="utf-8") as handle:
                handle.write('{"remote": "cloud:root", "path": "partial')
            self.assertEqual(read_hopper_manifest(manifest), {"a.py": first})

    def test_malformed_manifest_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "hopper.hopper.jsonl"
            append_hopper_record(manifest, HopperRecord("r", "a.py", 1, "a" * 64))
            append_hopper_record(manifest, HopperRecord("r", "b.py", 1, "b" * 64))
            lines = manifest.read_text(encoding="utf-8").splitlines()
            lines[0] = "{bad json"
            manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_hopper_manifest(manifest)

            manifest.write_text(
                json.dumps({"remote": "r", "path": "a.py", "size": 1, "sha256": "short"})
                + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                read_hopper_manifest(manifest)

    def test_verify_local_record_detects_change_and_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            (hopper / "src").mkdir(parents=True)
            local = hopper / "src" / "a.py"
            local.write_bytes(b"12345")
            record = HopperRecord(
                "cloud:root", "src/a.py", 5, hashlib.sha256(b"12345").hexdigest()
            )
            self.assertEqual(verify_local_record(hopper, record), (True, "ok"))
            local.write_bytes(b"54321")
            ok, reason = verify_local_record(hopper, record)
            self.assertFalse(ok)
            self.assertEqual(reason, "sha256 changed")
            local.write_bytes(b"123")
            ok, reason = verify_local_record(hopper, record)
            self.assertFalse(ok)
            self.assertIn("size changed", reason)
            local.unlink()
            ok, reason = verify_local_record(hopper, record)
            self.assertFalse(ok)
            self.assertEqual(reason, "local file is missing")

    def test_default_manifest_path_is_beside_hopper(self) -> None:
        self.assertEqual(
            default_manifest_path(Path("/tmp/data/hopper")),
            Path("/tmp/data/hopper.hopper.jsonl"),
        )


if __name__ == "__main__":
    unittest.main()
