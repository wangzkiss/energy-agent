"""并发扇出与受限计算的单测（不连库）。"""
from __future__ import annotations

import asyncio
import time
import unittest
from datetime import date

from compute import ComputeError, evaluate
from sqlguard import QuerySource
from test_agent_tools import FakeProvider
from toolbox import AgentToolbox


SQL = (
    "SELECT meter_id, energy_value FROM nwdy_dm.dm_eo_e_meter_di "
    "WHERE tenant_id = 1026 AND data_time >= '2026-11-18' AND data_time < '2026-11-20' "
    "LIMIT 10"
)


def box(provider: FakeProvider | None = None, question: str = "测试") -> AgentToolbox:
    provider = provider or FakeProvider()
    source = QuerySource(
        key="doris",
        label="Doris",
        database="nwdy_dm",
        tenant_id=1026,
        project_id=1,
        provider=provider,
        schema_text="",
    )
    return AgentToolbox(
        sources=[source], today=date(2026, 11, 19), question=question
    )


class SlowProvider(FakeProvider):
    def __init__(self, delay: float = 0.15) -> None:
        super().__init__()
        self.delay = delay

    async def ad_hoc_query(self, sql: str, limit: int = 200) -> list[dict]:
        await asyncio.sleep(self.delay)
        return await super().ad_hoc_query(sql, limit)


class BatchTest(unittest.TestCase):
    def test_runs_queries_concurrently(self) -> None:
        provider = SlowProvider(delay=0.2)
        instance = box(provider)
        started = time.perf_counter()
        outcome = asyncio.run(
            instance.execute(
                "run_sql_batch",
                {
                    "queries": [
                        {"label": "A站", "sql": SQL},
                        {"label": "B站", "sql": SQL},
                        {"label": "C站", "sql": SQL},
                    ]
                },
            )
        )
        elapsed = time.perf_counter() - started
        self.assertTrue(outcome.ok, outcome.error)
        self.assertLess(elapsed, 0.5, f"三条 0.2s 的查询应并发完成，实际 {elapsed:.2f}s")
        for label in ("A站", "B站", "C站"):
            self.assertIn(label, outcome.summary)
        self.assertEqual(outcome.facts["queries"], 3)
        # 查询记录依赖 batch 里逐条的 sql/label，否则卡片只能显示“-”。
        self.assertEqual(
            [item["label"] for item in outcome.facts["batch"]], ["A站", "B站", "C站"]
        )
        self.assertTrue(all(SQL in item["sql"] for item in outcome.facts["batch"]))
        self.assertEqual(outcome.facts["source"], "doris")
        self.assertEqual(outcome.facts["database"], "nwdy_dm")

    def test_one_failure_does_not_kill_others(self) -> None:
        instance = box()
        outcome = asyncio.run(
            instance.execute(
                "run_sql_batch",
                {
                    "queries": [
                        {"label": "ok", "sql": SQL},
                        {"label": "bad", "sql": "DELETE FROM nwdy_dm.dm_eo_e_meter_di WHERE tenant_id = 1026"},
                    ]
                },
            )
        )
        self.assertFalse(outcome.ok)
        self.assertIn("bad", outcome.error)
        self.assertIn("ok（", outcome.summary)
        self.assertIn("1/2 条成功", outcome.summary)
        failed = [item for item in outcome.facts["batch"] if not item["ok"]]
        self.assertEqual(len(failed), 1)
        self.assertIn("DELETE FROM", failed[0]["sql"])

    def test_rejects_more_than_four(self) -> None:
        instance = box()
        outcome = asyncio.run(
            instance.execute(
                "run_sql_batch",
                {
                    "queries": [
                        {"label": str(i), "sql": SQL}
                        for i in range(5)
                    ]
                },
            )
        )
        self.assertFalse(outcome.ok)
        self.assertIn("最多 4 条", outcome.error or "")


class ComputeToolTest(unittest.TestCase):
    def test_compute_uses_last_rows(self) -> None:
        instance = box()
        asyncio.run(
            instance.execute(
                "run_sql", {"sql": SQL}
            )
        )
        outcome = asyncio.run(
            instance.execute("compute", {"expr": "sum([r['energy_value'] for r in rows])"})
        )
        self.assertTrue(outcome.ok, outcome.error)
        self.assertIn("12.5", outcome.summary)

    def test_compute_with_sql_parameter(self) -> None:
        instance = box()
        outcome = asyncio.run(
            instance.execute(
                "compute",
                {
                    "expr": "len(rows)",
                    "sql": SQL,
                },
            )
        )
        self.assertTrue(outcome.ok, outcome.error)
        self.assertIn("计算结果：1", outcome.summary)

    def test_compute_without_data_fails_clearly(self) -> None:
        outcome = asyncio.run(box().execute("compute", {"expr": "len(rows)"}))
        self.assertFalse(outcome.ok)
        self.assertIn("没有可计算的数据", outcome.error or "")

    def test_unsafe_expression_is_rejected(self) -> None:
        instance = box()
        asyncio.run(
            instance.execute(
                "run_sql", {"sql": SQL}
            )
        )
        outcome = asyncio.run(
            instance.execute("compute", {"expr": "rows[0].__class__"})
        )
        self.assertFalse(outcome.ok)
        self.assertIn("不允许", outcome.error or "")


class EvaluateTest(unittest.TestCase):
    rows = [
        {"energy_type": "cold", "energy_value": 100.0},
        {"energy_type": "electric", "energy_value": 25.0},
        {"energy_type": "electric", "energy_value": 75.0},
    ]

    def test_ratio_by_type(self) -> None:
        value = evaluate(
            "sum([r['energy_value'] for r in rows if r['energy_type'] == 'cold']) / "
            "sum([r['energy_value'] for r in rows if r['energy_type'] == 'electric'])",
            self.rows,
        )
        self.assertAlmostEqual(value, 1.0)

    def test_helpers(self) -> None:
        self.assertAlmostEqual(evaluate("mean([1, 2, 3])", self.rows), 2.0)
        self.assertEqual(evaluate("median([1, 3, 2])", self.rows), 2)
        # 最近秩分位：4 个值取 50% → 索引 round(0.5*3)=2 → 30
        self.assertEqual(evaluate("pct([10, 20, 30, 40], 50)", self.rows), 30)
        self.assertEqual(evaluate("pct([10, 20, 30, 40], 0)", self.rows), 10)
        self.assertEqual(evaluate("pct([10, 20, 30, 40], 100)", self.rows), 40)

    def test_forbidden_calls(self) -> None:
        for expr in ("open('/etc/passwd')", "__import__('os')", "rows[0].keys()"):
            with self.assertRaises(ComputeError):
                evaluate(expr, self.rows)

    def test_long_but_valid_expression_is_allowed(self) -> None:
        expr = " + ".join(["1"] * 300)
        self.assertEqual(evaluate(expr, self.rows), 300)

    def test_helpers_work_inside_comprehension_and_key(self) -> None:
        # 推导式/排序 key 会在新帧里解析名字，函数必须也在 globals 里。
        self.assertEqual(evaluate("sorted(['3', '1'], key=float)", self.rows), ["1", "3"])
        self.assertEqual(
            evaluate("[float(r['energy_value']) for r in rows][:1]", self.rows), [100.0]
        )

    def test_syntax_error(self) -> None:
        with self.assertRaises(ComputeError):
            evaluate("sum([", self.rows)

    def test_zero_division_is_reported(self) -> None:
        with self.assertRaises(ComputeError) as caught:
            evaluate("1 / 0", self.rows)
        self.assertIn("除数为 0", str(caught.exception))

    def test_unknown_name(self) -> None:
        with self.assertRaises(ComputeError):
            evaluate("total", self.rows)


if __name__ == "__main__":
    unittest.main()

