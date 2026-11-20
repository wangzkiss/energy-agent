"""按请求累计 LLM token 用量。

用 ContextVar 而不是实例属性：`LLMClient` 是全局单例，多请求并发时
`self.last_usage` 会互相覆盖；ContextVar 天然按 task 隔离。

用法（app.py）：
    usage.begin()
    ... await agent.answer(...) ...
    usage.snapshot()  # {"input_tokens":..., "output_tokens":..., "llm_calls":...}
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any

FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

_CURRENT: ContextVar[dict[str, Any] | None] = ContextVar("llm_usage", default=None)


def _blank() -> dict[str, Any]:
    return {"llm_calls": 0, **{field: 0 for field in FIELDS}}


def begin() -> dict[str, Any]:
    """开始一次请求的计量；返回可读写的桶（一般不直接用）。"""
    bucket = _blank()
    _CURRENT.set(bucket)
    return bucket


def current() -> dict[str, Any] | None:
    return _CURRENT.get()


def add(raw: dict[str, Any] | None) -> None:
    """累加一次模型调用的 usage；没有 begin() 时静默忽略。"""
    bucket = _CURRENT.get()
    if bucket is None or not isinstance(raw, dict):
        return
    bucket["llm_calls"] += 1
    for field in FIELDS:
        try:
            bucket[field] += int(raw.get(field) or 0)
        except (TypeError, ValueError):
            continue


def snapshot() -> dict[str, Any]:
    bucket = _CURRENT.get()
    return dict(bucket) if bucket else _blank()


def reset() -> None:
    _CURRENT.set(None)
