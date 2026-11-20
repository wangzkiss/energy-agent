"""观察渲染：超预算时保留头部结论，而不是把最早的证据整段丢掉。"""
from __future__ import annotations

import unittest

from investigator import OBSERVATION_BUDGET, DataInvestigator


def obs(step: int, size: int = 3000) -> dict:
    return {
        "step": step,
        "tool": "run_sql",
        "args": {"sql": f"SELECT {step}"},
        "ok": True,
        "summary": f"OBS{step} " + "x" * size,
    }


class ObservationRenderingTest(unittest.TestCase):
    def test_keeps_earliest_and_latest_under_budget(self) -> None:
        observations = [obs(step) for step in range(1, 13)]
        text = DataInvestigator._render_observations(observations)
        self.assertLessEqual(len(text), OBSERVATION_BUDGET + 600)
        self.assertIn("OBS1", text, "最早的结论被整段丢弃了")
        self.assertIn("OBS12", text, "最近的结果必须保留")
        self.assertIn("压缩", text)

    def test_small_history_is_untouched(self) -> None:
        text = DataInvestigator._render_observations([obs(1, 50), obs(2, 50)])
        self.assertIn("OBS1", text)
        self.assertIn("OBS2", text)
        self.assertNotIn("压缩", text)

    def test_empty_history_is_empty(self) -> None:
        self.assertEqual(DataInvestigator._render_observations([]), "")


if __name__ == "__main__":
    unittest.main()
