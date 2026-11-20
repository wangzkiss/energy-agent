"""答案数字回验：把最终答案里的数字对回查询结果，对不上的显式标注。

设计原则：
- **宁可漏报，不要误报**。对不上不判"错误"，只写"未能在查询结果中直接对上"。
- 允许合理的换算与派生：四舍五入、万/亿、百分比与小数互转、两数之和/差/比值。
- 跳过非数据数字：日期、行号、`LIMIT 200`、表名/字段名里的数字。
"""
from __future__ import annotations

import bisect
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "Number",
    "VerifyReport",
    "add_evidence",
    "begin_evidence",
    "collect_answer_numbers",
    "collect_evidence",
    "reset_evidence",
    "take_evidence",
    "verify_answer",
]

# 这些键里是问题/答案/SQL 原文，不是数据，不能当证据。
SKIP_KEYS = {
    "answer",
    "question",
    "sql",
    "tool_calls",
    "sql_log",
    "conversation",
    "verify",
}

DATE_PATTERNS = (
    re.compile(r"\d{4}-\d{2}-\d{2}"),
    re.compile(r"\d{4}/\d{2}/\d{2}"),
    re.compile(r"\d{4}年\d{1,2}月(?:\d{1,2}日)?"),
    re.compile(r"\d{1,2}月\d{1,2}日"),
    re.compile(r"\d{1,2}:\d{2}(?::\d{2})?"),
)

# 数字前后不能紧挨字母/下划线/点，避免把 top10、v2、1.2.3 当成数据；
# 支持千分位（43,353.8 是一个数，不是 43 和 353.8）。
NUMBER_RE = re.compile(
    r"(?<![\w.])-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\w.])"
)

SCALE_WORDS = {"万": 1e4, "亿": 1e8, "千": 1e3}

Evidence = ContextVar[list[Any]]("answer_evidence", default=None)  # type: ignore[assignment]


@dataclass(frozen=True)
class Number:
    raw: str
    value: float
    decimals: int


@dataclass
class VerifyReport:
    checked: int = 0
    unverified: list[dict[str, Any]] = field(default_factory=list)

    @property
    def verified(self) -> int:
        return max(self.checked - len(self.unverified), 0)

    @property
    def ratio(self) -> float:
        return self.verified / self.checked if self.checked else 1.0

    def as_facts(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "verified": self.verified,
            "ratio": round(self.ratio, 3),
            "unverified": [item["raw"] for item in self.unverified],
        }

    def annotation(self, limit: int = 6) -> str:
        """给答案追加的核对说明；没有未核实数字时返回空串。"""
        if not self.unverified:
            return ""
        tokens: list[str] = []
        for item in self.unverified:
            if item["raw"] not in tokens:
                tokens.append(item["raw"])
            if len(tokens) >= limit:
                break
        more = len(self.unverified) - len(tokens)
        listed = "、".join(tokens) + (f" 等 {len(self.unverified)} 处" if more > 0 else "")
        return (
            "\n\n### 数字核对\n\n"
            f"- 答案里共 {self.checked} 个数字，{self.verified} 个能在查询结果中直接对上；"
            f"以下数字未能直接对上，请以“查询记录”里的原始结果为准：{listed}。"
        )


def _is_date_position(text: str, start: int, end: int) -> bool:
    for pattern in DATE_PATTERNS:
        for match in pattern.finditer(text):
            if match.start() <= start and end <= match.end():
                return True
            if match.start() > start:
                break
    return False


QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"), ('"', '"'), ("'", "'"))


def _in_quotes(text: str, start: int) -> bool:
    """引号里的数字通常是示例/建议（“近 7 天用电趋势”），不是数据。"""
    for left, right in QUOTE_PAIRS:
        if left == right:
            if text.count(left, 0, start) % 2 == 1:
                return True
            continue
        if text.rfind(left, 0, start) > text.rfind(right, 0, start):
            return True
    return False


def _is_noise(text: str, start: int, end: int) -> bool:
    window = text[max(0, start - 12) : start].lower()
    if any(word in window for word in ("limit", "top", "offset")):
        return True
    if text[max(0, start - 2) : start] == "第":
        return True
    if _in_quotes(text, start):
        return True
    if _is_date_position(text, start, end):
        return True
    # 行首编号：1. / 1、/ 1)
    line_start = text.rfind("\n", 0, start) + 1
    prefix = text[line_start:start].strip()
    if prefix in {"", "-", "*", "|"} and text[end : end + 1] in {".", "、", ")"}:
        return True
    return False


def collect_answer_numbers(text: str) -> list[Number]:
    """从答案里取"数据型数字"，已跳过日期、编号、LIMIT/top 等噪声。"""
    numbers: list[Number] = []
    for match in NUMBER_RE.finditer(text):
        start, end = match.span()
        if _is_noise(text, start, end):
            continue
        raw = match.group(0)
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        # “1.2 万”允许中间有空格
        tail = text[end : end + 2].lstrip()[:1]
        if tail in SCALE_WORDS:
            value *= SCALE_WORDS[tail]
        decimals = len(raw.split(".", 1)[1]) if "." in raw else 0
        numbers.append(Number(raw=raw, value=value, decimals=decimals))
    return numbers


def collect_evidence(payload: Any) -> set[float]:
    """递归收集证据里的数字（结构化数值 + 文本里的数字 + 列级聚合）。

    列级聚合与行内小计（同一行 8 个以内数字的任意组合和）是为了让
    "88 台 = 各站相加""26 台 = 该站各类设备相加"这类模型自己算出的汇总值
    也能对上，不误报成凭空数字。
    """
    values: set[float] = set()

    def add_subset_sums(numbers: list[float]) -> None:
        if len(numbers) < 2 or len(numbers) > 8:
            return
        for mask in range(1, 1 << len(numbers)):
            bits = bin(mask).count("1")
            if bits < 2:
                continue
            values.add(sum(numbers[index] for index in range(len(numbers)) if mask >> index & 1))

    def add_row_stats(rows: list[Any]) -> None:
        numeric: dict[str, list[float]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_values: list[float] = []
            for key, value in row.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                numeric.setdefault(str(key), []).append(float(value))
                row_values.append(float(value))
            add_subset_sums(row_values)
        for column in numeric.values():
            if len(column) < 2:
                continue
            values.add(sum(column))
            values.add(max(column))
            values.add(min(column))

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 6 or node is None:
            return
        if isinstance(node, bool):
            return
        if isinstance(node, (int, float)):
            values.add(float(node))
            return
        if isinstance(node, str):
            for match in NUMBER_RE.finditer(node):
                try:
                    values.add(float(match.group(0).replace(",", "")))
                except ValueError:
                    continue
            return
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key) in SKIP_KEYS:
                    continue
                walk(value, depth + 1)
            return
        if isinstance(node, (list, tuple)):
            items = list(node[:200])
            add_row_stats(items)
            for item in items:
                walk(item, depth + 1)

    walk(payload)
    return values


def _expand(values: set[float]) -> set[float]:
    """允许常见派生：百分比与小数互转、两数之和/差/比值。

    只做 ×100/÷100 的换算：千分位（×1000）会让 "999" 和 "1.0" 这种
    完全无关的数字误判为命中，宁可少放行也不要误报。
    """
    expanded = set(values)
    for value in values:
        expanded.add(value * 100.0)
        expanded.add(value * 0.01)
    sample = sorted(values)[:120]
    for i, left in enumerate(sample):
        for right in sample[i + 1 :]:
            expanded.add(left + right)
            expanded.add(left - right)
            expanded.add(right - left)
            expanded.add((left + right) / 2)
            if right:
                expanded.add(left / right * 100)
                expanded.add(left / right)
            if left:
                expanded.add(right / left * 100)
                expanded.add(right / left)
    return expanded


def _matches(number: Number, candidates: list[float]) -> bool:
    """在有序候选里找邻域匹配：容差最大 1.0，所以只看 [v-1, v+1] 这段。"""
    low = bisect.bisect_left(candidates, number.value - 1.0)
    high = bisect.bisect_right(candidates, number.value + 1.0)
    for index in range(low, high):
        candidate = candidates[index]
        tolerance = 0.5 * 10 ** (-min(number.decimals, 3)) + min(abs(candidate) * 0.002, 0.5)
        if abs(number.value - candidate) <= tolerance:
            return True
    return False


def verify_answer(answer: str, evidence: Any) -> VerifyReport:
    numbers = collect_answer_numbers(answer)
    report = VerifyReport(checked=len(numbers))
    if not numbers:
        return report
    candidates = sorted(_expand(collect_evidence(evidence)))
    for number in numbers:
        if not _matches(number, candidates):
            report.unverified.append({"raw": number.raw, "value": number.value})
    return report


# ---- 每请求证据收集（ContextVar，避免并发请求串数据） -----------------------


def begin_evidence() -> None:
    Evidence.set([])


def add_evidence(payload: Any) -> None:
    bucket = Evidence.get()
    if bucket is not None:
        bucket.append(payload)


def take_evidence() -> list[Any]:
    return list(Evidence.get() or [])


def reset_evidence() -> None:
    Evidence.set(None)
