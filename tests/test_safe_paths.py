from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sorter.safe_paths import (
    UnsafePathError,
    conflicting_paths,
    find_path_conflicts,
    path_key,
    safe_hopper_path,
    validate_remote_path,
)


class SafePathsTest(unittest.TestCase):
    def test_accepts_normal_nested_paths(self) -> None:
        for path in ("a.py", "src/pkg/module.py", ".env.example", "docs/README.md"):
            self.assertEqual(validate_remote_path(path), [], path)

    def test_rejects_absolute_traversal_and_bad_components(self) -> None:
        cases = {
            "/etc/passwd": "absolute",
            "../secret.py": "unsafe component",
            "a/../b.py": "unsafe component",
            "a/./b.py": "unsafe component",
            "a//b.py": "unsafe component",
            "a\\b.py": "backslash",
            "bad\nname.py": "control",
            "": "empty",
        }
        for path, expected in cases.items():
            problems = " ".join(validate_remote_path(path))
            self.assertIn(expected, problems, path)

    def test_rejects_invalid_unicode(self) -> None:
        problems = " ".join(validate_remote_path("bad\ud800name.py"))
        self.assertIn("invalid Unicode", problems)

    def test_rejects_windows_invalid_names(self) -> None:
        cases = [
            "a:b.py",
            "what?.md",
            "star*.py",
            "quote\".py",
            "pipe|.py",
            "CON",
            "dir/NUL.txt",
            "dir/com1.log",
            "dir/LPT9",
            "trailing.",
            "trailing ",
        ]
        for path in cases:
            self.assertTrue(validate_remote_path(path), path)

    def test_rejects_long_paths_and_components(self) -> None:
        too_long = "a/" * 120 + "x.py"
        self.assertGreater(len(too_long), 240)
        self.assertTrue(
            any("limit is 240" in item for item in validate_remote_path(too_long))
        )
        component = "x" * 256 + ".py"
        self.assertTrue(
            any("longer than 255" in item for item in validate_remote_path(component))
        )

    def test_finds_case_unicode_and_prefix_conflicts(self) -> None:
        paths = [
            "Docs/Readme.md",
            "docs/README.md",
            "caf\u00e9.txt",
            "cafe\u0301.txt",
            "a",
            "a/b",
            "unique.txt",
        ]
        conflicts = find_path_conflicts(paths)
        flagged = conflicting_paths(paths)
        self.assertEqual(
            flagged,
            {
                "Docs/Readme.md",
                "docs/README.md",
                "caf\u00e9.txt",
                "cafe\u0301.txt",
                "a",
                "a/b",
            },
        )
        self.assertIn("prefix:a", conflicts)
        self.assertEqual(path_key("caf\u00e9.txt"), path_key("cafe\u0301.txt"))

    def test_finds_case_variant_prefix_conflict(self) -> None:
        # Regression test for case-variant prefix conflicts (e.g. a vs A/b)
        # Previously exact_by_key collapsed case variants, missing these.
        paths = [
            "a",          # directory (file in practice)
            "A/b",        # file under case-variant parent
        ]
        conflicts = find_path_conflicts(paths)
        flagged = conflicting_paths(paths)
        self.assertEqual(flagged, {"a", "A/b"})
        self.assertIn("prefix:a", conflicts)
        self.assertEqual(set(conflicts["prefix:a"]), {"a", "A/b"})

    def test_safe_hopper_path_maps_and_blocks_escapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            hopper.mkdir()
            mapped = safe_hopper_path(hopper, "src/app.py")
            self.assertEqual(mapped, hopper.resolve() / "src" / "app.py")
            with self.assertRaises(UnsafePathError):
                safe_hopper_path(hopper, "../escape.py")

    def test_safe_hopper_path_rejects_symlink_components(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hopper = Path(tmp) / "hopper"
            real = hopper / "real"
            real.mkdir(parents=True)
            link = hopper / "link"
            try:
                link.symlink_to(real, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            with self.assertRaises(UnsafePathError):
                safe_hopper_path(hopper, "link/file.py")
            target = hopper / "target.py"
            target.write_text("x = 1\n", encoding="utf-8")
            dest_link = hopper / "dest.py"
            dest_link.symlink_to(target)
            with self.assertRaises(UnsafePathError):
                safe_hopper_path(hopper, "dest.py")


if __name__ == "__main__":
    unittest.main()
