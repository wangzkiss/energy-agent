"""口径记忆：把每个租户最近一次结论的“问题 + 关键数字”记住，下次作为参照。

不替代实测：注入提示词时明确要求“重新计算，只参考口径与粒度”，避免沿用旧数字。
存储是本地 JSON（默认 data/caliber.json），失败不影响主流程。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

NUMBER_RE = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?")
MAX_TOPICS = 12
MAX_ANSWER_CHARS = 700

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "caliber.json"


def _load(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        return


def topic_of(intent: str, question: str) -> str:
    """同一租户下，按意图 + 关键指标归并主题，避免每个问法各存一份。"""
    text = (question or "").lower()
    if "scop" in text:
        return f"{intent}:scop"
    if "cop" in text:
        return f"{intent}:cop"
    return intent or "unknown"


def remember(
    tenant_code: str,
    topic: str,
    question: str,
    answer: str,
    *,
    path: Path | None = None,
) -> None:
    """记录一次结论；同一 tenant+topic 只保留最新一条。"""
    if not tenant_code or not topic:
        return
    target = path or DEFAULT_PATH
    data = _load(target)
    bucket = data.setdefault(tenant_code, {})
    if not isinstance(bucket, dict):
        bucket = {}
        data[tenant_code] = bucket
    numbers = NUMBER_RE.findall(answer)[:8]
    bucket[topic] = {
        "question": question[:200],
        "answer": answer[:MAX_ANSWER_CHARS],
        "numbers": numbers,
        "at": int(time.time()),
    }
    if len(bucket) > MAX_TOPICS:
        ordered = sorted(bucket.items(), key=lambda item: item[1].get("at", 0))
        data[tenant_code] = dict(ordered[-MAX_TOPICS:])
    _save(target, data)


def entries(tenant_code: str, *, path: Path | None = None) -> dict[str, Any]:
    data = _load(path or DEFAULT_PATH)
    bucket = data.get(tenant_code)
    return bucket if isinstance(bucket, dict) else {}


def describe(tenant_code: str, *, path: Path | None = None, limit: int = 4) -> str:
    """给模型的“上次结论”提示；没有记录就返回空串。"""
    bucket = entries(tenant_code, path=path)
    if not bucket:
        return ""
    ordered = sorted(
        bucket.items(), key=lambda item: item[1].get("at", 0), reverse=True
    )[:limit]
    lines = [
        "### 口径记忆（上次结论，仅供参考）",
        "以下是同一租户此前的结论。数字必须重新计算，不要直接沿用；"
        "但请保持同样的口径和粒度，若本次口径不同要在答案里说明。",
    ]
    for topic, item in ordered:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(item.get("at", 0)))
        lines.append(
            f"- [{topic} @ {stamp}] 问：{item.get('question', '')}；"
            f"关键数字：{', '.join(item.get('numbers') or []) or '无'}"
        )
    return "\n".join(lines) + "\n"


def clear(tenant_code: str, *, path: Path | None = None) -> None:
    data = _load(path or DEFAULT_PATH)
    data.pop(tenant_code, None)
    _save(path, data)


__all__ = ["DEFAULT_PATH", "clear", "describe", "entries", "remember", "topic_of"]
