"""看图回答：请求组装、图片解析、提示词与失败兜底（不连网、不调真实模型）。"""
from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import time
import unittest
from pathlib import Path

import httpx

import uploads
import vision
from llm import LLMClient

PNG = b"\x89PNG\r\n\x1a\n" + b"1" * 32


def make_client(handler, protocol: str = "openai") -> LLMClient:
    config = {
        "base_url": "http://llm.test/v1",
        "protocol": protocol,
        "api_key": "k",
        "model": "vision-model",
        "timeout": 5,
    }
    return LLMClient(config, transport=httpx.MockTransport(handler), max_retries=0)


def ok_answer(text: str = "### 图片内容\nMETER A-102") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )


class ImageBlocksTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vision-"))
        self._old = uploads.STORE_DIR
        uploads.STORE_DIR = self.tmp

    def tearDown(self) -> None:
        uploads.STORE_DIR = self._old
        uploads.reset(self.tmp)

    def test_resolves_base64_block(self) -> None:
        block = {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.b64encode(PNG).decode(),
            },
        }
        images, missing = vision.resolve_images([block])
        self.assertEqual(images, [("image/png", PNG)])
        self.assertEqual(missing, [])

    def test_resolves_file_id_block(self) -> None:
        meta = uploads.save(PNG, "a.png", "image/png")
        block = {"type": "image", "source": {"type": "file", "file_id": meta["id"]}}
        images, missing = vision.resolve_images([block])
        self.assertEqual(images, [("image/png", PNG)])
        self.assertEqual(missing, [])

    def test_reports_missing_and_unsupported(self) -> None:
        blocks = [
            {"type": "image", "source": {"type": "file", "file_id": "file-api-deadbeefdeadbeef"}},
            {"type": "image", "source": {"type": "base64", "media_type": "application/pdf", "data": "AAAA"}},
            {"type": "text", "text": "忽略我"},
        ]
        images, missing = vision.resolve_images(blocks)
        self.assertEqual(images, [])
        self.assertEqual(missing, ["file-api-deadbeefdeadbeef"])

    def test_limits_image_count(self) -> None:
        block = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG).decode()},
        }
        images, _ = vision.resolve_images([block] * 10)
        self.assertEqual(len(images), vision.MAX_IMAGES)


class PayloadTest(unittest.TestCase):
    def test_openai_payload_carries_data_url(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            return ok_answer()

        client = make_client(handler, "openai")
        text = asyncio.run(client.complete_with_images("sys", "看这张图", [("image/png", PNG)]))
        self.assertIn("METER", text)
        self.assertTrue(seen["url"].endswith("/v1/chat/completions"))
        content = seen["body"]["messages"][1]["content"]
        self.assertEqual(content[0]["type"], "image_url")
        self.assertTrue(content[0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(content[1], {"type": "text", "text": "看这张图"})

    def test_anthropic_payload_carries_base64_source(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={"content": [{"type": "text", "text": "图里是 A-102"}], "usage": {}},
            )

        client = make_client(handler, "anthropic")
        text = asyncio.run(client.complete_with_images("sys", "看这张图", [("image/png", PNG)]))
        self.assertIn("A-102", text)
        self.assertTrue(seen["url"].endswith("/v1/messages"))
        content = seen["body"]["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "image")
        self.assertEqual(content[0]["source"]["type"], "base64")
        self.assertEqual(content[0]["source"]["media_type"], "image/png")
        self.assertEqual(base64.b64decode(content[0]["source"]["data"]), PNG)
        self.assertEqual(content[1]["type"], "text")


class AnswerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vision-"))
        self._old = uploads.STORE_DIR
        uploads.STORE_DIR = self.tmp
        self._old_answer = vision.DEFAULT_QUESTION

    def tearDown(self) -> None:
        uploads.STORE_DIR = self._old
        vision.DEFAULT_QUESTION = self._old_answer
        uploads.reset(self.tmp)

    def test_default_question_and_progress(self) -> None:
        stages: list[str] = []

        async def progress(text: str) -> None:
            stages.append(text)

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            text = body["messages"][1]["content"][1]["text"]
            self.assertIn("用户问题：", text)
            return ok_answer("### 图片内容\n1. METER A-102\n\n### 分析结论\n正常")

        result = asyncio.run(
            vision.answer(
                make_client(handler),
                [("image/png", PNG)],
                "  ",
                history=[{"role": "assistant", "content": "上一轮回答"}],
                progress=progress,
            )
        )
        self.assertEqual(result.intent, "image")
        self.assertEqual(result.title, "图片分析")
        self.assertIn("METER A-102", result.answer)
        self.assertEqual(result.facts["images"], 1)
        self.assertEqual(stages, ["解析图片：识别文字、表格与图表", "整理图片分析结论"])

    def test_title_uses_question(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return ok_answer("ok")

        result = asyncio.run(
            vision.answer(make_client(handler), [("image/png", PNG)], "这张电费单有什么问题")
        )
        self.assertEqual(result.title, "这张电费单有什么问题")

    def test_empty_model_text_is_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

        with self.assertRaises(vision.VisionError):
            asyncio.run(vision.answer(make_client(handler), [("image/png", PNG)], "看图"))

    def test_model_http_error_is_readable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, text="model does not support image")

        with self.assertRaises(vision.VisionError) as caught:
            asyncio.run(vision.answer(make_client(handler), [("image/png", PNG)], "看图"))
        self.assertIn("400", str(caught.exception))

    def test_refuses_without_images(self) -> None:
        with self.assertRaises(vision.VisionError):
            asyncio.run(vision.answer(make_client(lambda r: ok_answer()), [], "看图"))


class ExtractIdentifiersTest(unittest.TestCase):
    def test_returns_cleaned_identifiers(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            prompt = body["messages"][1]["content"][1]["text"]
            self.assertIn("提取", prompt)
            return ok_answer("```\n- 设备名称：工艺冷水机4\n- 表计编号：4-AH09-2\n```")

        text = asyncio.run(
            vision.extract_identifiers(
                make_client(handler), [("image/png", PNG)], "查今日用电量"
            )
        )
        self.assertEqual(text, "设备名称：工艺冷水机4\n表计编号：4-AH09-2")

    def test_none_marker_returns_empty(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return ok_answer("无")

        text = asyncio.run(
            vision.extract_identifiers(make_client(handler), [("image/png", PNG)], "查")
        )
        self.assertEqual(text, "")

    def test_no_images_returns_empty_without_calling_model(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("没有图片时不应调用模型")

        text = asyncio.run(vision.extract_identifiers(make_client(handler), [], "查"))
        self.assertEqual(text, "")


class PromptTest(unittest.TestCase):
    def test_system_prompt_has_today_and_guardrails(self) -> None:
        prompt = vision.system_prompt()
        self.assertIn(time.strftime("%Y-%m-%d"), prompt)
        self.assertIn("不要编造", prompt)
        self.assertIn("单位", prompt)

    def test_user_prompt_separates_transcription_and_inference(self) -> None:
        text = vision.build_user_prompt("这张电费单有什么异常", "助手：上一轮说用量偏高")
        self.assertIn("用户问题：这张电费单有什么异常", text)
        self.assertIn("最近对话", text)
        self.assertIn("先列「图片内容」", text)


if __name__ == "__main__":
    unittest.main()
