"""模型不可用时，回答要说明失败原因，不能拿租户卡片或能力清单冒充结果。"""
import asyncio
import unittest

import httpx

from agent import EnergyAgent
from config import settings
from llm import LLMClient, LLMError
from providers import MockProvider

ERROR_TEXT = "模型调用失败：模型代理返回 HTTP 403: llmproxy: forbidden"


class FakeLLM:
    configured = True
    model = "fake"
    protocol = "anthropic"
    last_error = ""

    async def complete(self, system: str, user: str, max_tokens: int = 0) -> str:
        raise LLMError(ERROR_TEXT)


class DegradedAnswerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.agent = EnergyAgent(MockProvider(settings), FakeLLM())

        async def failing_investigation(question, sources, **kwargs):
            self.agent.investigator.last_error = ERROR_TEXT
            return None

        self.agent.investigator.investigate_sources = failing_investigation

    def test_model_failure_is_explained_not_tenant_card(self) -> None:
        result = asyncio.run(
            self.agent._answer_once("查看一下荣耀下定时策略包含H1的有哪些")
        )
        self.assertIn("403", result.answer)
        self.assertIn("模型", result.answer)
        self.assertNotIn("可以继续问", result.answer)
        self.assertEqual(result.facts.get("model_error"), ERROR_TEXT)

    def test_pure_tenant_question_still_returns_tenant_card(self) -> None:
        result = asyncio.run(self.agent._answer_once("荣耀"))
        self.assertIn("已识别租户", result.answer)
        self.assertNotIn("403", result.answer)

    def test_unknown_without_tenant_explains_failure(self) -> None:
        result = asyncio.run(self.agent._answer_once("定时策略包含H1的有哪些"))
        self.assertIn("403", result.answer)


class LastErrorTest(unittest.TestCase):
    def test_http_error_recorded(self) -> None:
        client = LLMClient(
            {
                "base_url": "http://example.invalid",
                "api_key": "k",
                "model": "m",
                "protocol": "anthropic",
            },
            transport=httpx.MockTransport(
                lambda request: httpx.Response(403, text="llmproxy: forbidden")
            ),
            max_retries=0,
        )
        with self.assertRaises(LLMError):
            asyncio.run(client.complete("system", "user"))
        self.assertIn("403", client.last_error)

    def test_success_clears_error(self) -> None:
        client = LLMClient(
            {
                "base_url": "http://example.invalid",
                "api_key": "k",
                "model": "m",
                "protocol": "anthropic",
            },
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json={
                        "content": [{"type": "text", "text": "ok"}],
                        "usage": {},
                    },
                )
            ),
            max_retries=0,
        )
        client.last_error = "旧错误"
        self.assertEqual(asyncio.run(client.complete("system", "user")), "ok")
        self.assertEqual(client.last_error, "")


if __name__ == "__main__":
    unittest.main()
