"""数字回验：宁可漏报不可误报，重点覆盖真实答案里的常见写法。"""
from __future__ import annotations

import unittest

from verifier import (
    VerifyReport,
    add_evidence,
    begin_evidence,
    collect_answer_numbers,
    collect_evidence,
    reset_evidence,
    take_evidence,
    verify_answer,
)


class AnswerNumberTest(unittest.TestCase):
    def raw_texts(self, text: str) -> list[str]:
        return [item.raw for item in collect_answer_numbers(text)]

    def test_reads_plain_numbers_with_units(self) -> None:
        self.assertEqual(self.raw_texts("共 88 台，合计 1234.5 kWh，比例 27%"), ["88", "1234.5", "27"])

    def test_thousands_separator_is_one_number(self) -> None:
        numbers = collect_answer_numbers("用电 43,353.8 kWh，冷量 221,129 kWh")
        self.assertEqual([item.value for item in numbers], [43353.8, 221129.0])

    def test_skips_dates_and_times(self) -> None:
        self.assertEqual(self.raw_texts("2026-11-18 到 2026-11-19，12:30 更新"), [])

    def test_skips_sql_limits_and_rank_words(self) -> None:
        self.assertEqual(self.raw_texts("LIMIT 200 行；top10；第 3 名"), [])

    def test_skips_identifiers(self) -> None:
        self.assertEqual(self.raw_texts("dm_eo_e_meter_di、tenant_id 字段、v2"), [])

    def test_skips_numbers_inside_quoted_suggestions(self) -> None:
        self.assertEqual(self.raw_texts("可以继续问：「荣耀近 7 天用电趋势？」"), [])
        self.assertEqual(self.raw_texts("可以继续问：\"近 7 天趋势\""), [])

    def test_wan_scale(self) -> None:
        numbers = collect_answer_numbers("总用电 1.2 万 kWh")
        self.assertEqual([round(item.value, 1) for item in numbers], [12000.0])


class VerifyTest(unittest.TestCase):
    def test_exact_and_rounded_values_pass(self) -> None:
        evidence = {"value": 24.152, "count": 88, "ratio": 0.2731}
        report = verify_answer("室温 24.2℃，设备 88 台，占比 27.3%。", evidence)
        self.assertEqual(report.checked, 3)
        self.assertEqual(report.unverified, [])
        self.assertEqual(report.ratio, 1.0)

    def test_derived_sum_and_ratio_pass(self) -> None:
        evidence = {"a": 40.0, "b": 60.0}
        report = verify_answer("合计 100，占比 40%。", evidence)
        self.assertEqual(report.unverified, [])

    def test_derived_division_and_average_pass(self) -> None:
        # SCOP 这类比值、以及"平均值"都是模型从证据里算出来的，不该被当成凭空数字。
        report = verify_answer("SCOP 4.62，平均 24.1℃", {"cooling": 18891.0, "power": 4089.0, "a": 24.0, "b": 24.2})
        self.assertEqual(report.unverified, [])

    def test_percent_of_fraction_passes(self) -> None:
        report = verify_answer("占比 27%", {"ratio": 0.27})
        self.assertEqual(report.unverified, [])

    def test_unmatched_number_is_reported(self) -> None:
        report = verify_answer("室温 24.2℃，设备 99 台。", {"value": 24.152, "count": 88})
        self.assertEqual([item["raw"] for item in report.unverified], ["99"])
        self.assertEqual(report.checked, 2)
        self.assertEqual(report.verified, 1)

    def test_off_by_large_margin_is_flagged(self) -> None:
        report = verify_answer("总用电 1234 kWh", {"value": 1240.0})
        self.assertEqual(len(report.unverified), 1)

    def test_annotation_mentions_tokens(self) -> None:
        report = verify_answer("总量 999", {"value": 12.0})
        text = report.annotation()
        self.assertIn("数字核对", text)
        self.assertIn("999", text)

    def test_no_numbers_no_annotation(self) -> None:
        report = verify_answer("没有可用数据。", {"value": 1.0})
        self.assertEqual(report.checked, 0)
        self.assertEqual(report.annotation(), "")

    def test_empty_report_ratio_is_one(self) -> None:
        self.assertEqual(VerifyReport().ratio, 1.0)


class EvidenceTest(unittest.TestCase):
    def test_skips_answer_and_sql_keys(self) -> None:
        values = collect_evidence({"answer": "12345", "sql": "LIMIT 200", "value": 7})
        self.assertEqual(values, {7.0})

    def test_walks_rows_and_nested(self) -> None:
        values = collect_evidence({"rows": [{"energy": 12.5}, {"energy": 7}], "facts": {"n": "3 台"}})
        self.assertTrue({12.5, 7.0, 3.0}.issubset(values))
        self.assertIn(19.5, values)  # 列求和也算证据

    def test_column_aggregates_are_evidence(self) -> None:
        """模型把一列加起来（88 台 = 各站相加）是合法派生，不该标成未对上。"""
        rows = [{"cnt": 16}, {"cnt": 26}, {"cnt": 44}]
        values = collect_evidence({"rows": rows})
        self.assertIn(86.0, values)
        report = verify_answer("合计 86 台", {"rows": rows})
        self.assertEqual(report.unverified, [])

    def test_row_subset_sum_is_evidence(self) -> None:
        """某站 26 台 = 该站各类设备相加（7 个数），也不能算凭空数字。"""
        rows = [{"chiller": 4, "pump": 4, "fan": 4, "tower": 4, "valve": 8, "a": 1, "b": 1}]
        self.assertIn(26.0, collect_evidence({"rows": rows}))
        self.assertEqual(verify_answer("该站 26 台", {"rows": rows}).unverified, [])

    def test_contextvar_collects_per_request(self) -> None:
        begin_evidence()
        add_evidence({"value": 1})
        add_evidence({"rows": [{"v": 2}]})
        collected = take_evidence()
        self.assertEqual(len(collected), 2)
        self.assertEqual(collect_evidence(collected), {1.0, 2.0})
        reset_evidence()
        add_evidence({"value": 3})  # 关闭收集后不应报错
        self.assertEqual(take_evidence(), [])


if __name__ == "__main__":
    unittest.main()
