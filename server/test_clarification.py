"""澄清只在"裸问题"上触发：带方向词、SCOP、分析类问题都不能被追问打断。"""
from __future__ import annotations

import unittest
from datetime import date

from agent import EnergyAgent
from config import settings
from semantic import plan_question
from test_native_loop import ScriptedLLM


def agent() -> EnergyAgent:
    return EnergyAgent(
        provider=object(),  # type: ignore[arg-type]
        llm=ScriptedLLM(turns=[]),  # type: ignore[arg-type]
        today=date(2026, 11, 20),
        config=settings,
    )


def clarify(question: str):
    instance = agent()
    plan = plan_question(question)
    from agent import ConversationContext

    return instance._clarification(plan, question, ConversationContext())


class ClarificationTest(unittest.TestCase):
    def test_bare_cold_station_asks_with_three_options(self) -> None:
        result = clarify("亨通冷站")
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.intent, "clarification")
        self.assertIn("需要确认口径", result.answer)
        self.assertIn("配置清单", result.answer)
        self.assertIn("用电量", result.answer)
        self.assertIn("冷量", result.answer)
        self.assertEqual(
            result.facts["candidates"],
            ["cold_station_config", "cold_station_electricity", "cold_station_cooling"],
        )

    def test_bare_device_and_meter_ask(self) -> None:
        for question in ("设备", "表计"):
            result = clarify(question)
            self.assertIsNotNone(result, question)
            self.assertIn("序号", result.answer)

    def test_scop_question_is_not_interrupted(self) -> None:
        self.assertIsNone(clarify("亨通每个冷站的scop的值"))

    def test_directional_questions_are_not_interrupted(self) -> None:
        for question in (
            "36 层的空调设备状态怎么样",
            "亨通冷量计和电表怎么对应",
            "亨通冷站用电",
            "亨通冷站配置",
            "亨通昨天用电异常吗",
        ):
            self.assertIsNone(clarify(question), question)

    def test_long_question_is_not_interrupted(self) -> None:
        self.assertIsNone(clarify("帮我看看亨通所有的冷站和它们各自的情况"))


class ResumeClarificationTest(unittest.TestCase):
    def test_digit_reply_resolves_previous_bare_question(self) -> None:
        instance = agent()
        history = [{"role": "user", "content": "亨通冷站"}]
        self.assertEqual(instance._resume_clarification("1", history), "亨通冷站 配置清单")
        self.assertEqual(instance._resume_clarification("2", history), "亨通冷站 用电量")
        self.assertEqual(instance._resume_clarification("3", history), "亨通冷站 冷量")

    def test_digit_reply_skips_current_question_in_history(self) -> None:
        """app 把本轮问题也放进 history，不能把它当“上一轮”。"""
        instance = agent()
        history = [
            {"role": "user", "content": "亨通冷站"},
            {"role": "assistant", "content": "### 需要确认口径\n\n1. 配置清单"},
            {"role": "user", "content": "2"},
        ]
        self.assertEqual(instance._resume_clarification("2", history), "亨通冷站 用电量")

    def test_device_reply_resolves_to_count(self) -> None:
        instance = agent()
        history = [{"role": "user", "content": "设备"}]
        self.assertEqual(instance._resume_clarification("1、", history), "设备 数量")

    def test_out_of_range_or_non_digit_is_ignored(self) -> None:
        instance = agent()
        history = [{"role": "user", "content": "设备"}]
        self.assertIsNone(instance._resume_clarification("9", history))
        self.assertIsNone(instance._resume_clarification("设备呢", history))
        self.assertIsNone(instance._resume_clarification("1", []))

    def test_resolved_question_plans_to_a_metric(self) -> None:
        instance = agent()
        history = [{"role": "user", "content": "亨通冷站"}]
        resolved = instance._resume_clarification("2", history)
        assert resolved is not None
        plan = plan_question(resolved)
        self.assertEqual(plan.key, "cold_station_electricity")


if __name__ == "__main__":
    unittest.main()
