"""技能按需加载与口径记忆的单测（不连库、不调模型）。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

import caliber
from config import settings
from investigator import DataInvestigator
from skills import match_skills, prompt_for


class SkillMatchTest(unittest.TestCase):
    def test_scop_question_loads_scop_skill(self) -> None:
        names = [skill.name for skill in match_skills("查询一下昨日每个冷站的scop值")]
        self.assertIn("scop", names)

    def test_hourly_question_loads_hourly_skill(self) -> None:
        names = [skill.name for skill in match_skills("查询一下昨日每个冷站的scop值，小时维度的")]
        self.assertEqual(names[:2], ["scop", "scop_hourly"])

    def test_algorithm_question_loads_algo_skill(self) -> None:
        names = [skill.name for skill in match_skills("昨天算法预测的冷负荷准吗")]
        self.assertIn("algo", names)

    def test_unrelated_question_loads_nothing(self) -> None:
        self.assertEqual(match_skills("今天天气怎么样"), [])
        self.assertEqual(prompt_for("今天天气怎么样"), "")

    def test_prompt_contains_caliber_and_pitfalls(self) -> None:
        text = prompt_for("每个冷站昨天的scop")
        self.assertIn("SCOP = 冷量", text)
        self.assertIn("algo_overview_kpi", text)


class CaliberTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "caliber.json"

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_roundtrip(self) -> None:
        caliber.remember(
            "hengtong",
            "cold_station:scop",
            "每个冷站昨天的scop",
            "SCOP 4.56，用电 48,538.5 kWh",
            path=self.path,
        )
        entries = caliber.entries("hengtong", path=self.path)
        self.assertIn("cold_station:scop", entries)
        self.assertIn("4.56", entries["cold_station:scop"]["answer"])

    def test_describe_mentions_numbers_and_warning(self) -> None:
        caliber.remember("hengtong", "cold_station:scop", "问", "SCOP 4.56", path=self.path)
        text = caliber.describe("hengtong", path=self.path)
        self.assertIn("口径记忆", text)
        self.assertIn("必须重新计算", text)
        self.assertIn("4.56", text)

    def test_missing_tenant_returns_empty(self) -> None:
        self.assertEqual(caliber.describe("nobody", path=self.path), "")

    def test_latest_entry_wins_and_topics_are_capped(self) -> None:
        for index in range(20):
            caliber.remember("hengtong", f"t{index}", "问", f"值 {index}", path=self.path)
        entries = caliber.entries("hengtong", path=self.path)
        self.assertLessEqual(len(entries), caliber.MAX_TOPICS)
        self.assertIn("t19", entries)

    def test_topic_merges_by_metric(self) -> None:
        self.assertEqual(caliber.topic_of("cold_station", "昨天的 scop 多少"), "cold_station:scop")
        self.assertEqual(caliber.topic_of("energy", "昨天用电量"), "energy")


class PromptExtraTest(unittest.TestCase):
    def test_prompt_extra_includes_skill_and_memory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "caliber.json"
            caliber.remember("hengtong", "cold_station:scop", "问", "SCOP 4.56", path=path)
            original = caliber.DEFAULT_PATH
            caliber.DEFAULT_PATH = path
            try:
                investigator = DataInvestigator(llm=None, config=settings)
                extra = investigator._prompt_extra(
                    "亨通每个冷站昨天的scop", {"code": "hengtong"}
                )
                self.assertIn("技能：冷站 SCOP 分析", extra)
                self.assertIn("口径记忆", extra)
                no_memory = investigator._prompt_extra("今天天气", {"code": "hengtong"})
                self.assertNotIn("SCOP = 冷量", no_memory)
            finally:
                caliber.DEFAULT_PATH = original


if __name__ == "__main__":
    unittest.main()
