"""metric 工具结果缓存：同一指标/区间在 TTL 内不重复打库。"""
from __future__ import annotations

import asyncio
import unittest
from datetime import date

from sqlguard import QuerySource
from toolbox import AgentToolbox, clear_metric_cache


class FakeDoris:
    """只实现 metric 用到的方法，并记录调用次数。"""

    def __init__(self) -> None:
        self.calls = 0

    async def energy_total(self, start: date, end: date) -> dict:
        self.calls += 1
        return {"value": 100.0 + self.calls, "active_meters": 3, "total_meters": 5}


def make_toolbox(provider: FakeDoris, database: str = "nwdy_dm") -> AgentToolbox:
    source = QuerySource(
        key="doris",
        label="Doris",
        database=database,
        tenant_id=1026,
        project_id=1,
        provider=provider,
        schema_text="",
        fact_tables={},
    )
    return AgentToolbox(sources=[source], today=date(2026, 11, 19), row_limit=200)


class MetricCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        clear_metric_cache()

    def test_same_metric_args_hit_cache(self) -> None:
        provider = FakeDoris()
        args = {"metric": "energy_total", "start": "2026-11-18", "end": "2026-11-18"}
        first = asyncio.run(make_toolbox(provider).execute("metric", args))
        second = asyncio.run(make_toolbox(provider).execute("metric", args))
        self.assertEqual(provider.calls, 1, "重复指标查询不应再打库")
        self.assertTrue(first.ok and second.ok)
        self.assertNotIn("缓存", first.summary)
        self.assertIn("缓存", second.summary)

    def test_different_time_range_misses_cache(self) -> None:
        provider = FakeDoris()
        asyncio.run(
            make_toolbox(provider).execute(
                "metric", {"metric": "energy_total", "start": "2026-11-18", "end": "2026-11-18"}
            )
        )
        asyncio.run(
            make_toolbox(provider).execute(
                "metric", {"metric": "energy_total", "start": "2026-11-17", "end": "2026-11-17"}
            )
        )
        self.assertEqual(provider.calls, 2)

    def test_different_tenant_database_is_not_shared(self) -> None:
        provider = FakeDoris()
        args = {"metric": "energy_total", "start": "2026-11-18", "end": "2026-11-18"}
        asyncio.run(make_toolbox(provider, "nwdy_dm").execute("metric", args))
        asyncio.run(make_toolbox(provider, "rongyao_dm").execute("metric", args))
        self.assertEqual(provider.calls, 2, "不同租户库不能共用缓存")


if __name__ == "__main__":
    unittest.main()
