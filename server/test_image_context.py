"""带图片的问题：图里只有设备名/编号时，按标识去查库而不是直接拒答。"""
from __future__ import annotations

import asyncio
import unittest
from datetime import date

import agent as agent_module
from agent import EnergyAgent
from providers import MockProvider
from test_agent_tools import FakeLLM


class FakeInvestigation:
    answer = "### 结论\n4-AH09-2 今日用电 12.3 kWh。"
    facts = {"sql_log": [{"tool": "run_sql", "sql": "SELECT 1"}]}
    steps = [{"tool": "run_sql", "ok": True, "rows": 1}]


class ImageContextAgentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.agent = EnergyAgent(MockProvider(), FakeLLM([]), today=date(2026, 12, 4))
        self.calls: dict = {}
        self._old_save = agent_module.investigations.save
        agent_module.investigations.save = lambda **kwargs: None

    def tearDown(self) -> None:
        agent_module.investigations.save = self._old_save

    def _patch_investigation(self, result=None):
        async def fake_try(question, intent, requested_tenant, tenant_facts, context, **kwargs):
            self.calls["question"] = question
            self.calls["force"] = kwargs.get("force")
            return result

        self.agent._try_investigation = fake_try

    def test_image_context_goes_to_tool_loop(self) -> None:
        self._patch_investigation(FakeInvestigation())
        result = asyncio.run(
            self.agent.answer(
                "再调查一下图中表计的今日用电量",
                image_context="设备名称：工艺冷水机4\n表计编号：4-AH09-2",
            )
        )

        self.assertIn("设备名称：工艺冷水机4", self.calls["question"])
        self.assertIn("4-AH09-2", self.calls["question"])
        self.assertTrue(self.calls["force"])
        self.assertIn("12.3", result.answer)
        self.assertEqual(result.facts["mode"], "image+db")
        self.assertEqual(
            result.facts["image_identifiers"], "设备名称：工艺冷水机4\n表计编号：4-AH09-2"
        )

    def test_image_context_failure_does_not_fall_back_to_tenant_total(self) -> None:
        self._patch_investigation(None)
        result = asyncio.run(
            self.agent.answer("查今日用电量", image_context="表计编号：4-AH09-2")
        )

        self.assertEqual(result.title, "查询未完成")
        self.assertIn("4-AH09-2", result.answer)
        self.assertIn("没有完成查询", result.answer)
        self.assertNotIn("kWh", result.answer)

    def test_image_context_skips_metric_templates(self) -> None:
        """图片问题不能被“表计数量/租户总量”这类模板截走。"""

        async def boom(*args, **kwargs):
            raise AssertionError("带图问题不应走模板指标")

        self.agent._semantic_result = boom
        self._patch_investigation(FakeInvestigation())
        result = asyncio.run(
            self.agent.answer("这台表计今天用了多少电？", image_context="表计编号：A-102")
        )
        self.assertEqual(result.facts["mode"], "image+db")
        self.assertIn("12.3", result.answer)

    def test_question_with_image_keeps_original_question(self) -> None:
        text = EnergyAgent._question_with_image("查今日用电量", "表计编号：4-AH09-2")
        self.assertIn("用户问题：查今日用电量", text)
        self.assertIn("表计编号：4-AH09-2", text)
        self.assertIn("不是查询结果", text)
        self.assertIn("查不到", text)


if __name__ == "__main__":
    unittest.main()
