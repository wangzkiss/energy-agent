"""spill 落盘读取与观察压缩的单测（不连库）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import spill
from compaction import HEADER, compact_observations


class SpillTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_store_and_read_slices(self) -> None:
        original = spill.SPILL_DIR
        spill.SPILL_DIR = self.root
        try:
            path = spill.store("abcdefghij" * 100)
            text, total = spill.read(str(path), offset=0, limit=50)
            self.assertEqual(len(text), 50)
            self.assertEqual(total, 1000)
            tail, _ = spill.read(str(path), offset=990, limit=100)
            self.assertEqual(len(tail), 10)
        finally:
            spill.SPILL_DIR = original

    def test_read_rejects_path_outside_spill_dir(self) -> None:
        original = spill.SPILL_DIR
        spill.SPILL_DIR = self.root
        try:
            with self.assertRaises(ValueError):
                spill.read("../../config.py")
        finally:
            spill.SPILL_DIR = original

    def test_read_missing_file(self) -> None:
        original = spill.SPILL_DIR
        spill.SPILL_DIR = self.root
        try:
            with self.assertRaises(ValueError):
                spill.read("nope.txt")
        finally:
            spill.SPILL_DIR = original


class CompactionTest(unittest.TestCase):
    def observations(self, count: int, chars: int = 2000) -> list[dict]:
        return [
            {
                "step": index + 1,
                "tool": "run_sql",
                "args": {"sql": "SELECT * FROM t" + "x" * 200},
                "ok": True,
                "summary": "结果" + "y" * chars,
            }
            for index in range(count)
        ]

    def test_short_history_is_untouched(self) -> None:
        items = self.observations(3)
        self.assertEqual(compact_observations(items, keep_recent=6), items)

    def test_long_history_is_compacted(self) -> None:
        items = self.observations(12)
        compacted = compact_observations(items, keep_recent=4)
        self.assertEqual(len(compacted), 5)
        self.assertEqual(compacted[0]["tool"], "compacted")
        self.assertIn(HEADER, compacted[0]["summary"])
        self.assertEqual([item["step"] for item in compacted[1:]], [9, 10, 11, 12])
        raw_size = sum(len(item["summary"]) for item in items)
        compact_size = sum(len(item["summary"]) for item in compacted)
        self.assertLess(compact_size, raw_size / 2)

    def test_errors_are_kept_in_digest(self) -> None:
        items = self.observations(10)
        items[0]["ok"] = False
        items[0]["error"] = "Unknown column 'deleted'"
        compacted = compact_observations(items, keep_recent=3)
        self.assertIn("Unknown column", compacted[0]["summary"])

    def test_zero_window_keeps_everything(self) -> None:
        items = self.observations(12)
        self.assertEqual(compact_observations(items, keep_recent=0), items)


if __name__ == "__main__":
    unittest.main()
