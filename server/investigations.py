"""调查事实包：把一次多步调查的结论落盘，支持“继续上次调查”。

对标 deepseek-harness 的 goal 续跑：不是记住对话，而是记住“查到哪、拿到了什么”，
下一次可以用同一批事实接着往下查，而不是从第一步重来。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

STORE_DIR = Path(__file__).resolve().parent.parent / "data" / "investigations"
MAX_RECORDS = 40
CONTINUE_WORDS = ("继续", "接着", "上次调查", "往下查", "接着上次", "继续查", "继续调查")


def _slug(question: str) -> str:
    return hashlib.sha1(question.strip().encode("utf-8")).hexdigest()[:12]


def _record_path(record_id: str) -> Path:
    return STORE_DIR / f"{record_id}.json"


def is_continue(question: str) -> bool:
    text = (question or "").strip()
    return any(word in text for word in CONTINUE_WORDS)


def save(
    *,
    question: str,
    tenant_code: str,
    intent: str,
    facts: dict[str, Any],
    steps: list[dict[str, Any]],
    answer: str = "",
    directory: Path | None = None,
) -> str:
    """落盘一条调查记录，返回 id；写失败返回空串（不影响主流程）。"""
    if not question.strip():
        return ""
    root = directory or STORE_DIR
    record_id = f"{tenant_code or 'none'}-{_slug(question)}"
    payload = {
        "id": record_id,
        "question": question.strip()[:300],
        "tenant_code": tenant_code,
        "intent": intent,
        "created_at": int(time.time()),
        "order": time.time_ns(),
        "answer_head": (answer or "")[:600],
        "steps": [
            {
                "tool": step.get("tool"),
                "ok": step.get("ok"),
                "rows": step.get("rows"),
                "sql": str(step.get("sql") or "")[:800],
            }
            for step in (steps or [])[:12]
        ],
        "facts": _trim(facts),
    }
    try:
        root.mkdir(parents=True, exist_ok=True)
        (root / f"{record_id}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        _prune(root)
    except OSError:
        return ""
    return record_id


def _trim(facts: dict[str, Any], limit: int = 6000) -> Any:
    """事实包只留结构，不存整张表；超长就截断成字符串。"""
    try:
        text = json.dumps(facts, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {}
    if len(text) <= limit:
        return facts
    return {"_truncated": text[:limit]}


def _prune(root: Path) -> None:
    files = sorted(root.glob("*.json"), key=lambda path: path.stat().st_mtime)
    for path in files[:-MAX_RECORDS]:
        try:
            path.unlink()
        except OSError:
            continue


def load(record_id: str, *, directory: Path | None = None) -> dict[str, Any] | None:
    path = (directory or STORE_DIR) / f"{record_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def latest(
    tenant_code: str = "", *, directory: Path | None = None
) -> dict[str, Any] | None:
    """取该租户最近一条调查记录；tenant_code 为空时取全局最近一条。"""
    root = directory or STORE_DIR
    if not root.is_dir():
        return None
    records: list[dict[str, Any]] = []
    for path in root.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            records.append(data)
    for data in sorted(records, key=lambda item: item.get("order") or 0, reverse=True):
        if tenant_code and data.get("tenant_code") != tenant_code:
            continue
        return data
    return None


def find(question: str, tenant_code: str = "", *, directory: Path | None = None) -> dict[str, Any] | None:
    """按问题原文找记录（用于“同一个问题再问一次”）。"""
    record_id = f"{tenant_code or 'none'}-{_slug(question)}"
    return load(record_id, directory=directory)


def describe(record: dict[str, Any]) -> str:
    """给模型的续跑提示：上次查到什么、还剩什么。"""
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(record.get("created_at", 0)))
    steps = record.get("steps") or []
    lines = [
        "### 上次调查（可续跑）",
        f"- 问题：{record.get('question', '')}",
        f"- 时间：{stamp}；租户：{record.get('tenant_code') or '未指定'}；意图：{record.get('intent')}",
    ]
    if steps:
        lines.append(
            "- 已查："
            + "；".join(
                f"{step.get('tool')}({'ok' if step.get('ok') else 'fail'}, {step.get('rows')})"
                for step in steps[:8]
            )
        )
    head = str(record.get("answer_head") or "").strip()
    if head:
        lines.append(f"- 上次结论开头：{re.sub(r'\\s+', ' ', head)[:260]}")
    lines.append("续跑要求：在已有事实基础上继续，不要重复已经查过的表；缺什么就补查什么。")
    return "\n".join(lines) + "\n"


def seed(record: dict[str, Any], limit: int = 4000) -> dict[str, Any]:
    """把记录转成 seed_facts，交给调查循环（结构优先，超长才降级成字符串）。"""
    facts = record.get("facts") or {}
    text = json.dumps(facts, ensure_ascii=False, default=str)
    if len(text) > limit:
        facts = text[:limit]
    return {
        "resumed_investigation": {
            "question": record.get("question"),
            "created_at": record.get("created_at"),
            "tenant_code": record.get("tenant_code"),
            "answer_head": record.get("answer_head"),
            "steps": (record.get("steps") or [])[:6],
            "facts": facts,
        }
    }


__all__ = [
    "CONTINUE_WORDS",
    "STORE_DIR",
    "describe",
    "find",
    "is_continue",
    "latest",
    "load",
    "save",
    "seed",
]
