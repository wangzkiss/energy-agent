"""反馈落盘与提示词片段的单测（不连库、不调模型）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import feedback


class FeedbackTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._feedback_dir = feedback.FEEDBACK_DIR
        self._conversation_dir = feedback.CONVERSATION_DIR
        feedback.FEEDBACK_DIR = root / "feedback"
        feedback.CONVERSATION_DIR = root / "conversations"

    def tearDown(self) -> None:
        feedback.FEEDBACK_DIR = self._feedback_dir
        feedback.CONVERSATION_DIR = self._conversation_dir
        self.tmp.cleanup()

    def test_put_and_items_roundtrip(self) -> None:
        item = feedback.put(
            "session-1",
            "msg-1",
            "down",
            comment="数字和表格对不上",
            question="这个月总用电多少？",
            answer="本月总用电 123 kWh",
        )
        self.assertEqual(item["rating"], "down")
        rows = feedback.items("session-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["comment"], "数字和表格对不上")
        self.assertEqual(rows[0]["question"], "这个月总用电多少？")

    def test_update_keeps_creation_time_and_replaces_comment(self) -> None:
        first = feedback.put("s", "m", "down", comment="", question="q")
        feedback.put("s", "m", "up", comment="改成满意了", question="q")
        rows = feedback.items("s")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rating"], "up")
        self.assertEqual(rows[0]["comment"], "改成满意了")
        self.assertEqual(rows[0]["created_at"], first["created_at"])

    def test_delete_appends_tombstone(self) -> None:
        feedback.put("s", "m1", "up")
        feedback.put("s", "m2", "down")
        feedback.delete("s", "m1")
        rows = feedback.items("s")
        self.assertEqual([row["message_id"] for row in rows], ["m2"])

    def test_invalid_payloads_raise(self) -> None:
        with self.assertRaises(ValueError):
            feedback.put("", "m", "up")
        with self.assertRaises(ValueError):
            feedback.put("s", "", "up")
        with self.assertRaises(ValueError):
            feedback.put("s", "m", "meh")
        with self.assertRaises(ValueError):
            feedback.put("s", "m", "down", comment="x" * 2001)

    def test_context_block_only_uses_negative_feedback(self) -> None:
        self.assertEqual(feedback.context_block("s"), "")
        feedback.put("s", "m1", "up", comment="这个好")
        self.assertEqual(feedback.context_block("s"), "")
        feedback.put(
            "s",
            "m2",
            "down",
            comment="口径写错了",
            question="A1 座楼层排名",
            answer="A1 座总量第一",
        )
        text = feedback.context_block("s")
        self.assertIn("<user_feedback>", text)
        self.assertIn("口径写错了", text)
        self.assertIn("A1 座楼层排名", text)
        self.assertNotIn("这个好", text)

    def test_context_block_limits_to_recent_items(self) -> None:
        for index in range(8):
            feedback.put("s", f"m{index}", "down", comment=f"原因{index}")
        text = feedback.context_block("s", limit=2)
        self.assertIn("原因6", text)
        self.assertIn("原因7", text)
        self.assertNotIn("原因0", text)

    def test_turn_record_and_read(self) -> None:
        feedback.record_turn("s", "q1", "a1", intent="total", request_id="r1")
        feedback.record_turn("s", "q2", "a2", intent="trend", request_id="r2")
        rows = feedback.read_turns("s")
        self.assertEqual([row["question"] for row in rows], ["q1", "q2"])
        self.assertEqual(rows[0]["intent"], "total")

    def test_ids_are_sanitized(self) -> None:
        with self.assertRaises(ValueError):
            feedback.put("../etc", "m", "up")
        feedback.record_turn("../etc", "q", "a")
        self.assertEqual(feedback.read_turns("../etc"), [])


class FeedbackPromptTest(unittest.TestCase):
    """反馈上下文要真的进入模型提示词（summary 和调查循环两条路径）。"""

    class FakeLLM:
        configured = True
        model = "fake"
        protocol = "anthropic"

        def __init__(self) -> None:
            self.system = ""

        async def complete(self, system: str, user: str, max_tokens: int = 0) -> str:
            self.system = system
            return "ok"

    def setUp(self) -> None:
        from types import SimpleNamespace

        from agent import EnergyAgent

        self.llm = self.FakeLLM()
        config = SimpleNamespace(
            agent_max_steps=4,
            agent_skills=False,
            agent_caliber_memory=False,
        )
        self.agent = EnergyAgent(object(), self.llm, config=config)

    def test_narrate_includes_hint(self) -> None:
        import asyncio

        token = feedback.set_hint("<user_feedback>口径写错了</user_feedback>")
        try:
            asyncio.run(self.agent._narrate("本月总用电", {"result": {"value": 1}}))
        finally:
            feedback.reset_hint(token)
        self.assertIn("<user_feedback>", self.llm.system)

    def test_investigator_prompt_includes_hint(self) -> None:
        token = feedback.set_hint("<user_feedback>不要拿表计排名冒充楼层</user_feedback>")
        try:
            extra = self.agent.investigator._prompt_extra("楼层排名", None)
        finally:
            feedback.reset_hint(token)
        self.assertIn("不要拿表计排名冒充楼层", extra)

    def test_no_hint_keeps_prompt_clean(self) -> None:
        import asyncio

        asyncio.run(self.agent._narrate("本月总用电", {"result": {"value": 1}}))
        self.assertNotIn("<user_feedback>", self.llm.system)


if __name__ == "__main__":
    unittest.main()
