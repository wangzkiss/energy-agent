"""LLM 客户端：重试、usage 记账、原生 tools 调用。"""
from __future__ import annotations

import asyncio
import json
import unittest

import httpx

from llm import LLMClient, LLMError

CONFIG = {
    "base_url": "http://llm.test/anthropic",
    "protocol": "anthropic",
    "api_key": "k",
    "model": "m",
    "timeout": 5,
}


def client(handler, *, max_retries: int = 2, sleep=None) -> LLMClient:
    return LLMClient(
        CONFIG,
        transport=httpx.MockTransport(handler),
        max_retries=max_retries,
        sleep=sleep or _no_sleep,
    )


async def _no_sleep(_: float) -> None:
    return None


def _ok(text: str = "结论", usage: dict | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": usage or {"input_tokens": 11, "output_tokens": 7},
        },
    )


class RetryTest(unittest.TestCase):
    def test_retries_transient_500_then_succeeds(self) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(503, text="upstream busy")
            return _ok("第二次成功")

        result = asyncio.run(client(handler).complete("sys", "user"))
        self.assertEqual(result, "第二次成功")
        self.assertEqual(calls["n"], 2)

    def test_gives_up_after_max_retries(self) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(500, text="boom")

        with self.assertRaises(LLMError):
            asyncio.run(client(handler, max_retries=1).complete("sys", "user"))
        self.assertEqual(calls["n"], 2)

    def test_does_not_retry_client_error(self) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(400, text="bad request")

        with self.assertRaises(LLMError):
            asyncio.run(client(handler).complete("sys", "user"))
        self.assertEqual(calls["n"], 1)


class UsageTest(unittest.TestCase):
    def test_complete_records_last_usage(self) -> None:
        llm = client(lambda request: _ok(usage={"input_tokens": 123, "output_tokens": 45}))
        asyncio.run(llm.complete("sys", "user"))
        self.assertEqual(llm.last_usage["input_tokens"], 123)
        self.assertEqual(llm.last_usage["output_tokens"], 45)


class NativeToolTest(unittest.TestCase):
    def test_chat_parses_tool_use_blocks(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            assert payload["tools"][0]["name"] == "energy_total"
            return httpx.Response(
                200,
                json={
                    "content": [
                        {"type": "thinking", "thinking": "先查总量"},
                        {
                            "type": "tool_use",
                            "id": "call_1",
                            "name": "energy_total",
                            "input": {"start": "2026-11-18", "end": "2026-11-18"},
                        },
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 330, "output_tokens": 91},
                },
            )

        llm = client(handler)
        turn = asyncio.run(
            llm.chat(
                "sys",
                [{"role": "user", "content": "查昨天的总用电"}],
                tools=[{"name": "energy_total", "description": "x", "input_schema": {"type": "object"}}],
            )
        )
        self.assertEqual(turn.stop_reason, "tool_use")
        self.assertEqual(len(turn.tool_calls), 1)
        self.assertEqual(turn.tool_calls[0].name, "energy_total")
        self.assertEqual(turn.tool_calls[0].input["start"], "2026-11-18")
        self.assertEqual(turn.thinking, "先查总量")
        self.assertEqual(turn.usage["input_tokens"], 330)

    def test_chat_reports_text_when_no_tool(self) -> None:
        llm = client(lambda request: _ok("直接回答"))
        turn = asyncio.run(llm.chat("sys", [{"role": "user", "content": "hi"}]))
        self.assertEqual(turn.text, "直接回答")
        self.assertEqual(turn.tool_calls, [])


if __name__ == "__main__":
    unittest.main()
