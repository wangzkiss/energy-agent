"""计划阶段与“没写租户就先反问”的单测（不连库）。"""
from __future__ import annotations

import asyncio
import unittest
from datetime import date

from agent import EnergyAgent
from config import settings
from planning import build_plan, tenant_choices, tenant_prompt
from test_native_loop import ScriptedLLM


class StubProvider:
    """只够跑通“用电量”模板的最小 provider。"""

    dataset = "demo"
    mode = "demo"
    tenant_id = 1026
    project_id = 1

    def active(self):
        return self

    async def energy_total(self, start, end):
        return {
            "value": 100.0,
            "active_meters": 3,
            "start": str(start),
            "end": str(end),
        }


def agent() -> EnergyAgent:
    return EnergyAgent(
        provider=object(),  # type: ignore[arg-type]
        llm=ScriptedLLM(turns=[]),  # type: ignore[arg-type]
        today=date(2026, 11, 20),
        config=settings,
    )


def stub_agent() -> EnergyAgent:
    return EnergyAgent(
        provider=StubProvider(),  # type: ignore[arg-type]
        llm=ScriptedLLM(turns=[]),  # type: ignore[arg-type]
        today=date(2026, 11, 20),
        config=settings,
    )


class BuildPlanTest(unittest.TestCase):
    def test_missing_tenant_is_reported(self) -> None:
        plan = build_plan(
            question="查询一下昨日每个冷站的scop值，小时维度的",
            intent="cold_station",
            tenant_name=None,
            time_range="昨日（2026-11-19）",
            metric="",
        )
        self.assertIn("tenant", plan.missing)
        self.assertFalse(plan.ready)
        self.assertIn("对象=未指定", plan.summary())

    def test_ready_plan_has_candidates_and_acceptance(self) -> None:
        plan = build_plan(
            question="亨通每个冷站昨天的 SCOP",
            intent="cold_station",
            tenant_name="亨通",
            time_range="昨日",
            metric="冷站 SCOP",
        )
        self.assertTrue(plan.ready)
        self.assertEqual(plan.tenant, "亨通")
        self.assertIn("eo_energy_saving_cooling_base_configs", plan.candidates)
        self.assertFalse([item for item in plan.candidates if item.startswith("algo_")])
        self.assertTrue(any("SCOP" in item or "口径" in item for item in plan.acceptance))
        facts = plan.as_facts()
        self.assertEqual(facts["tenant"], "亨通")
        self.assertEqual(facts["missing"], [])

    def test_unknown_intent_has_no_candidate_tables(self) -> None:
        plan = build_plan(
            question="随便问问",
            intent="unknown",
            tenant_name=None,
            time_range="今天",
        )
        self.assertEqual(plan.candidates, ())

    def test_tenant_choices_are_named_and_ordered(self) -> None:
        choices = tenant_choices()
        self.assertGreaterEqual(len(choices), 3)
        self.assertNotIn(None, [name for name, _ in choices])
        text = tenant_prompt(choices)
        self.assertIn("需要确认租户", text)
        self.assertIn(choices[0][0], text)


class TenantAskTest(unittest.TestCase):
    def test_cold_station_question_without_tenant_asks(self) -> None:
        result = asyncio.run(
            agent()._answer_once("查询一下昨日每个冷站的scop值，小时维度的")
        )
        self.assertEqual(result.intent, "clarification")
        self.assertIn("需要确认租户", result.answer)
        self.assertEqual(result.facts["kind"], "tenant")
        self.assertTrue(result.facts["choices"])

    def test_question_with_tenant_does_not_ask(self) -> None:
        result = asyncio.run(agent()._answer_once("亨通每个冷站昨天的scop是多少"))
        self.assertNotEqual(result.intent, "clarification")

    def test_answer_shortcuts_when_tenant_was_not_asked(self) -> None:
        """非冷站意图（如用电量）没写租户时仍按默认租户回答，不打断。"""
        result = asyncio.run(stub_agent()._answer_once("昨天用电量是多少"))
        self.assertNotEqual(result.intent, "clarification")


class ResumeTenantTest(unittest.TestCase):
    def history(self, previous: str, assistant: str, current: str) -> list[dict[str, str]]:
        return [
            {"role": "user", "content": previous},
            {"role": "assistant", "content": assistant},
            {"role": "user", "content": current},
        ]

    def test_tenant_name_reply_is_merged(self) -> None:
        instance = agent()
        merged = instance._resume_clarification(
            "亨通",
            self.history(
                "查询一下昨日每个冷站的scop值，小时维度的",
                "### 需要确认租户\n\n1. **南网能源**\n2. **亨通**",
                "亨通",
            ),
        )
        self.assertIsNotNone(merged)
        self.assertIn("冷站", merged or "")
        self.assertIn("亨通", merged or "")

    def test_index_reply_maps_to_tenant_choice(self) -> None:
        instance = agent()
        choices = tenant_choices()
        merged = instance._resume_clarification(
            "2",
            self.history(
                "查询一下昨日每个冷站的scop值，小时维度的",
                "### 需要确认租户\n\n请直接回复序号",
                "2",
            ),
        )
        self.assertIsNotNone(merged)
        self.assertIn(choices[1][0], merged or "")

    def test_plain_tenant_reply_without_prompt_is_ignored(self) -> None:
        instance = agent()
        self.assertIsNone(
            instance._resume_clarification(
                "亨通",
                self.history("昨天用电量是多少", "昨天用电 1200 kWh", "亨通"),
            )
        )


if __name__ == "__main__":
    unittest.main()
