"""与前端 Anthropic Messages 协议对齐的最小请求模型。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: str | list[dict[str, Any]]


class ChatRequest(BaseModel):
    """前端 `CreateMessageRequest` 的子集。

    `system`、`tools`、`safety_check` 由 BFF 忽略或覆盖；
    `thinking` 决定是否输出分析阶段；`title` 目前始终生成。
    """

    model_config = ConfigDict(extra="allow")

    model: str = "deepseek-flash"
    system: str = ""
    messages: list[ChatMessage] = Field(default_factory=list)
    thinking: dict[str, Any] | None = None
    tools: list[dict[str, Any]] = Field(default_factory=list)
    safety_check: dict[str, Any] | None = None
    title: dict[str, Any] | None = None
    stream: bool = True


def content_to_text(content: str | list[dict[str, Any]]) -> str:
    """把 Anthropic 的 string / content blocks 统一成纯文本。"""
    if isinstance(content, str):
        return content

    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts).strip()


def latest_user_text(messages: list[ChatMessage]) -> str:
    for message in reversed(messages):
        if message.role == "user":
            text = content_to_text(message.content)
            if text:
                return text
    return ""


def last_user_message(messages: list[ChatMessage]) -> ChatMessage | None:
    """最后一条用户消息（哪怕只有图片、没有文字）。"""
    for message in reversed(messages):
        if message.role == "user":
            return message
    return None


def latest_user_images(messages: list[ChatMessage]) -> list[dict[str, Any]]:
    """最后一条用户消息里的 image 块；只认当前这轮上传的图片。

    图片进历史后不再重复送给模型：多轮追问靠上一轮回答里的文字，避免每轮都
    把几 MB 的 base64 重新发一遍。
    """
    message = last_user_message(messages)
    if message is None or isinstance(message.content, str):
        return []
    return [
        dict(block)
        for block in message.content
        if isinstance(block, dict) and block.get("type") == "image"
    ]
