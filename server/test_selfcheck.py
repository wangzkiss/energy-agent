"""答案自检清单的单测（不连库、不调模型）。"""
from __future__ import annotations

import unittest

from selfcheck import annotation, run


class SelfCheckTest(unittest.TestCase):
    def test_missing_tenant_is_flagged(self) -> None:
        issues = run(
            "### 结论\n\n昨日用电量 1200 kWh（2026-11-19）。",
            {"time_range": {"start": "2026-11-19", "end": "2026-11-19"}},
            "energy",
        )
        self.assertIn("tenant", [issue.key for issue in issues])

    def test_tenant_in_answer_or_facts_passes(self) -> None:
        facts = {
            "tenant": {"name": "亨通", "tenant_id": 1041},
            "time_range": {"start": "2026-11-19", "end": "2026-11-19"},
            "verify": {"unverified": 0},
        }
        issues = run("亨通昨日用电 1200 kWh（2026-11-19）。", facts, "energy")
        self.assertEqual([issue.key for issue in issues], [])

    def test_missing_time_range_is_flagged(self) -> None:
        issues = run(
            "亨通用电量 1200 kWh。",
            {"tenant": {"name": "亨通", "tenant_id": 1041}},
            "energy",
        )
        self.assertIn("time", [issue.key for issue in issues])

    def test_unverified_numbers_are_reported(self) -> None:
        issues = run(
            "亨通 2026-11-19 用电 1200 kWh。",
            {
                "tenant": {"name": "亨通", "tenant_id": 1041},
                "time_range": {"start": "2026-11-19", "end": "2026-11-19"},
                "verify": {"unverified": 3},
            },
            "energy",
        )
        self.assertIn("numbers", [issue.key for issue in issues])

    def test_unverified_list_form_is_supported(self) -> None:
        issues = run(
            "亨通 2026-11-19 用电 1200 kWh。",
            {
                "tenant": {"name": "亨通", "tenant_id": 1041},
                "time_range": {"start": "2026-11-19", "end": "2026-11-19"},
                "verify": {"unverified": ["1200"]},
            },
            "energy",
        )
        numbers = [issue for issue in issues if issue.key == "numbers"]
        self.assertEqual(len(numbers), 1)
        self.assertIn("1 个数字", numbers[0].label)

    def test_zero_claim_without_evidence_is_info(self) -> None:
        issues = run(
            "亨通 2026-11-19 用电为 0 kWh。",
            {
                "tenant": {"name": "亨通", "tenant_id": 1041},
                "time_range": {"start": "2026-11-19", "end": "2026-11-19"},
            },
            "energy",
        )
        zero = [issue for issue in issues if issue.key == "zero"]
        self.assertEqual(len(zero), 1)
        self.assertEqual(zero[0].level, "info")

    def test_zero_with_empty_table_evidence_passes(self) -> None:
        issues = run(
            "亨通 2026-11-19 用电为 0 kWh，因为该表 0 行（空表）。",
            {
                "tenant": {"name": "亨通", "tenant_id": 1041},
                "time_range": {"start": "2026-11-19", "end": "2026-11-19"},
            },
            "energy",
        )
        self.assertNotIn("zero", [issue.key for issue in issues])

    def test_knowledge_intent_is_skipped(self) -> None:
        self.assertEqual(run("SCOP = 冷量 / 耗电。", {}, "knowledge"), [])

    def test_annotation_lists_issues(self) -> None:
        issues = run("昨日用电 1200 kWh。", {}, "energy")
        text = annotation(issues)
        self.assertIn("### 自检", text)
        self.assertIn("未写明租户", text)


if __name__ == "__main__":
    unittest.main()
