"""app 层新增能力：query_log 解析、并发闸门、trace 明细。"""
from __future__ import annotations

import asyncio
import json
import unittest

import app


class QueryLogTest(unittest.TestCase):
    def test_extracts_records_from_fenced_block(self) -> None:
        records = [{"n": 1, "tool": "run_sql", "sql": "SELECT 1", "rows": 1}]
        answer = (
            "### 结论\n\n有数据。\n\n### 查询记录\n\n"
            "```query-log\n" + json.dumps({"records": records}, ensure_ascii=False) + "\n```"
        )
        self.assertEqual(app._extract_query_log(answer), records)

    def test_returns_none_without_block(self) -> None:
        self.assertIsNone(app._extract_query_log("### 结论\n\n没有工具调用。"))

    def test_returns_none_on_broken_json(self) -> None:
        self.assertIsNone(app._extract_query_log("```query-log\n{not json}\n```"))


class LimiterTest(unittest.TestCase):
    def test_limits_concurrency(self) -> None:
        original = app._ANSWER_LIMITER
        app._ANSWER_LIMITER = asyncio.Semaphore(3)
        state = {"active": 0, "peak": 0}

        async def work() -> None:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            await asyncio.sleep(0.01)
            state["active"] -= 1

        async def main() -> None:
            await asyncio.gather(*(app._with_limit(work()) for _ in range(9)))

        try:
            asyncio.run(main())
        finally:
            app._ANSWER_LIMITER = original
        self.assertLessEqual(state["peak"], 3)
        self.assertGreater(state["peak"], 1)
        self.assertEqual(app._IN_FLIGHT, 0)

    def test_zero_means_unlimited(self) -> None:
        class NoLimit:
            agent_max_concurrency = 0

        original = app.settings
        app.settings = NoLimit()  # type: ignore[assignment]
        try:
            self.assertIsNone(app._limiter())
        finally:
            app.settings = original  # type: ignore[assignment]


class TraceTest(unittest.TestCase):
    def test_trace_includes_steps_and_verify(self) -> None:
        written: list[dict] = []
        original_settings = app.settings
        original_write = app.trace_log.write

        class WithTrace:
            trace_enabled = True

        app.settings = WithTrace()  # type: ignore[assignment]
        app.trace_log.write = lambda record: written.append(record)
        result = type(
            "R",
            (),
            {
                "intent": "total",
                "facts": {
                    "tool_calls": [{"tool": "metric"}],
                    "sql_log": [{"sql": "SELECT 1"}],
                    "agent_steps": [{"tool": "metric", "ok": True, "rows": 3, "duration_ms": 12}],
                    "verify": {"checked": 3, "verified": 3, "ratio": 1.0, "unverified": []},
                },
            },
        )()
        try:
            app._write_trace("rid", "南网能源昨天总用电多少", result, 1.23, usage={"llm_calls": 1})
        finally:
            app.settings = original_settings  # type: ignore[assignment]
            app.trace_log.write = original_write
        record = written[-1]
        self.assertEqual(record["steps"][0]["tool"], "metric")
        self.assertEqual(record["verify"]["ratio"], 1.0)
        self.assertEqual(record["tool_calls"], 1)


if __name__ == "__main__":
    unittest.main()
