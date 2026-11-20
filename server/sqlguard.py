"""只读 SQL 校验与数据源描述。

这里是调查类工具共用的安全边界：
- 只允许 SELECT / WITH / SHOW / DESC；
- 单语句、禁止注释、禁止系统库、禁止写操作；
- 只允许访问当前租户的当前库；禁止引用其它租户库；
- 有 tenant_id 的数据源必须带 tenant_id = 当前租户；
- 事实表必须带时间过滤；
- 自动限行。

investigator.py 与 toolbox.py 都从这里导入，避免各地重复实现一套规则。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from tenants import TENANT_CATALOG

ROW_LIMIT = 200
MAX_SQL_LENGTH = 5000

DEFAULT_TIME_COLUMNS = ("data_time", "create_time", "alarm_time", "reading_time")
DORIS_FACT_TABLES = {
    "dm_eo_e_meter_di",
    "dwi_eo_d_point_data",
    "eo_device_control_task",
    "dim_eo_alarms",
    "dm_eo_abnormal_meter_reading_record",
}
MYSQL_FACT_TABLES: dict[str, tuple[str, ...]] = {
    "eo_alarms": ("alarm_time", "create_time"),
    "eo_device_control_task": ("create_time",),
    "eo_device_control_log": ("exec_time", "create_time"),
    "eo_energy_meter_readings": ("reading_time", "create_time"),
    "eo_ticket": ("created_at", "start_time", "end_time", "deadline_time"),
    "eo_ai_strategy": ("create_time",),
    "eo_device_real_readings": ("data_time", "create_time"),
}
SYSTEM_DATABASES = {
    "information_schema",
    "mysql",
    "performance_schema",
    "sys",
    "energyOperation",
    "nacos",
    "airflow",
    "airflow_db",
    "keycloak",
    "xxl_job",
}
TABLE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,64}$")

_FENCE = "\x60" * 3

# FROM / JOIN 后面的表引用；用于识别“引用了哪个库”，不靠全文搜库名。
_TABLE_REFERENCE_TAIL = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*\.", re.I)
_FROM_CLAUSE = re.compile(
    r"\bfrom\b(.*?)(?:\bwhere\b|\bgroup\b|\border\b|\bhaving\b|\blimit\b|$)",
    re.I | re.S,
)


class SQLGuardError(ValueError):
    pass


def mask_literals(text: str) -> str:
    """把字符串字面量的内容抹掉，只保留引号。

    校验必须看“真实语法”，不能把字面量里的 'tenant_id = 1026' 当成过滤条件，
    也不能因为名称里带 or/#/union 就误判成危险语句。
    """
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char not in ("'", '"'):
            out.append(char)
            index += 1
            continue
        quote = char
        out.append(quote)
        index += 1
        while index < length:
            if text[index] == "\\" and index + 1 < length:
                index += 2
                continue
            if text[index] == quote:
                if index + 1 < length and text[index + 1] == quote:
                    index += 2
                    continue
                index += 1
                break
            index += 1
        out.append(quote)
    return "".join(out)


_OPERAND = re.compile(r"^\s*([A-Za-z0-9_.]+)\s*(=|LIKE|RLIKE)\s*(.+?)\s*$", re.I | re.S)
_OR_TOKEN = re.compile(r"\bOR\b", re.I)

# 只有问题里出现这些词，才认为用户要的是"算法结果"，允许查 algo_* 表。
ALGO_QUESTION_WORDS = (
    "算法",
    "预测",
    "调度",
    "排期",
    "优化",
    "模型",
    "基线",
    "调优",
    "算法中心",
    "节能率",
)
ALGO_TABLE_PATTERN = re.compile(r"(?<![A-Za-z0-9_])(algo_[A-Za-z0-9_]+)", re.I)
# 名字不带 algo_ 前缀、但本质是算法结果/排期的表，一并挡掉。
ALGO_TABLE_NAMES = ("eo_cold_algo_schedule", "eo_cold_algo_schedule_hourly")


def mentions_algorithm(question: str) -> bool:
    text = (question or "").lower()
    return any(word in text for word in ALGO_QUESTION_WORDS)


def algo_tables_in(sql_or_table: str) -> list[str]:
    """找出语句/表名里引用的 algo_* 表（含 eo_cold_algo_schedule*）。"""
    text = (sql_or_table or "").lower()
    found: list[str] = []
    for match in ALGO_TABLE_PATTERN.finditer(text):
        name = match.group(1).lower()
        if name not in found:
            found.append(name)
    for name in ALGO_TABLE_NAMES:
        if name in text and name not in found:
            found.append(name)
    return found


def _split_top_level(text: str) -> list[str]:
    """按顶层 OR 切分，跳过括号与字符串字面量里的 "or"。"""
    parts: list[str] = []
    start = 0
    depth = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in ("'", '"'):
            quote = char
            index += 1
            while index < length:
                if text[index] == "\\" and index + 1 < length:
                    index += 2
                    continue
                if text[index] == quote:
                    if index + 1 < length and text[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0:
            match = _OR_TOKEN.match(text, index)
            if match:
                parts.append(text[start:index])
                index = match.end()
                start = index
                continue
        index += 1
    parts.append(text[start:])
    return parts


def _paren_groups(text: str) -> list[tuple[int, int, int]]:
    """返回 (左括号位置, 右括号后的位置, 深度)，字符串字面量里的括号不算。"""
    groups: list[tuple[int, int, int]] = []
    stack: list[int] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in ("'", '"'):
            quote = char
            index += 1
            while index < length:
                if text[index] == "\\" and index + 1 < length:
                    index += 2
                    continue
                if text[index] == quote:
                    if index + 1 < length and text[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char == "(":
            stack.append(index)
        elif char == ")" and stack:
            start = stack.pop()
            groups.append((start, index + 1, len(stack)))
        index += 1
    return groups


def _rewrite_group(content: str) -> str | None:
    """把 "(同列 = a OR 同列 = b)" 这类改写成 IN/RLIKE；其它形态返回 None。"""
    parts = _split_top_level(content)
    if len(parts) < 2:
        return None
    parsed: list[tuple[str, str, str]] = []
    for part in parts:
        match = _OPERAND.match(part)
        if not match:
            return None
        parsed.append((match.group(1), match.group(2).upper(), match.group(3)))
    if len({item[0].lower() for item in parsed}) != 1:
        return None
    column = parsed[0][0]
    operators = {item[1] for item in parsed}
    values = [item[2] for item in parsed]

    if operators == {"="}:
        return f"{column} IN ({', '.join(values)})"

    if operators == {"RLIKE"}:
        patterns = [value.strip("'\"") for value in values]
        return f"{column} RLIKE '{'|'.join(patterns)}'"

    if operators == {"LIKE"}:
        # 只处理两种安全形态：'%x%'（纯包含）和 'x'（等价于 =）。
        needles: list[str] = []
        exacts: list[str] = []
        for value in values:
            literal = value.strip()
            if len(literal) < 2 or literal[0] not in ("'", '"'):
                return None
            body = literal[1:-1]
            if "%" not in body and "_" not in body:
                exacts.append(literal)
                continue
            if not (body.startswith("%") and body.endswith("%")) or body.count("%") != 2:
                return None
            inner = body[1:-1]
            if not inner or "_" in inner or "%" in inner:
                return None
            needles.append(re.escape(inner))
        if needles and exacts:
            return None
        if needles:
            return f"{column} RLIKE '{'|'.join(needles)}'"
        return f"{column} IN ({', '.join(exacts)})"
    return None


def rewrite_or(sql: str, rounds: int = 4) -> str:
    """把常见的 OR 写法改写为等价的 IN / RLIKE，避免守卫与 Archery 直接拒绝。

    只改写"同一列、同一运算符、且括号完整"的形态；改写不了的原样返回，
    由 validate_readonly_sql 报错并给出改写建议，模型据此重写。
    """
    text = sql or ""
    for _ in range(rounds):
        changed = False
        for start, end, _depth in sorted(_paren_groups(text), key=lambda item: -item[2]):
            replacement = _rewrite_group(text[start + 1 : end - 1])
            if replacement is None:
                continue
            text = text[:start] + replacement + text[end:]
            changed = True
        if not changed:
            return text
        if not re.search(r"\bOR\b", text, re.I):
            return text
    return text


def table_databases(masked: str) -> list[str]:
    """收集 SQL 里真实引用的库名（FROM/JOIN 后面的限定名，含逗号分隔与子查询）。"""
    found: list[str] = []
    for match in re.finditer(r"\b(?:from|join)\s+", masked, re.I):
        tail = _TABLE_REFERENCE_TAIL.match(masked, match.end())
        if tail and tail.group(1) not in found:
            found.append(tail.group(1))
    for clause in _FROM_CLAUSE.finditer(masked):
        for item in clause.group(1).split(","):
            tail = _TABLE_REFERENCE_TAIL.match(item)
            if tail and tail.group(1) not in found:
                found.append(tail.group(1))
    return found


@dataclass(frozen=True)
class QuerySource:
    """一个可被调查 Agent 使用的只读数据源。"""

    key: str
    label: str
    database: str
    tenant_id: int
    project_id: int
    provider: Any
    schema_text: str
    fact_tables: dict[str, tuple[str, ...]] = field(default_factory=dict)
    require_tenant: bool = True
    forbidden_databases: frozenset[str] = frozenset()


def forbidden_databases(current: str) -> frozenset[str]:
    """除当前库之外，禁止模型显式引用的库名（含其它租户库与系统库）。"""
    names: set[str] = set(SYSTEM_DATABASES)
    for tenant in TENANT_CATALOG:
        names.add(tenant.mysql_db)
        names.add(tenant.doris_db)
    names.discard(current)
    return frozenset(names)


def validate_readonly_sql(
    sql: str,
    *,
    database: str,
    tenant_id: int,
    fact_tables: set[str] | dict[str, tuple[str, ...]] | None = None,
    require_tenant: bool = True,
    forbidden_databases: frozenset[str] | set[str] = frozenset(),
) -> str:
    """校验并规范化模型生成的只读 SQL；失败时抛 SQLGuardError。"""
    text = (sql or "").strip()
    if text.startswith(_FENCE):
        text = re.sub(r"^" + _FENCE + r"(?:sql)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*" + _FENCE + r"$", "", text).strip()
    if not text:
        raise SQLGuardError("SQL 为空")
    if len(text) > MAX_SQL_LENGTH:
        raise SQLGuardError("SQL 过长")
    text = text.rstrip(";").strip()
    # 语法校验看 masked（字面量内容被抹掉），返回给调用方的仍是原文。
    masked = mask_literals(text).rstrip(";").strip()
    if "%s" in masked:
        raise SQLGuardError("不允许使用 %s 占位符")
    if ";" in masked:
        raise SQLGuardError("只允许单条 SQL")
    if "--" in masked or "/*" in masked or "#" in masked:
        raise SQLGuardError("不允许 SQL 注释")
    if re.search(r"\b(information_schema|mysql|sys|__internal_schema)\b", masked, re.I):
        raise SQLGuardError("不允许访问系统库")

    first = re.match(r"^([A-Za-z]+)", masked)
    verb = first.group(1).lower() if first else ""
    if verb == "with":
        # Archery 的只读代理不认 CTE，实测报“不支持的查询语法类型”。
        raise SQLGuardError(
            "Archery 不支持 WITH/CTE，请改写成子查询："
            "SELECT ... FROM (SELECT ...) t"
        )
    if verb not in {"select", "with", "show", "desc", "describe"}:
        raise SQLGuardError("只允许 SELECT / WITH / SHOW / DESC")
    if verb == "show" and not re.match(
        r"^show\s+(full\s+)?(tables|columns|create\s+table)\b", masked, re.I
    ):
        raise SQLGuardError(
            "只允许 SHOW TABLES / SHOW COLUMNS / SHOW FULL COLUMNS / SHOW CREATE TABLE"
        )

    forbidden = re.search(
        r"\b(insert|update|delete|drop|alter|create|truncate|replace|merge|grant|"
        r"revoke|call|load|export|outfile|set|use|kill|analyze|optimize|refresh|"
        r"rename|lock|unlock|commit|rollback|union|or)\b",
        masked,
        re.I,
    )
    if forbidden:
        token = forbidden.group(1)
        hint = ""
        if token.lower() == "or":
            hint = (
                "；同列多值等值请写 col IN (v1, v2)，同列模糊匹配请写 "
                "col RLIKE '35|36'，不同列的条件请拆成多次查询"
            )
        elif token.lower() == "union":
            hint = "；需要合并多段结果时请分多次查询"
        raise SQLGuardError(f"不允许写操作或危险语句: {token}{hint}")

    if forbidden_databases and verb in {"select", "with"}:
        for name in forbidden_databases:
            if re.search(
                rf"(?<![A-Za-z0-9_]){re.escape(name)}\s*\.", masked, re.I
            ):
                raise SQLGuardError(f"不允许跨库访问: {name}")

    if verb == "show":
        source_match = re.search(
            r"\b(?:from|in)\s+([A-Za-z0-9_]+)", masked, re.I
        )
        if source_match and source_match.group(1) != database:
            raise SQLGuardError("SHOW 只允许查看当前库")
        # SHOW COLUMNS 不支持 LIMIT；模型偶尔会误加，直接去掉，避免无意义失败。
        return re.sub(r"\s+limit\s+\d+\s*$", "", text, flags=re.I)

    if verb in {"desc", "describe"}:
        source_match = re.search(
            r"^\s*desc(?:ribe)?\s+([A-Za-z0-9_]+)\s*\.", masked, re.I
        )
        if source_match and source_match.group(1) != database:
            raise SQLGuardError("DESC 只允许查看当前库")
        return text

    if verb in {"select", "with"}:
        if f"{database}." not in masked:
            raise SQLGuardError(f"表名必须使用当前库全限定名，例如 {database}.table_name")

        # 关键修复：只看真实表引用里的库名，堵住“未知库名不在黑名单”的跨库路径。
        for name in table_databases(masked):
            if name.lower() != database.lower():
                raise SQLGuardError(f"不允许跨库访问: {name}")

        if require_tenant:
            tenant_filter = re.search(
                r"\btenant_id\s*=\s*" + re.escape(str(tenant_id)) + r"(?!\d)",
                masked,
                re.I,
            )
            if not tenant_filter:
                raise SQLGuardError(f"SELECT 必须带 tenant_id = {tenant_id}")
        tenant_values = re.findall(r"\btenant_id\s*=\s*(\d+)", masked, re.I)
        if any(value != str(tenant_id) for value in tenant_values):
            raise SQLGuardError("不允许在同一 SQL 中查询其它 tenant_id")
        if re.search(r"\btenant_id\s+(?:!=|<>|in)\b", masked, re.I):
            raise SQLGuardError("tenant_id 只允许等值过滤")

        if fact_tables:
            if isinstance(fact_tables, dict):
                checks = fact_tables.items()
            else:
                checks = ((table, DEFAULT_TIME_COLUMNS) for table in fact_tables)
            for table, columns in checks:
                if f"{database}.{table}" in masked:
                    if not any(
                        re.search(rf"\b{re.escape(column)}\b", masked, re.I)
                        for column in columns
                    ):
                        raise SQLGuardError(
                            f"事实表 {table} 查询必须带时间过滤: {' / '.join(columns)}"
                        )

        limit_match = re.search(r"\blimit\s+(\d+)\b", masked, re.I)
        if limit_match:
            if int(limit_match.group(1)) > ROW_LIMIT:
                raise SQLGuardError(f"LIMIT 不能超过 {ROW_LIMIT}")
        else:
            text = f"{text}\nLIMIT {ROW_LIMIT}"

    return text
