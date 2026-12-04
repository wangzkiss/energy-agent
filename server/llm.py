"""模型代理客户端：Anthropic Messages 与 OpenAI Chat Completions 双协议。

- `complete()`：单轮文本补全（既有调用方不变）；
- `chat()`：原生 tool calling（Anthropic tools / tool_use / tool_result），
  供 investigator 的原生工具循环使用；
- 瞬态错误（429/5xx/超时/连接）自动重试，退避可注入以便单测；
- 每次调用记录 usage（同时累加到 usage ContextVar，供 SSE 与 trace 使用）。

默认地址是本机模型代理（见 .env）；运行配置由 model_config.py 提供，
设置页保存后 app.py 会重建客户端并重新绑定到 Agent。
"""
from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

import usage as usage_context
from model_config import load as load_model_config

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRIES = 2
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class LLMError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatTurn:
    text: str = ""
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)


def _join(base: str, suffix: str) -> str:
    base = base.rstrip("/")
    if base.endswith("/v1"):
        return f"{base}/{suffix}"
    return f"{base}/v1/{suffix}"


class LLMClient:
    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        cfg = config or load_model_config()
        self.base_url = str(cfg.get("base_url") or "")
        self.protocol = str(cfg.get("protocol") or "anthropic")
        self.api_key = str(cfg.get("api_key") or "")
        self.model = str(cfg.get("model") or "")
        self.timeout = int(cfg.get("timeout") or 90)
        if max_retries is None:
            try:
                max_retries = int(cfg.get("max_retries") or DEFAULT_MAX_RETRIES)
            except (TypeError, ValueError):
                max_retries = DEFAULT_MAX_RETRIES
        self.max_retries = max(0, min(int(max_retries), 5))
        self.last_usage: dict[str, Any] = {}
        # 最近一次模型调用失败的原因；成功后清空，供 /health 和错误提示使用。
        self.last_error = ""
        self._transport = transport
        self._sleep = sleep or asyncio.sleep

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.model and self.base_url)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if self.protocol == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
        return headers

    def _models_url(self) -> str:
        return _join(self.base_url, "models")

    def _chat_url(self) -> str:
        return _join(
            self.base_url, "messages" if self.protocol == "anthropic" else "chat/completions"
        )

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST 到代理，瞬态错误重试；失败时记录原因再抛出。"""
        try:
            return await self._post_once(payload)
        except LLMError as exc:
            self.last_error = str(exc)
            raise

    async def _post_once(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST 到代理，瞬态错误重试；返回已解析的 JSON。"""
        if not self.configured:
            raise LLMError("模型未配置完整：需要 API 地址、API Key 和模型名")
        attempts = self.max_retries + 1
        last_error = ""
        for attempt in range(attempts):
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(self.timeout, connect=10),
                    trust_env=False,
                    transport=self._transport,
                ) as client:
                    response = await client.post(
                        self._chat_url(), headers=self._headers(), json=payload
                    )
            except httpx.HTTPError as exc:
                last_error = f"模型代理请求失败: {exc}"
                if attempt + 1 < attempts:
                    logger.warning("llm transport error, retrying (%s/%s): %s", attempt + 1, attempts - 1, exc)
                    await self._sleep(min(0.4 * (2**attempt), 4.0))
                    continue
                raise LLMError(last_error) from exc

            if response.status_code >= 400:
                detail = response.text[:500]
                if response.status_code in RETRY_STATUS and attempt + 1 < attempts:
                    logger.warning(
                        "llm HTTP %s, retrying (%s/%s)",
                        response.status_code,
                        attempt + 1,
                        attempts - 1,
                    )
                    await self._sleep(min(0.4 * (2**attempt), 4.0))
                    continue
                raise LLMError(f"模型代理返回 HTTP {response.status_code}: {detail}")

            try:
                data = response.json()
            except ValueError as exc:
                raise LLMError("模型代理返回的不是 JSON") from exc
            if isinstance(data.get("error"), dict):
                raise LLMError(str(data["error"].get("message") or data["error"]))
            self._record_usage(data)
            self.last_error = ""
            return data
        raise LLMError(last_error or "模型代理请求失败")

    def _record_usage(self, data: dict[str, Any]) -> None:
        raw = data.get("usage")
        self.last_usage = dict(raw) if isinstance(raw, dict) else {}
        usage_context.add(self.last_usage)

    async def list_models(self) -> list[str]:
        if not self.configured:
            raise LLMError("模型未配置完整：需要 API 地址、API Key 和模型名")
        try:
            async with httpx.AsyncClient(
                timeout=15, trust_env=False, transport=self._transport
            ) as client:
                response = await client.get(self._models_url(), headers=self._headers())
        except httpx.HTTPError as exc:
            raise LLMError(f"获取模型列表失败: {exc}") from exc
        if response.status_code >= 400:
            raise LLMError(f"模型服务返回 HTTP {response.status_code}: {response.text[:300]}")
        try:
            data = response.json()
        except ValueError:
            raise LLMError("模型列表不是 JSON")
        return _parse_models(data)

    async def ping(self) -> bool:
        try:
            await self.list_models()
        except LLMError as exc:
            logger.warning("llm ping failed: %s", exc)
            return False
        return True

    async def complete(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = 1200,
        temperature: float = 0.2,
    ) -> str:
        if not self.configured:
            raise LLMError("模型未配置完整：需要 API 地址、API Key 和模型名")
        if self.protocol == "anthropic":
            payload: dict[str, Any] = {
                "model": self.model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            }
        else:
            payload = {
                "model": self.model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            }
        data = await self._post(payload)
        text = _anthropic_text(data) if self.protocol == "anthropic" else _openai_text(data)
        if not text:
            raise LLMError("模型没有返回 text 内容")
        return text

    async def complete_with_images(
        self,
        system: str,
        user: str,
        images: list[tuple[str, bytes]],
        *,
        max_tokens: int = 2200,
        temperature: float = 0.2,
    ) -> str:
        """单轮多模态补全：把图片和文字一起发给模型。

        images 是 [(mime_type, 原始字节)]；两种协议各自组装 content blocks，
        这样上层（vision.py）不用关心代理是 Anthropic 还是 OpenAI 协议。
        """
        if not self.configured:
            raise LLMError("模型未配置完整：需要 API 地址、API Key 和模型名")
        if not images:
            return await self.complete(system, user, max_tokens=max_tokens, temperature=temperature)

        encoded = [(mime, base64.b64encode(data).decode("ascii")) for mime, data in images]
        if self.protocol == "anthropic":
            content: list[dict[str, Any]] = [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime, "data": payload},
                }
                for mime, payload in encoded
            ]
            content.append({"type": "text", "text": user})
            payload_json = {
                "model": self.model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "system": system,
                "messages": [{"role": "user", "content": content}],
            }
        else:
            content = [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
                for mime, data in encoded
            ]
            content.append({"type": "text", "text": user})
            payload_json = {
                "model": self.model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
            }
        data = await self._post(payload_json)
        text = _anthropic_text(data) if self.protocol == "anthropic" else _openai_text(data)
        if not text:
            raise LLMError("模型没有返回 text 内容")
        return text

    async def chat(
        self,
        system: str,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 2000,
        temperature: float = 0.0,
    ) -> ChatTurn:
        """原生工具调用的一轮：返回 text / thinking / tool_calls。

        目前只支持 Anthropic 协议（本项目的代理走 anthropic）；其它协议由
        调用方回退到 JSON 协议循环，避免出现“看起来支持、实际不通”的假能力。
        """
        if not self.configured:
            raise LLMError("模型未配置完整：需要 API 地址、API Key 和模型名")
        if self.protocol != "anthropic":
            raise LLMError("当前模型协议不支持原生工具调用，请使用 anthropic 协议")
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
        data = await self._post(payload)
        blocks = data.get("content") or []
        texts: list[str] = []
        thoughts: list[str] = []
        calls: list[ToolCall] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text") or ""))
            elif kind == "thinking":
                thoughts.append(str(block.get("thinking") or ""))
            elif kind == "tool_use":
                raw_input = block.get("input")
                calls.append(
                    ToolCall(
                        id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                        input=dict(raw_input) if isinstance(raw_input, dict) else {},
                    )
                )
        return ChatTurn(
            text="\n".join(part for part in texts if part).strip(),
            thinking="\n".join(part for part in thoughts if part).strip(),
            tool_calls=calls,
            stop_reason=str(data.get("stop_reason") or ""),
            usage=dict(data.get("usage") or {}),
            raw=data,
        )


def _anthropic_text(data: dict[str, Any]) -> str:
    blocks = data.get("content") or []
    return "\n".join(
        block.get("text", "")
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    ).strip()


def _openai_text(data: dict[str, Any]) -> str:
    choices = data.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return ""
    content = (choices[0].get("message") or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        return "\n".join(parts).strip()
    return ""


def _parse_models(data: Any) -> list[str]:
    items: Any = data
    if isinstance(data, dict):
        for key in ("data", "models", "items"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        else:
            items = []
    if not isinstance(items, list):
        return []
    names: list[str] = []
    for item in items:
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict):
            name = item.get("id") or item.get("name") or item.get("model")
        else:
            name = None
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())
    return names[:200]
