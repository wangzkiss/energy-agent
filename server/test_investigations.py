"""调查事实包（续跑）的单测（不连库、不调模型）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import investigations


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self) -> None:
        self.directory.cleanup()

    def save(self, question="亨通每个冷站昨天的scop", tenant="hengtong"):
        return investigations.save(
            question=question,
            tenant_code=tenant,
            intent="cold_station",
            facts={"tenant": {"code": tenant}, "scop": 4.56, "rows": [{"a": 1}]},
            steps=[{"tool": "run_sql", "ok": True, "rows": 24, "sql": "SELECT 1"}],
            answer="### 结论\nSCOP 4.56",
            directory=self.root,
        )

    def test_save_then_load(self) -> None:
        record_id = self.save()
        self.assertTrue(record_id.startswith("hengtong-"))
        record = investigations.load(record_id, directory=self.root)
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["intent"], "cold_station")
        self.assertEqual(record["facts"]["scop"], 4.56)
        self.assertIn("SCOP 4.56", record["answer_head"])

    def test_find_by_question(self) -> None:
        self.save()
        record = investigations.find("亨通每个冷站昨天的scop", "hengtong", directory=self.root)
        self.assertIsNotNone(record)

    def test_latest_filters_tenant(self) -> None:
        self.save(tenant="hengtong")
        self.save(question="南网能源用电量", tenant="nwdy")
        self.assertEqual(investigations.latest("hengtong", directory=self.root)["tenant_code"], "hengtong")
        self.assertEqual(investigations.latest("", directory=self.root)["tenant_code"], "nwdy")

    def test_latest_empty_directory(self) -> None:
        self.assertIsNone(investigations.latest("hengtong", directory=self.root))

    def test_describe_lists_steps_and_warns(self) -> None:
        record = investigations.load(self.save(), directory=self.root)
        assert record is not None
        text = investigations.describe(record)
        self.assertIn("上次调查", text)
        self.assertIn("run_sql", text)
        self.assertIn("不要重复", text)

    def test_seed_is_bounded(self) -> None:
        record = investigations.load(self.save(), directory=self.root)
        assert record is not None
        record["facts"] = {"big": "x" * 9000}
        seed = investigations.seed(record, limit=500)
        self.assertIn("resumed_investigation", seed)
        self.assertLessEqual(len(seed["resumed_investigation"]["facts"]), 500)

    def test_prune_keeps_newest(self) -> None:
        for index in range(investigations.MAX_RECORDS + 5):
            self.save(question=f"问题 {index}")
        kept = list(self.root.glob("*.json"))
        self.assertLessEqual(len(kept), investigations.MAX_RECORDS)

    def test_continue_words(self) -> None:
        for question in ("继续上次调查", "接着查冷量", "往下查"):
            self.assertTrue(investigations.is_continue(question), question)
        for question in ("亨通昨天用电", "冷站清单"):
            self.assertFalse(investigations.is_continue(question), question)


class AgentSaveTest(unittest.TestCase):
    def test_investigation_result_persists_record(self) -> None:
        from datetime import date

        from agent import EnergyAgent
        from config import settings
        from test_native_loop import ScriptedLLM

        class Result:
            facts = {"tenant": {"code": "hengtong", "name": "亨通", "tenant_id": 1041}}
            steps = [{"tool": "run_sql", "ok": True, "rows": 24}]
            answer = "SCOP 4.56"

            def __bool__(self) -> bool:
                return True

        with tempfile.TemporaryDirectory() as directory:
            original = investigations.STORE_DIR
            investigations.STORE_DIR = Path(directory)
            try:
                instance = EnergyAgent(
                    provider=object(),  # type: ignore[arg-type]
                    llm=ScriptedLLM(turns=[]),  # type: ignore[arg-type]
                    today=date(2026, 11, 20),
                    config=settings,
                )
                result = instance._investigation_result(
                    "cold_station",
                    "标题",
                    "亨通每个冷站昨天的scop",
                    Result(),
                    __import__("agent").ConversationContext(),
                    False,
                )
                self.assertIn("investigation_id", result.facts)
                record = investigations.load(
                    result.facts["investigation_id"], directory=Path(directory)
                )
                self.assertIsNotNone(record)
            finally:
                investigations.STORE_DIR = original


if __name__ == "__main__":
    unittest.main()
