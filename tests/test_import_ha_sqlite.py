"""Unit tests for scripts/import_ha_sqlite.py helpers."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from scripts import import_ha_sqlite as imp


class TestTsvEncoding(unittest.TestCase):
    def test_null_and_bool(self) -> None:
        self.assertEqual(imp._tsv_value(None), "\\N")
        self.assertEqual(imp._tsv_value(True), "1")
        self.assertEqual(imp._tsv_value(False), "0")

    def test_escaping(self) -> None:
        self.assertEqual(
            imp._tsv_value("a\tb\nc\rd\\e"),
            "a\\tb\\nc\\rd\\\\e",
        )

    def test_datetime(self) -> None:
        value = datetime(2026, 12, 17, 10, 11, 12, 345678, tzinfo=UTC)
        self.assertEqual(imp._tsv_value(value), "2026-12-17 10:11:12.345678")

    def test_number(self) -> None:
        self.assertEqual(imp._tsv_value(21.5), "21.5")
        self.assertEqual(imp._tsv_value(7), "7")


class TestBinaryAndLegacy(unittest.TestCase):
    def test_bin_hex(self) -> None:
        self.assertEqual(imp._bin_hex(bytes.fromhex("0a0b"), nullable=False), "0a0b")
        self.assertEqual(imp._bin_hex(b"", nullable=False), "")
        self.assertIsNone(imp._bin_hex(b"", nullable=True))
        self.assertIsNone(imp._bin_hex(None, nullable=True))

    def test_legacy_expr_requires_column(self) -> None:
        self.assertEqual(imp._legacy_expr({"attributes"}, "attributes", "s"), "s.attributes")
        self.assertEqual(imp._legacy_expr(set(), "attributes", "s"), "NULL")


if __name__ == "__main__":
    unittest.main()
