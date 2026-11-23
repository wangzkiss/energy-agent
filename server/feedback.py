"""回答满意度反馈与会话轮次落盘。

前端在每条回答下点👍/👎（差评可补充原因），BFF 用本模块落盘：

- ``data/feedback/<session_id>.jsonl``：每条反馈一行。同一 `message_id` 以最后一行
  为准；删除用 ``{"deleted": true}`` 墓碑行表示，只追加、不重写历史。
- ``data/conversations/<session_id>.jsonl``：每轮「问题 → 回答」一行，
  供后续 agent 读取会话内容做调整。

写失败只记日志，不影响对话主链路；读取失败按空列表处理。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

logger = logging.getLogger("energy-feedback")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = Path(os.getenv("AGENT_DATA_DIR") or (PROJECT_ROOT / "data"))
FEEDBACK_DIR = Path(os.getenv("AGENT_FEEDBACK_DIR") or (DATA_ROOT / "feedback"))
CONVERSATION_DIR = Path(os.getenv("AGENT_CONVERSATION_DIR") or (DATA_ROOT / "conversations"))

# 会话/消息 ID 来自前端 UUID 或 session-xxx；只接受安全字符，避免路径穿越。
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
RATINGS = ("up", "down")

MAX_COMMENT_CHARS = 2000
MAX_QUESTION_CHARS = 1000
MAX_ANSWER_CHARS = 6000
CONTEXT_MAX_CHARS = 1800

_lock = threading.Lock()

# 每个请求的反馈上下文（由 app.py 设置，agent/investigator 读取）。
# 用 ContextVar 而不是实例属性，避免并发会话互相串台。
_HINT: ContextVar[str] = ContextVar("energy_feedback_hint", default="")


def set_hint(text: str) -> Any:
    """设置当前请求的反馈上下文，返回可用于 reset 的 token。"""
    return _HINT.set(text or "")


def reset_hint(token: Any) -> None:
    try:
        _HINT.reset(token)
    except (ValueError, LookupError):  # pragma: no cover - 兜底，正常不会发生
        _HINT.set("")


def current_hint() -> str:
    """当前请求要注入提示词的反馈上下文；没有时为空字符串。"""
    return _HINT.get("")


def _clean_id(value: Any) -> str:
    text = str(value or "").strip()
    return text if ID_RE.match(text) else ""


def _clean_text(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _file(directory: Path, session_id: str) -> Path:
    return directory / f"{session_id}.jsonl"


def _append(path: Path, record: dict[str, Any]) -> None:
    line = json.dumps(record, ensure_ascii=False, default=str)
    try:
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
    except OSError:
        logger.warning("feedback write failed: %s", path, exc_info=True)


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    rows.append(value)
    except OSError:
        logger.warning("feedback read failed: %s", path, exc_info=True)
        return []
    return rows


def put(
    session_id: Any,
    message_id: Any,
    rating: Any,
    *,
    comment: Any = "",
    question: Any = "",
    answer: Any = "",
) -> dict[str, Any]:
    """写入/更新一条反馈。参数非法时抛 ValueError（调用方转 400）。"""
    session = _clean_id(session_id)
    message = _clean_id(message_id)
    if not session:
        raise ValueError("session_id 不合法")
    if not message:
        raise ValueError("message_id 不合法")
    if rating not in RATINGS:
        raise ValueError("rating 只能是 up 或 down")
    text = str(comment or "").strip()
    if len(text) > MAX_COMMENT_CHARS:
        raise ValueError(f"comment 超过 {MAX_COMMENT_CHARS} 字")
    now = int(time.time() * 1000)
    item = {
        "v": 1,
        "session_id": session,
        "message_id": message,
        "rating": rating,
        "comment": text,
        "question": _clean_text(question, MAX_QUESTION_CHARS),
        "answer": _clean_text(answer, MAX_ANSWER_CHARS),
        "created_at": now,
        "updated_at": now,
    }
    _append(_file(FEEDBACK_DIR, session), item)
    return item


def delete(session_id: Any, message_id: Any) -> None:
    """撤销一条反馈（追加墓碑行）。"""
    session = _clean_id(session_id)
    message = _clean_id(message_id)
    if not session or not message:
        raise ValueError("session_id / message_id 不合法")
    _append(
        _file(FEEDBACK_DIR, session),
        {
            "v": 1,
            "session_id": session,
            "message_id": message,
            "deleted": True,
            "updated_at": int(time.time() * 1000),
        },
    )


def items(session_id: Any) -> list[dict[str, Any]]:
    """当前会话的有效反馈，按首次创建时间排序；同一消息以最后状态为准。"""
    session = _clean_id(session_id)
    if not session:
        return []
    latest: dict[str, dict[str, Any]] = {}
    for row in _read(_file(FEEDBACK_DIR, session)):
        message = _clean_id(row.get("message_id"))
        if not message:
            continue
        if row.get("deleted"):
            latest.pop(message, None)
            continue
        created = int(row.get("created_at") or 0)
        previous = latest.get(message)
        item = {
            "session_id": session,
            "message_id": message,
            "rating": row.get("rating"),
            "comment": str(row.get("comment") or ""),
            "question": str(row.get("question") or ""),
            "answer": str(row.get("answer") or ""),
            "created_at": created or int(row.get("updated_at") or 0),
            "updated_at": int(row.get("updated_at") or created),
        }
        if item["rating"] not in RATINGS:
            continue
        if previous is not None:
            item["created_at"] = previous["created_at"]
        latest[message] = item
    return sorted(latest.values(), key=lambda item: item["created_at"])


def context_block(session_id: Any, limit: int = 5) -> str:
    """把本会话最近的差评整理成提示词片段；没有差评时返回空字符串。"""
    negative = [item for item in items(session_id) if item["rating"] == "down"]
    if not negative:
        return ""
    lines: list[str] = []
    for index, item in enumerate(negative[-limit:], start=1):
        question = item["question"] or "（未记录）"
        answer = item["answer"] or "（未记录）"
        reason = item["comment"] or "用户没有填写具体原因"
        lines.append(
            f"{index}. 用户问题：{question}\n"
            f"   被差评的回答（节选）：{answer[:220]}\n"
            f"   不满原因：{reason}"
        )
    body = "\n".join(lines)
    if len(body) > CONTEXT_MAX_CHARS:
        body = body[:CONTEXT_MAX_CHARS].rstrip() + "…"
    return (
        "<user_feedback>\n"
        "用户在最近对话中标记了不满意的回答，请在本次回答里针对性调整：\n"
        "- 不要重复被差评回答里的错误、臆测或口径；\n"
        "- 如果本次问题不相关，可以忽略这些反馈；\n"
        "- 不要在回答里提到这份反馈或评价本身。\n\n"
        f"{body}\n"
        "</user_feedback>"
    )


def record_turn(
    session_id: Any,
    question: Any,
    answer: Any,
    *,
    intent: str = "",
    request_id: str = "",
) -> None:
    """记录一轮问答，供后续 agent 还原对话内容。"""
    session = _clean_id(session_id)
    if not session:
        return
    _append(
        _file(CONVERSATION_DIR, session),
        {
            "v": 1,
            "session_id": session,
            "request_id": str(request_id or ""),
            "intent": str(intent or ""),
            "question": _clean_text(question, MAX_QUESTION_CHARS),
            "answer": _clean_text(answer, MAX_ANSWER_CHARS),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        },
    )


def read_turns(session_id: Any, limit: int = 20) -> list[dict[str, Any]]:
    """读取某会话最近的问答轮次（按写入顺序，最多 limit 条）。"""
    session = _clean_id(session_id)
    if not session:
        return []
    rows = _read(_file(CONVERSATION_DIR, session))
    return rows[-limit:] if limit > 0 else rows
