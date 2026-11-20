"""租户库表结构快照缓存。

目的：把 information_schema 的“表清单 + 字段名/类型/注释”缓存到本地文件，
避免每次调查都重复查询元数据；search_columns / find_tables / describe_table
优先读快照，过期或缺失时再查实时库。

设计约束：
- 只缓存元数据，不缓存业务数据；
- 快照按 source.key + database 分文件，TTL 默认 6 小时；
- 构建失败不抛异常，返回 None，调用方回退实时查询；
- 快照写盘使用临时文件 + 原子替换，避免半截文件。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("energy-schema-cache")

CACHE_VERSION = 1
DEFAULT_TTL_SECONDS = 6 * 3600
TABLE_PAGE = 500
COLUMN_BATCH = 40

SNAPSHOT_DIR = Path(__file__).resolve().parent / ".cache" / "schema"

# 业务词 → 字段名/注释里常见的写法。中文问题里的词往往不会直接出现在
# 英文字段名上（“需量” → max_demand），靠这张表补齐，避免全库子串瞎扫。
SYNONYMS: dict[str, tuple[str, ...]] = {
    "需量": ("demand", "max_demand", "需量"),
    "电价": ("price", "fee", "rate", "电价", "费率"),
    "峰谷": ("peak", "valley", "峰", "谷", "sharp"),
    "碳排": ("carbon", "co2", "碳"),
    "工单": ("ticket", "order", "工单"),
    "倍率": ("ratio", "multiple", "倍率", "倍数", "factor"),
    "室温": ("temp", "temperature", "室内温度"),
    "温度": ("temp", "temperature", "温度"),
    "湿度": ("humidity", "湿度"),
    "冷量": ("cool", "cooling", "cold", "冷量", "制冷"),
    "电量": ("energy", "electric", "power", "电量"),
    "功率": ("power", "load", "功率", "kw"),
    "告警": ("alarm", "alert", "告警", "报警"),
    "设备": ("device", "equip", "设备"),
    "表计": ("meter", "表计", "电表"),
    "楼层": ("floor", "level", "楼层"),
    "空间": ("space", "room", "空间"),
    "租户": ("tenant", "租户"),
    "控制": ("control", "控制"),
    "成功率": ("success", "rate", "成功率"),
    "面积": ("area", "面积"),
    "运行": ("run", "status", "运行", "状态"),
    "点位": ("point", "tag", "点位"),
    "项目": ("project", "项目"),
}


def expand_terms(tokens: list[str]) -> set[str]:
    """把问题里的词扩成检索词：原词 + 同义词表里命中的写法。"""
    terms: set[str] = set()
    for token in tokens:
        text = str(token or "").strip().lower()
        if not text:
            continue
        terms.add(text)
        if len(text) < 2:
            continue
        for key, aliases in SYNONYMS.items():
            if key in text or text in key:
                terms.update(alias.lower() for alias in aliases)
    return terms


def score_columns(
    terms: set[str],
    table_name: str,
    column_name: str,
    comment: str,
    idf: dict[str, float],
) -> float:
    """字段命中打分：字段名精确 > 字段名包含 > 注释 > 表名，再乘词的区分度。"""
    table = table_name.lower()
    name = column_name.lower()
    text = comment.lower()
    score = 0.0
    for term in terms:
        if term == name:
            hit = 6.0
        elif term in name:
            hit = 3.0
        elif term in text:
            hit = 1.5
        elif term in table:
            hit = 0.8
        else:
            continue
        score += hit * idf.get(term, 1.0)
    return score


@dataclass
class SchemaSnapshot:
    database: str
    built_at: float
    tables: dict[str, list[dict[str, str]]] = field(default_factory=dict)

    def table_names(self) -> list[str]:
        return sorted(self.tables)

    def columns(self, table: str) -> list[dict[str, str]]:
        return list(self.tables.get(table) or [])

    def time_column(self, table: str) -> str:
        for column in self.tables.get(table) or []:
            data_type = str(column.get("type") or "").lower()
            if data_type.startswith(("datetime", "timestamp", "date")):
                return str(column.get("name") or "")
        return ""

    def search(self, tokens: list[str], limit: int = 100) -> list[dict[str, Any]]:
        """按相关度返回命中的字段，而不是"先到先得"的前 N 个。

        - 同义词展开：中文业务词 → 常见的英文/中文写法；
        - 打分排序：字段名精确 > 字段名包含 > 注释 > 表名；
        - 词的区分度用 idf 修正，`id`/`time` 这类到处都有的词不会刷屏。
        """
        terms = expand_terms(tokens)
        if not terms:
            return []
        columns = [
            (table_name, column, str(column.get("name") or ""), str(column.get("comment") or ""))
            for table_name, items in self.tables.items()
            for column in items
        ]
        total = len(columns) or 1
        document_frequency: dict[str, int] = {term: 0 for term in terms}
        for table_name, column, name, comment in columns:
            haystack = f"{name} {comment} {table_name}".lower()
            for term in terms:
                if term in haystack:
                    document_frequency[term] += 1
        idf = {
            term: 1.0 + math.log((total + 1) / (count + 1))
            for term, count in document_frequency.items()
        }
        scored: list[tuple[float, dict[str, Any]]] = []
        for table_name, column, name, comment in columns:
            score = score_columns(terms, table_name, name, comment, idf)
            if score <= 0:
                continue
            scored.append(
                (
                    score,
                    {
                        "TABLE_NAME": table_name,
                        "COLUMN_NAME": name.lower(),
                        "COLUMN_TYPE": str(column.get("type") or ""),
                        "COLUMN_COMMENT": comment.lower(),
                        "SCORE": round(score, 3),
                    },
                )
            )
        scored.sort(key=lambda item: (-item[0], item[1]["TABLE_NAME"], item[1]["COLUMN_NAME"]))
        return [item[1] for item in scored[:limit]]


class SchemaCache:
    def __init__(
        self,
        directory: Path | str = SNAPSHOT_DIR,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        self.directory = Path(directory)
        self.ttl_seconds = ttl_seconds
        self._memory: dict[str, SchemaSnapshot] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    async def get(self, source: Any, *, refresh: bool = False) -> SchemaSnapshot | None:
        key = f"{source.key}:{source.database}"
        now = time.time()
        if not refresh:
            cached = self._memory.get(key)
            if cached and now - cached.built_at < self.ttl_seconds:
                return cached
            snapshot = self._read_file(source)
            if snapshot and now - snapshot.built_at < self.ttl_seconds:
                self._memory[key] = snapshot
                return snapshot
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._memory.get(key)
            if not refresh and cached and time.time() - cached.built_at < self.ttl_seconds:
                return cached
            snapshot = await self._build(source)
            if snapshot is not None:
                self._memory[key] = snapshot
            return snapshot

    def stats(self) -> dict[str, Any]:
        return {
            "ttl_seconds": self.ttl_seconds,
            "memory_entries": len(self._memory),
            "directory": str(self.directory),
        }

    def peek(self, source: Any) -> SchemaSnapshot | None:
        """只看内存/磁盘快照，不触发构建；用于“有就用、没有就实时查”。"""
        key = f"{source.key}:{source.database}"
        now = time.time()
        cached = self._memory.get(key)
        if cached and now - cached.built_at < self.ttl_seconds:
            return cached
        snapshot = self._read_file(source)
        if snapshot and now - snapshot.built_at < self.ttl_seconds:
            self._memory[key] = snapshot
            return snapshot
        return None

    def _read_file(self, source: Any) -> SchemaSnapshot | None:
        path = self._path(source)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if int(payload.get("version") or 0) != CACHE_VERSION:
                return None
            tables = payload.get("tables") or {}
            if not isinstance(tables, dict) or not tables:
                return None
            return SchemaSnapshot(
                database=str(payload.get("database") or source.database),
                built_at=float(payload.get("built_at") or 0),
                tables={
                    str(name): [dict(column) for column in columns]
                    for name, columns in tables.items()
                },
            )
        except Exception as exc:  # noqa: BLE001 - 坏文件当作没有缓存
            logger.warning("read schema cache failed: %s", exc)
            return None

    def _write_file(self, source: Any, snapshot: SchemaSnapshot) -> None:
        path = self._path(source)
        payload = {
            "version": CACHE_VERSION,
            "database": snapshot.database,
            "built_at": snapshot.built_at,
            "tables": snapshot.tables,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(temporary, path)
        except Exception as exc:  # noqa: BLE001 - 写盘失败只影响下次冷启动
            logger.warning("write schema cache failed: %s", exc)

    def _path(self, source: Any) -> Path:
        return self.directory / f"{source.key}-{source.database}.json"

    # ------------------------------------------------------------------
    # 构建
    # ------------------------------------------------------------------
    async def _build(self, source: Any) -> SchemaSnapshot | None:
        database = str(source.database)
        try:
            names = await self._table_names(source, database)
        except Exception as exc:  # noqa: BLE001
            logger.warning("schema cache table list failed: %s", exc)
            return None
        if not names:
            return None
        tables: dict[str, list[dict[str, str]]] = {}
        for start in range(0, len(names), COLUMN_BATCH):
            chunk = names[start : start + COLUMN_BATCH]
            rows = await self._column_rows(source, database, chunk)
            for row in rows:
                table_name = str(row.get("TABLE_NAME") or "")
                if not table_name:
                    continue
                tables.setdefault(table_name, []).append(
                    {
                        "name": str(row.get("COLUMN_NAME") or ""),
                        "type": str(row.get("COLUMN_TYPE") or ""),
                        "comment": str(row.get("COLUMN_COMMENT") or ""),
                    }
                )
        if not tables:
            return None
        snapshot = SchemaSnapshot(
            database=database, built_at=time.time(), tables=tables
        )
        self._write_file(source, snapshot)
        logger.info(
            "schema snapshot built: %s %s tables", database, len(snapshot.tables)
        )
        return snapshot

    async def _column_rows(
        self, source: Any, database: str, tables: list[str]
    ) -> list[dict[str, Any]]:
        """一批表的字段；若刚好撞到 500 行上限，拆半重查避免截断。"""
        quoted = ",".join("'" + name.replace("'", "''") + "'" for name in tables)
        sql = (
            "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, COLUMN_COMMENT "
            f"FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = '{database}' "
            f"AND TABLE_NAME IN ({quoted}) "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION LIMIT 500"
        )
        try:
            rows = await source.provider.ad_hoc_query(sql, limit=500)
        except Exception as exc:  # noqa: BLE001 - 单批失败不影响其它表
            logger.warning("schema cache columns failed: %s", exc)
            return []
        if len(rows) >= 500 and len(tables) > 1:
            middle = len(tables) // 2
            left = await self._column_rows(source, database, tables[:middle])
            right = await self._column_rows(source, database, tables[middle:])
            return left + right
        return rows

    async def _table_names(self, source: Any, database: str) -> list[str]:
        names: list[str] = []
        offset = 0
        while True:
            sql = (
                "SELECT TABLE_NAME FROM information_schema.TABLES "
                f"WHERE TABLE_SCHEMA = '{database}' ORDER BY TABLE_NAME "
                f"LIMIT {TABLE_PAGE} OFFSET {offset}"
            )
            rows = await source.provider.ad_hoc_query(sql, limit=TABLE_PAGE)
            if not rows:
                break
            names.extend(
                str(row.get("TABLE_NAME") or "")
                for row in rows
                if row.get("TABLE_NAME")
            )
            if len(rows) < TABLE_PAGE:
                break
            offset += TABLE_PAGE
            if offset > 5000:
                break
        return names
