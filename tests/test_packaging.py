"""HACS packaging layout: backend-only custom_components + overlay + brand."""

from __future__ import annotations

import json
import struct
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "custom_components" / "recorder_clickhouse"
OVERLAY = ROOT / "overlay" / "recorder"


class TestPackagingLayout(unittest.TestCase):
    def test_custom_components_contains_only_one_integration(self) -> None:
        domains = sorted(
            path.name
            for path in (ROOT / "custom_components").iterdir()
            if path.is_dir() and not path.name.startswith("__")
        )
        self.assertEqual(domains, ["recorder_clickhouse"])

    def test_overlay_has_recorder_files(self) -> None:
        manifest = json.loads((OVERLAY / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "recorder")
        for name in ("__init__.py", "backup.py", "services.yaml"):
            self.assertTrue((OVERLAY / name).is_file(), name)

    def test_versions_match_across_manifests_and_pyproject(self) -> None:
        backend = json.loads((BACKEND / "manifest.json").read_text(encoding="utf-8"))
        overlay = json.loads((OVERLAY / "manifest.json").read_text(encoding="utf-8"))
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(backend["version"], overlay["version"])
        self.assertEqual(backend["version"], pyproject["project"]["version"])

    def test_hacs_json_and_info(self) -> None:
        hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertEqual(hacs["name"], "ClickHouse Recorder Backend")
        self.assertTrue(hacs["render_readme"])
        self.assertEqual(hacs["homeassistant"], "2026.11.0")
        info = (ROOT / "info.md").read_text(encoding="utf-8")
        self.assertIn("overlay/recorder", info)
        self.assertIn("ClickHouse", info)

    def test_brand_icons_are_valid_png_dimensions(self) -> None:
        for directory in (ROOT / "brand", BACKEND / "brand"):
            for name, expected in (("icon.png", 256), ("icon@2x.png", 512)):
                data = (directory / name).read_bytes()
                self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
                width, height = struct.unpack(">II", data[16:24])
                self.assertEqual((width, height), (expected, expected), (directory, name))


if __name__ == "__main__":
    unittest.main()
