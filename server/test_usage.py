"""LLM usage 记账与 trace 落盘。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import trace as trace_mod
import usage


class UsageContextTest(unittest.TestCase):
    def setUp(self) -> None:
        usage.reset()

    def test_accumulates_tokens_and_calls(self) -> None:
        usage.begin()
        usage.add({"input_tokens": 100, "output_tokens": 20})
        usage.add({"input_tokens": 50, "output_tokens": 10})
        snap = usage.snapshot()
        self.assertEqual(snap["input_tokens"], 150)
        self.assertEqual(snap["output_tokens"], 30)
        self.assertEqual(snap["llm_calls"], 2)

    def test_snapshot_without_begin_is_zero(self) -> None:
        snap = usage.snapshot()
        self.assertEqual(snap["input_tokens"], 0)
        self.assertEqual(snap["llm_calls"], 0)

    def test_buckets_are_isolated_between_tasks(self) -> None:
        async def worker(tokens: int) -> dict:
            usage.begin()
            usage.add({"input_tokens": tokens, "output_tokens": 1})
            await asyncio.sleep(0)
            return usage.snapshot()

        async def main() -> tuple[dict, dict]:
            return await asyncio.gather(worker(10), worker(99))

        first, second = asyncio.run(main())
        self.assertEqual(first["input_tokens"], 10)
        self.assertEqual(second["input_tokens"], 99)

    def test_add_ignores_extra_provider_fields(self) -> None:
        usage.begin()
        usage.add({"input_tokens": 5, "output_tokens": 2, "billing_usage": {"x": 1}})
        snap = usage.snapshot()
        self.assertEqual(snap["input_tokens"], 5)
        self.assertNotIn("billing_usage", snap)


class TraceWriterTest(unittest.TestCase):
    def test_appends_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trace.jsonl"
            trace_mod.write({"intent": "total", "duration": 1.5}, path=path)
            trace_mod.write({"intent": "trend", "duration": 2.0}, path=path)
            lines = path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])["intent"], "total")
            self.assertEqual(json.loads(lines[1])["duration"], 2.0)

    def test_write_failure_does_not_raise(self) -> None:
        trace_mod.write({"intent": "x"}, path=Path("Z:/nope/trace.jsonl"))


if __name__ == "__main__":
    unittest.main()
