"""调查前的“计划阶段”：先给出对象/时间/口径/候选表/验收标准，再决定是否执行。

对标 deepseek-harness 的 plan-mode：不追求通用计划文本，而是把“这次要查什么、
查到什么算完”固化成一份可校验的结构，避免跑满 12 步后才发现对象选错。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# 需要“对象明确”的意图：没写租户就往下查，等于替用户猜客户。
TENANT_REQUIRED_INTENTS = frozenset(
    {
        "cold_station",
        "room_temp",
        "energy",
        "alarm",
        "device",
        "data_quality",
        "ranking",
        "compare",
        "efficiency",
        "cost",
        "carbon",
    }
)

# 各意图默认要看的业务表（不含 algo_*：算法表只在“算法”问题里查）。
CANDIDATE_TABLES: dict[str, tuple[str, ...]] = {
    "cold_station": (
        "eo_energy_saving_cooling_base_configs",
        "dm_eo_e_meter_hi",
    ),
    "room_temp": ("dm_eo_d_room_temp_hi",),
    "energy": ("dm_eo_e_meter_di", "dm_eo_e_meter_hi"),
    "alarm": ("dwr_eo_alarm_di",),
    "device": ("dim_eo_d_device",),
    "data_quality": ("dm_eo_e_meter_di",),
    "efficiency": ("dm_eo_e_meter_di", "dm_eo_d_device_production_di"),
}

INTENT_OBJECTS: dict[str, str] = {
    "cold_station": "冷站",
    "room_temp": "房间/楼层",
    "energy": "用能对象",
    "alarm": "告警设备",
    "device": "设备",
    "data_quality": "表计",
    "ranking": "排名对象",
    "compare": "对比对象",
    "efficiency": "能效对象",
    "carbon": "碳排放对象",
    "cost": "电费对象",
}


@dataclass
class InvestigationPlan:
    question: str
    intent: str
    tenant: str
    object_label: str
    time_range: str
    metric: str
    candidates: tuple[str, ...] = ()
    acceptance: tuple[str, ...] = ()
    missing: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ready(self) -> bool:
        return not self.missing

    def summary(self) -> str:
        """推给进度条/前端的单行计划。"""
        parts = [
            f"对象={self.tenant}/{self.object_label}",
            f"时间={self.time_range}",
            f"口径={self.metric}",
        ]
        if self.candidates:
            parts.append("先查=" + "、".join(self.candidates[:2]))
        return "；".join(parts)

    def as_facts(self) -> dict[str, object]:
        return {
            "intent": self.intent,
            "tenant": self.tenant,
            "object": self.object_label,
            "time_range": self.time_range,
            "metric": self.metric,
            "candidates": list(self.candidates),
            "acceptance": list(self.acceptance),
            "missing": list(self.missing),
        }


def build_plan(
    *,
    question: str,
    intent: str,
    tenant_name: str | None,
    object_hint: str = "",
    time_range: str,
    metric: str = "",
    needs_tenant: bool = True,
) -> InvestigationPlan:
    """把已解析出的意图/租户/时间拼成计划；缺对象的放进 missing。"""
    missing: list[str] = []
    tenant = tenant_name or ""
    if needs_tenant and not tenant:
        missing.append("tenant")
    if not time_range:
        missing.append("time_range")
    object_label = object_hint or INTENT_OBJECTS.get(intent, "对象")
    metric_label = metric or INTENT_OBJECTS.get(intent, "指标")
    acceptance = [
        f"结论能落到「{object_label}」这一粒度",
        f"时间范围是「{time_range}」",
    ]
    if metric_label:
        acceptance.append(f"口径写清楚（{metric_label}）")
    return InvestigationPlan(
        question=question,
        intent=intent,
        tenant=tenant or "未指定",
        object_label=object_label,
        time_range=time_range,
        metric=metric_label,
        candidates=CANDIDATE_TABLES.get(intent, ()),
        acceptance=tuple(acceptance),
        missing=tuple(missing),
    )


def tenant_choices(limit: int = 8) -> list[tuple[str, str]]:
    """反问里给出的租户选项；顺序固定，方便用户回序号。"""
    from tenants import TENANT_CATALOG

    named = [(tenant.name, tenant.code) for tenant in TENANT_CATALOG if tenant.name]
    return named[:limit]


def tenant_prompt(tenant_names: list[tuple[str, str]]) -> str:
    """对象缺失时的反问文案；tenant_names 形如 [(名称, code)]。"""
    listing = "\n".join(
        f"{index}. **{name}**" for index, (name, _) in enumerate(tenant_names, start=1)
    )
    return (
        "### 需要确认租户\n\n"
        "这个问题没有指明是哪家客户，而各租户的库是物理隔离的，查错租户会得到完全不同的结论。\n\n"
        f"请补充一句更具体的问题，或者直接回复序号：\n\n{listing}\n\n"
        "例如：「亨通每个冷站昨天的 SCOP 是多少」。"
    )


__all__ = [
    "CANDIDATE_TABLES",
    "INTENT_OBJECTS",
    "TENANT_REQUIRED_INTENTS",
    "InvestigationPlan",
    "build_plan",
    "tenant_choices",
    "tenant_prompt",
]
