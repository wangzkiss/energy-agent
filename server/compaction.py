"""观察压缩：工具步数变多时，把早期步骤压成一行摘要，只保留最近几步原文。

这不是“摘要模型”，而是确定性的裁剪：每步保留 step/tool/args/ok + 结果前 N 字，
保证模型仍能看到“查过什么、结论是什么”，但不会让提示词随步数线性膨胀。
"""
from __future__ import annotations

from typing import Any

DIGEST_CHARS = 180
HEADER = "早期步骤已压缩（原文过长，仅保留结论摘要）："


def _clip(text: Any, limit: int) -> str:
    value = "" if text is None else str(text)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _summary_of(item: dict[str, Any], limit: int) -> str:
    if item.get("error"):
        return "错误：" + _clip(item.get("error"), limit)
    return _clip(item.get("summary"), limit)


def compact_observations(
    observations: list[dict[str, Any]],
    keep_recent: int = 6,
    digest_chars: int = DIGEST_CHARS,
) -> list[dict[str, Any]]:
    """返回可直接渲染的观察列表；未超阈值时原样返回。"""
    if keep_recent <= 0 or len(observations) <= keep_recent + 1:
        return observations
    head = observations[:-keep_recent]
    lines = [HEADER]
    for item in head:
        args = item.get("args") or {}
        args_text = _clip(args, 120) if args else ""
        state = "ok" if item.get("ok") else "fail"
        lines.append(
            f"#{item.get('step', '?')} [{item.get('tool')}] {state} {args_text}"
            f" → {_summary_of(item, digest_chars)}"
        )
    digest: dict[str, Any] = {
        "step": 0,
        "tool": "compacted",
        "args": {},
        "ok": True,
        "summary": "\n".join(lines),
    }
    return [digest] + observations[-keep_recent:]


__all__ = ["HEADER", "compact_observations"]
