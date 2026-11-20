"""答案自检清单：交付前用规则核对“租户/时间/口径/空表/数字回验”。

对标 deepseek-harness 的 verification-before-completion：不追求把结论改对，
而是把“这份结论缺了什么”显式告诉用户，避免空表当 0、漏写租户这类误导。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from tenants import TENANT_CATALOG

# 这些意图不产出数据结论，不需要数据口径检查。
SKIP_INTENTS = frozenset(
    {
        "knowledge",
        "memory",
        "capability",
        "clarification",
        "tenants",
        "identity",
        "help",
    }
)

DATE_HINTS = re.compile(r"\d{4}-\d{2}-\d{2}|昨日|昨天|今天|近\s*\d+\s*天|小时")
UNIT_HINTS = ("kWh", "kwh", "KWH", "℃", "°C", "COP", "SCOP", "元", "%")
ZERO_CLAIM = re.compile(r"(?:为|是|等于|=)\s*0(?:\.0+)?\s*(?:kWh|℃|度|元)?")
EMPTY_EVIDENCE = ("0 行", "空表", "无数据", "没有数据", "未接入")

TENANT_NAMES = tuple(tenant.name for tenant in TENANT_CATALOG if tenant.name) + ("南网",)


@dataclass
class CheckIssue:
    key: str
    label: str
    detail: str
    level: str = "warn"

    def as_facts(self) -> dict[str, str]:
        return {"key": self.key, "label": self.label, "level": self.level}


def _mentions_tenant(answer: str) -> bool:
    return any(name in answer for name in TENANT_NAMES) or "租户" in answer


def run(answer: str, facts: dict | None, intent: str) -> list[CheckIssue]:
    """返回不通过的检查项；通过的项不返回。"""
    if intent in SKIP_INTENTS or not answer.strip():
        return []
    facts = facts if isinstance(facts, dict) else {}
    issues: list[CheckIssue] = []

    has_tenant_fact = isinstance(facts.get("tenant"), dict) and bool(
        facts["tenant"].get("name") or facts["tenant"].get("tenant_id")
    )
    if not has_tenant_fact and not _mentions_tenant(answer):
        issues.append(
            CheckIssue(
                "tenant",
                "未写明租户",
                "结论没有标注租户；不同租户的库是隔离的，换租户数字会完全不同。",
            )
        )

    time_fact = isinstance(facts.get("time_range"), dict) and bool(
        facts["time_range"].get("start")
    )
    if not time_fact and not DATE_HINTS.search(answer):
        issues.append(
            CheckIssue("time", "未写明时间范围", "结论没有写清统计的是哪段时间。")
        )

    if not any(hint in answer for hint in UNIT_HINTS) and "口径" not in answer:
        issues.append(
            CheckIssue(
                "caliber",
                "未写明口径/单位",
                "没有说明指标口径或单位，读者无法判断数字含义。",
                level="info",
            )
        )

    verify = facts.get("verify") if isinstance(facts.get("verify"), dict) else {}
    raw_unverified = verify.get("unverified")
    if isinstance(raw_unverified, (list, tuple, set, dict)):
        unverified = len(raw_unverified)
    else:
        try:
            unverified = int(raw_unverified or 0)
        except (TypeError, ValueError):
            unverified = 0
    if unverified > 0:
        issues.append(
            CheckIssue(
                "numbers",
                f"{unverified} 个数字未在证据里找到",
                "答案里的数字与工具返回结果对不上，可能是估算或笔误。",
            )
        )

    zero = ZERO_CLAIM.search(answer) is not None
    empty_evidence = any(hint in answer for hint in EMPTY_EVIDENCE)
    if zero and not empty_evidence:
        issues.append(
            CheckIssue(
                "zero",
                "出现 0 但未说明依据",
                "0 可能来自空表/未接入，而不是真的没有消耗。",
                level="info",
            )
        )

    return issues


def annotation(issues: list[CheckIssue]) -> str:
    if not issues:
        return ""
    lines = ["", "### 自检", ""]
    for issue in issues:
        mark = "⚠" if issue.level == "warn" else "·"
        lines.append(f"- {mark} **{issue.label}**：{issue.detail}")
    return "\n".join(lines) + "\n"


__all__ = ["CheckIssue", "SKIP_INTENTS", "annotation", "run"]
