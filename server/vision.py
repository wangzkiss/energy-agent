"""上传图片的看图回答：把图片交给模型读文字/表格/图表，再产出分析结论。

为什么单独一条链路：
- 现有 agent 的意图路由、SQL 模板、SQL Guard 都只处理文字，图片内容无法参与；
- 图片问题（截图、报表、电表照片、聊天记录）通常不需要查库，模型直接读图更准；
- 这条链路复用同一个模型客户端，因此“看图”和“文字回答”是同一个模型。
"""
from __future__ import annotations

import base64
import binascii
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import uploads

logger = logging.getLogger("energy-vision")

MAX_IMAGES = 4
HISTORY_TURNS = 6
HISTORY_CHARS = 3000

SYSTEM_PROMPT = """你是能效分析助手，擅长读图：电费单、用电报表、能耗看板截图、表格、折线/柱状图、
电表与设备铭牌照片、聊天记录截图。

读图规则（按优先级）：
1. 先客观转写：图中出现的文字、数字、单位、时间、表头、行列关系、图例与坐标轴刻度，逐项写清楚；
   不要漏掉小数点和单位（kWh、kW、元、℃、% 等）。
2. 再分析：结合用户问题给结论；需要计算时写出算式与结果，不要只给一个数。
3. 严格区分「图中明确写出」与「你的推断/常识」；推断要标注“推断”，看不清就说“看不清”。
4. 图里没有的信息不要编造，也不要用数据库或常识去补一个具体数字。
5. 用中文 Markdown 回答，结论放最前；表格用 Markdown 表格，长数字保留原始单位。"""

DEFAULT_QUESTION = "请解读这张图片：它是什么、关键数据是什么、能得出什么结论。"


def system_prompt() -> str:
    """系统提示词带上当前日期：否则模型容易把截图里的日期误判成“未来时间”。"""
    today = time.strftime("%Y-%m-%d")
    return f"{SYSTEM_PROMPT}\n\n当前日期：{today}。判断日期是否异常时以此为准。"


class VisionError(RuntimeError):
    """图片不可用（过期/非法）或模型读图失败。"""


@dataclass
class ImageAnswer:
    """与 AgentResult 对齐的最小结果，便于复用 SSE 输出。"""

    intent: str
    title: str
    answer: str
    thinking: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)


def resolve_images(blocks: list[dict[str, Any]]) -> tuple[list[tuple[str, bytes]], list[str]]:
    """把 image 块解析成 [(mime, bytes)]；返回 (图片, 无法解析的 file_id)。"""
    images: list[tuple[str, bytes]] = []
    missing: list[str] = []
    for block in blocks[:MAX_IMAGES]:
        source = block.get("source")
        if not isinstance(source, dict):
            continue
        kind = str(source.get("type") or "")
        if kind == "base64":
            mime = str(source.get("media_type") or "").lower()
            payload = source.get("data")
            if not isinstance(payload, str) or not payload:
                continue
            try:
                data = base64.b64decode(payload, validate=False)
            except (binascii.Error, ValueError):
                continue
            if not uploads.is_supported(mime):
                continue
            images.append((mime, data))
        elif kind == "file":
            file_id = str(source.get("file_id") or "")
            stored = uploads.load(file_id)
            if not stored:
                missing.append(file_id)
                continue
            images.append((str(stored["mime_type"]), stored["data"]))
    return images, missing


def _history_text(history: list[dict[str, str]] | None, question: str) -> str:
    """只保留当前问题之前的最近几轮，避免把本轮问题重复一遍。"""
    if not history:
        return ""
    turns = list(history)
    if turns and turns[-1].get("role") == "user":
        turns = turns[:-1]
    lines: list[str] = []
    for item in turns[-HISTORY_TURNS:]:
        role = "用户" if item.get("role") == "user" else "助手"
        text = " ".join(str(item.get("content") or "").split())
        if text:
            lines.append(f"{role}：{text}")
    text = "\n".join(lines)
    return text[-HISTORY_CHARS:]


def build_user_prompt(question: str, history_text: str) -> str:
    ask = (question or "").strip() or DEFAULT_QUESTION
    parts = [f"用户问题：{ask}"]
    if history_text:
        parts.append(f"最近对话（供理解指代，不要当作图片内容）：\n{history_text}")
    parts.append(
        "输出要求：\n"
        "1. 先列「图片内容」（逐项转写，含单位）；\n"
        "2. 再给「分析结论」；涉及计算写出算式；\n"
        "3. 最后列「不确定项」（看不清/未提供的信息）。"
    )
    return "\n\n".join(parts)


def _title(question: str, count: int) -> str:
    text = " ".join(str(question or "").split())
    if text and text != DEFAULT_QUESTION:
        return text[:16] + ("…" if len(text) > 16 else "")
    return "图片分析" if count <= 1 else f"{count} 张图片分析"


EXTRACT_SYSTEM = """你是信息抽取器，只从图片里抽取可以用于后续查证的信息。
规则：
- 只写图片里确实出现的内容，不分析、不推测、不补全、不解释；
- 每行一个字段，格式「字段：值」；
- 字段用这几类：设备名称、表计编号、空间或项目、日期、图中读数；
- 图中读数照抄数字和单位（如「今日用电 56.7 kWh」「累计 1234.5 kWh」），不要换算；
- 图片里没有的字段直接省略；一个都没有就只输出：无。"""

EXTRACT_TEMPLATE = """用户问题：{question}

请从图片中提取用于查数据库或核对的信息（设备名称、表计编号/位号、空间或项目名称、日期、图中读数）。"""

_EMPTY_IDENTIFIERS = {"无", "无。", "没有", "暂无", "无可用标识", "无可用信息", "无法识别"}


def _clean_identifiers(text: str) -> str:
    lines: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip().strip("`").strip()
        if not line or line.startswith("```"):
            continue
        line = line.lstrip("-*• ").strip()
        if line:
            lines.append(line)
    joined = "\n".join(lines).strip()
    if not joined or joined.strip("。. ") in _EMPTY_IDENTIFIERS:
        return ""
    return joined[:600]


async def extract_identifiers(
    llm: Any, images: list[tuple[str, bytes]], question: str, *, max_tokens: int = 400
) -> str:
    """只抽图片里可用于查库的标识；抽不到返回空串（调用方退回纯看图回答）。"""
    if not images:
        return ""
    text = await llm.complete_with_images(
        EXTRACT_SYSTEM,
        EXTRACT_TEMPLATE.format(question=question or ""),
        images,
        max_tokens=max_tokens,
        temperature=0,
    )
    return _clean_identifiers(text)


async def answer(
    llm: Any,
    images: list[tuple[str, bytes]],
    question: str,
    *,
    history: list[dict[str, str]] | None = None,
    progress: Callable[[str], Awaitable[None]] | None = None,
) -> ImageAnswer:
    """让模型看图并用中文回答；失败抛 VisionError。"""
    if not images:
        raise VisionError("没有可解析的图片")
    if progress is not None:
        await progress("解析图片：识别文字、表格与图表")
    prompt = build_user_prompt(question, _history_text(history, question))
    try:
        text = await llm.complete_with_images(system_prompt(), prompt, images)
    except Exception as exc:  # noqa: BLE001 - 统一转成可读错误
        logger.warning("vision model failed: %s", exc)
        raise VisionError(f"模型读图失败：{exc}") from exc
    answer_text = (text or "").strip()
    if not answer_text:
        raise VisionError("模型没有返回图片分析结果")
    if progress is not None:
        await progress("整理图片分析结论")
    return ImageAnswer(
        intent="image",
        title=_title(question, len(images)),
        answer=answer_text,
        facts={
            "mode": "vision",
            "intent": "image",
            "question": question,
            "images": len(images),
            "image_bytes": [len(data) for _, data in images],
        },
    )
