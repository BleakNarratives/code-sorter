from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from sorter.catalog import (
    build_catalog,
    format_attribution,
    write_catalog,
    _detect_license_text,
)
from sorter.cli import main


class CatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.hopper = self.base / "hopper"
        self._write(
            "alpha/.git/config",
            '[remote "origin"]\n'
            "\turl = https://github.com/example/alpha.git\n"
            "\tfetch = +refs/heads/*:refs/remotes/origin/*\n",
        )
        self._write(
            "alpha/LICENSE",
            "MIT License\n\nPermission is hereby granted, free of charge, to any person\n",
        )
        self._write("alpha/pyproject.toml", '[project]\nname = "alpha"\n')
        self._write("alpha/src/a.py", "def alpha():\n    return 1\n")
        self._write(
            "alpha/vendor/gamma/Cargo.toml",
            '[package]\nname = "gamma"\nlicense = "MIT"\n',
        )
        self._write("alpha/vendor/gamma/src/lib.rs", "pub fn gamma() {}\n")
        self._write(
            "beta/README.md",
            "# Beta\n\nInstall:\n\n    git clone https://github.com/example/beta.git\n",
        )
        self._write(
            "beta/package.json",
            json.dumps({"name": "beta", "license": "Apache-2.0"}),
        )
        self._write("beta/index.js", "console.log('beta');\n")
        self._write("loose/note.txt", "not inside a repo\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, relative: str, text: str) -> None:
        path = self.hopper / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _snapshot(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.hopper).as_posix(): path.read_bytes()
            for path in sorted(self.hopper.rglob("*"))
            if path.is_file()
        }

    def test_build_catalog_finds_repos_origins_licenses_and_unassigned(self) -> None:
        catalog = build_catalog(self.hopper)
        self.assertEqual(
            [repo.path for repo in catalog.repos],
            ["alpha", "alpha/vendor/gamma", "beta"],
        )
        by_path = {repo.path: repo for repo in catalog.repos}

        alpha = by_path["alpha"]
        self.assertEqual(alpha.origin, "https://github.com/example/alpha.git")
        self.assertEqual(alpha.origin_source, "git_config")
        self.assertEqual(alpha.license, "MIT")
        self.assertEqual(alpha.license_file, "LICENSE")
        self.assertEqual(alpha.manifests, ("pyproject.toml",))
        self.assertEqual(alpha.file_count, 3)
        self.assertNotIn(".git", alpha.origin_source)

        gamma = by_path["alpha/vendor/gamma"]
        self.assertIsNone(gamma.origin)
        self.assertEqual(gamma.origin_source, "none")
        self.assertEqual(gamma.license, "MIT")
        self.assertEqual(gamma.license_file, "Cargo.toml")
        self.assertEqual(gamma.manifests, ("Cargo.toml",))
        self.assertEqual(gamma.file_count, 2)

        beta = by_path["beta"]
        self.assertEqual(beta.origin, "https://github.com/example/beta.git")
        self.assertEqual(beta.origin_source, "readme")
        self.assertEqual(beta.license, "Apache-2.0")
        self.assertEqual(beta.license_file, "package.json")
        self.assertEqual(beta.manifests, ("package.json",))
        self.assertEqual(beta.file_count, 3)

        self.assertEqual(catalog.unassigned_files, ("loose/note.txt",))
        self.assertEqual(
            catalog.unassigned_bytes, len(b"not inside a repo\n")
        )

    def test_catalog_json_shape_and_attribution_text(self) -> None:
        catalog = build_catalog(self.hopper)
        data = catalog.to_dict()
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(len(data["repos"]), 3)
        self.assertEqual(data["unassigned"]["count"], 1)
        self.assertEqual(data["unassigned"]["files"], ["loose/note.txt"])

        attribution = format_attribution(catalog)
        self.assertIn("# Source Attribution", attribution)
        self.assertIn("https://github.com/example/alpha.git", attribution)
        self.assertIn("License: MIT", attribution)
        self.assertIn("License: Apache-2.0", attribution)
        self.assertIn("Unassigned files", attribution)
        self.assertIn("not legal advice", attribution)

    def test_write_catalog_keeps_originals_and_refuses_non_empty_out(self) -> None:
        before = self._snapshot()
        out = self.base / "out"
        catalog = build_catalog(self.hopper)
        self.assertEqual(write_catalog(catalog, out, dry_run=True), [])
        self.assertFalse(out.exists())

        written = write_catalog(catalog, out)
        self.assertEqual(
            [path.name for path in written], ["catalog.json", "ATTRIBUTION.md"]
        )
        self.assertTrue((out / "catalog.json").is_file())
        self.assertTrue((out / "ATTRIBUTION.md").is_file())
        saved = json.loads((out / "catalog.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], 1)
        self.assertEqual(self._snapshot(), before)

        with self.assertRaises(ValueError):
            write_catalog(catalog, out)

    def test_catalog_cli_dry_run_and_write(self) -> None:
        out_dir = self.base / "cli-out"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(
                [
                    "catalog",
                    "build",
                    "--root",
                    str(self.hopper),
                    "--out",
                    str(out_dir),
                    "--dry-run",
                    "--json",
                ]
            )
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data["dry_run"])
        self.assertEqual(len(data["repos"]), 3)
        self.assertFalse(out_dir.exists())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(
                [
                    "catalog",
                    "build",
                    "--root",
                    str(self.hopper),
                    "--out",
                    str(out_dir),
                    "--json",
                ]
            )
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertFalse(data["dry_run"])
        self.assertEqual(data["out"], str(out_dir))
        self.assertEqual(len(data["files"]), 2)
        self.assertTrue((out_dir / "ATTRIBUTION.md").is_file())

    def test_common_license_texts_are_detected_conservatively(self) -> None:
        self.assertEqual(
            _detect_license_text("MIT License\nPermission is hereby granted, free of charge"),
            "MIT",
        )
        self.assertEqual(
            _detect_license_text("Apache License\nVersion 2.0, January 2004"),
            "Apache-2.0",
        )
        self.assertEqual(
            _detect_license_text("GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007"),
            "GPL-3.0",
        )
        self.assertEqual(
            _detect_license_text("Redistribution and use in source and binary forms"),
            "BSD-style",
        )
        self.assertEqual(_detect_license_text("all rights reserved"), "NOASSERTION")


if __name__ == "__main__":
    unittest.main()
