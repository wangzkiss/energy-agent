"""可复用分析技能：按问题命中才加载，避免把整套口径塞进每次提示词。

对标 deepseek-harness 的 skill：技能是一段带“口径 / 步骤 / 已知坑”的说明，
由模型按需读取。这里规模小，直接拼进系统提示词即可。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    keywords: tuple[str, ...]
    body: str

    def matches(self, question: str) -> bool:
        text = (question or "").lower()
        return any(word in text for word in self.keywords)


SCOP_SKILL = Skill(
    name="scop",
    title="冷站 SCOP 分析",
    keywords=("scop", "能效比", "冷站能效", "制冷效率"),
    body="""### 技能：冷站 SCOP 分析
口径：SCOP = 冷量(kWh) ÷ 冷站耗电(kWh)，同一时间窗、同一冷站。
分子来自冷量计量（`energy_type = 'cold'`），分母来自冷站范围内的电表；不含与冷站无关的表计。
现网实测要点（亨通 2026-11-19）：
- 冷站清单在 MySQL `eo_energy_saving_cooling_base_configs`（3 个站，application_id 2065 / 2531 / 2710）。
- 冷量表只有 2 块：`eo_energy_meters` 里 energy_type='cold' 的 `冷源-工艺能量计`(meter 30)、`冷源-空调能量计`(meter 31)；
  电表 35 块，但 `application_id` 为空，**不要用 application_id 关联电表**，要按 `meter_name` 前缀分组
  （工艺 3-11/36-39、空冷 12-25/32-35、板式 26-29）。
- 站与冷量：工艺站 ↔ meter 30，空调站 ↔ meter 31；第三个站没有冷量计量，直接写“无冷量计量”。
步骤（尽量两条 SQL 收敛）：
1. MySQL 一条查冷站清单；一条查表计档案（energy_type、meter_id、meter_name）。
   **不要逐条列出 35 块电表明细**，按前缀分组就够。
2. Doris 一条把这 6 个量一次性算出来（小时粒度，改 meter_id 列表即可复用）：
```sql
SELECT HOUR(data_time) AS h,
  SUM(CASE WHEN energy_type='cold' AND meter_id IN (30) THEN energy_value ELSE 0 END) AS gy_cold,
  SUM(CASE WHEN energy_type='electric' AND meter_id IN (3,4,5,6,7,8,9,10,11,36,37,38,39) THEN energy_value ELSE 0 END) AS gy_elec,
  SUM(CASE WHEN energy_type='cold' AND meter_id IN (31) THEN energy_value ELSE 0 END) AS ac_cold,
  SUM(CASE WHEN energy_type='electric' AND meter_id IN (12,13,14,15,16,17,18,19,20,21,22,23,24,25,32,33,34,35) THEN energy_value ELSE 0 END) AS ac_elec,
  SUM(CASE WHEN energy_type='electric' AND meter_id IN (26,27,28,29) THEN energy_value ELSE 0 END) AS bs_elec
FROM <租户>_dm.dm_eo_e_meter_hi
WHERE tenant_id = <租户ID> AND project_id = 1
  AND data_time >= '<日期> 00:00:00' AND data_time < '<日期+1> 00:00:00'
  AND energy_type IN ('cold','electric')
GROUP BY HOUR(data_time) ORDER BY h LIMIT 100
```
3. 用 `compute` 算每站每小时 SCOP（如 `[round(r['ac_cold']/r['ac_elec'],2) for r in rows if r['ac_elec']]`）
   与全天 SCOP（Σ冷量/Σ电耗）；不要在上下文里心算。
4. 汇报：时间窗、站名、冷量、电耗、SCOP、缺冷量计量的站。
已知坑：
- `algo_overview_kpi.system_scop` 多数租户 0 行；问题没提“算法”时不要查 algo_* 表。
- 同一问题小时 vs 日粒度会给出不同 SCOP，必须固定粒度再比较。
- 电表上百块时不要用 `LIMIT` 截断后当全量（会系统性高估 SCOP），用聚合或 `spill_read` 取全量。
- 不要用“总冷量 ÷ 部分电表”凑 SCOP；分母缺站时必须写缺数据。""",
)

SCOP_HOURLY_SKILL = Skill(
    name="scop_hourly",
    title="小时级 SCOP",
    keywords=("小时", "逐小时", "每小时", "24小时", "24 小时"),
    body="""### 技能：小时级 SCOP
- 小时粒度用 `dm_eo_e_meter_hi`，时间窗写成 `data_time >= 'YYYY-MM-DD 00:00:00' AND data_time < 'YYYY-MM-DD+1 00:00:00'`。
- 先确认每个站每小时都有冷量和电耗两条记录；缺小时要标出来，不要用相邻小时补齐。
- 输出一张 `小时 × 冷站` 的 SCOP 表（0~23 点），再给全天加权 SCOP（Σ冷量/Σ电耗），
  不要给“小时 SCOP 的平均值”，那和全天 SCOP 不是一回事。""",
)

ALGO_SKILL = Skill(
    name="algo",
    title="算法结果查询",
    keywords=("算法", "预测", "调度", "排期", "优化", "模型"),
    body="""### 技能：算法结果表
- 只有用户明确提到“算法/预测/调度/排期/优化/模型”时才查 `algo_*` 表。
- 这些表多数租户为空；查完 0 行要如实说“算法未跑或未接入”，不要说“能效为 0”。
- 常用表：`algo_overview_kpi`（系统 SCOP、冷负荷、在运主机）、`algo_intraday_cop_compare`（逐小时 COP 对比）、
  `algo_load_forecast_intraday`（冷负荷预测）。""",
)

SKILLS: tuple[Skill, ...] = (SCOP_SKILL, SCOP_HOURLY_SKILL, ALGO_SKILL)


def match_skills(question: str, limit: int = 2) -> list[Skill]:
    """按关键词命中技能；SCOP 技能命中后，小时维度再叠加小时技能。"""
    text = (question or "").lower()
    matched: list[Skill] = []
    for skill in SKILLS:
        if skill is SCOP_HOURLY_SKILL:
            continue
        if skill.matches(text):
            matched.append(skill)
    if SCOP_SKILL in matched and SCOP_HOURLY_SKILL.matches(text):
        matched.insert(1, SCOP_HOURLY_SKILL)
    return matched[:limit]


def prompt_for(question: str, limit: int = 2) -> str:
    skills = match_skills(question, limit=limit)
    if not skills:
        return ""
    return "\n\n".join(skill.body for skill in skills) + "\n"


__all__ = ["SKILLS", "Skill", "match_skills", "prompt_for"]
