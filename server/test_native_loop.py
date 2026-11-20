"""原生 tool calling 循环：并行工具、tool_result 回传、收口与兜底。"""
from __future__ import annotations

import asyncio
import unittest
from dataclasses import dataclass, field
from datetime import date
from types import SimpleNamespace

from investigator import DataInvestigator
from llm import ChatTurn, ToolCall
from sqlguard import QuerySource
from toolbox import clear_metric_cache


@dataclass
class ScriptedLLM:
    """按脚本返回 chat() 结果；记录每次请求的 messages/tools。"""

    turns: list[ChatTurn]
    calls: list[dict] = field(default_factory=list)
    protocol: str = "anthropic"
    model: str = "fake-model"
    configured: bool = True

    async def chat(self, system, messages, *, tools=None, max_tokens=2000, temperature=0.0):
        self.calls.append(
            {"system": system, "messages": [dict(m) for m in messages], "tools": tools}
        )
        return self.turns.pop(0) if self.turns else ChatTurn(text="（无更多脚本）")

    async def complete(self, system, user, *, max_tokens=1200, temperature=0.2):
        return "兜底说明"


class FakeDoris:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def energy_total(self, start: date, end: date) -> dict:
        self.calls.append(("energy_total", start, end))
        return {"value": 100.0, "active_meters": 3, "total_meters": 5}

    async def energy_trend(self, start: date, end: date) -> list[dict]:
        self.calls.append(("energy_trend", start, end))
        return [{"data_time": "2026-11-18", "energy_value": 50.0}]


def source(provider: FakeDoris, key: str = "doris", db: str = "nwdy_dm") -> QuerySource:
    return QuerySource(
        key=key,
        label="Doris",
        database=db,
        tenant_id=1026,
        project_id=1,
        provider=provider,
        schema_text="",
        fact_tables={},
    )


def investigator(llm: ScriptedLLM) -> DataInvestigator:
    return DataInvestigator(
        llm,  # type: ignore[arg-type]
        SimpleNamespace(agent_native_tools=True),
        today=date(2026, 11, 19),
        max_steps=4,
    )


class NativeLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        clear_metric_cache()

    def test_parallel_tool_calls_are_written_back_as_tool_results(self) -> None:
        provider = FakeDoris()
        llm = ScriptedLLM(
            turns=[
                ChatTurn(
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="metric",
                            input={"metric": "energy_total", "start": "2026-11-18", "end": "2026-11-18"},
                        ),
                        ToolCall(
                            id="c2",
                            name="metric",
                            input={"metric": "energy_trend", "start": "2026-11-17", "end": "2026-11-18"},
                        ),
                    ],
                    stop_reason="tool_use",
                ),
                ChatTurn(text="### 结论\n\n总用电 100 kWh。", stop_reason="end_turn"),
            ]
        )
        result = asyncio.run(
            investigator(llm).investigate_sources(
                "对比一下哪个高", [source(provider)], default_source="doris"
            )
        )

        self.assertIsNotNone(result)
        self.assertIn("100 kWh", result.answer)
        self.assertEqual(len(result.tool_log), 2)
        self.assertEqual(result.facts["source"], "llm_tool_investigation")
        # 两次工具都执行了
        self.assertEqual(len(provider.calls), 2)
        # 第二次请求里带上了 tool_result，且与 tool_use_id 配对
        second = llm.calls[1]["messages"]
        tool_results = [
            block
            for message in second
            if isinstance(message.get("content"), list)
            for block in message["content"]
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        self.assertEqual({block["tool_use_id"] for block in tool_results}, {"c1", "c2"})
        # 原生模式必须把 tools 传给模型
        self.assertTrue(llm.calls[0]["tools"])

    def test_tool_error_is_reported_back_and_loop_continues(self) -> None:
        provider = FakeDoris()
        llm = ScriptedLLM(
            turns=[
                ChatTurn(
                    tool_calls=[ToolCall(id="c1", name="run_sql", input={"sql": "DROP TABLE x"})],
                    stop_reason="tool_use",
                ),
                ChatTurn(text="### 结论\n\nSQL 被拒绝，改用固定指标。", stop_reason="end_turn"),
            ]
        )
        result = asyncio.run(
            investigator(llm).investigate_sources(
                "跑个 SQL", [source(provider)], default_source="doris"
            )
        )
        self.assertIsNotNone(result)
        self.assertFalse(result.tool_log[0]["ok"])
        blocks = [
            block
            for message in llm.calls[1]["messages"]
            if isinstance(message.get("content"), list)
            for block in message["content"]
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        self.assertTrue(blocks[0]["is_error"])

    def test_native_prompt_does_not_demand_json(self) -> None:
        provider = FakeDoris()
        llm = ScriptedLLM(turns=[ChatTurn(text="直接回答")])
        asyncio.run(
            investigator(llm).investigate_sources(
                "你好", [source(provider)], default_source="doris"
            )
        )
        system = llm.calls[0]["system"]
        self.assertNotIn('{"action":"tool"', system)
        self.assertIn("原生 function calling", system)


class NativeFallbackTest(unittest.TestCase):
    def test_disabled_by_default(self) -> None:
        llm = ScriptedLLM(turns=[])
        inst = DataInvestigator(
            llm,  # type: ignore[arg-type]
            SimpleNamespace(agent_native_tools=False),
            today=date(2026, 11, 19),
        )
        self.assertFalse(inst._native_enabled())

    def test_non_anthropic_protocol_does_not_use_native(self) -> None:
        llm = ScriptedLLM(turns=[], protocol="openai")
        inst = DataInvestigator(llm, SimpleNamespace(agent_native_tools=True))  # type: ignore[arg-type]
        self.assertFalse(inst._native_enabled())


if __name__ == "__main__":
    unittest.main()
