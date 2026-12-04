"""图片上传 / 看图回答的接口层单测（不连库、不调真实模型）。"""
from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import app as app_module
import uploads
import vision
from agent import AgentResult

PNG = b"\x89PNG\r\n\x1a\n" + b"2" * 32
TOKEN = app_module.settings.bff_token
HEADERS = {"x-api-key": TOKEN} if TOKEN else {}


class ImagesApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="images-api-"))
        self._old_dir = uploads.STORE_DIR
        uploads.STORE_DIR = self.tmp
        self._old_answer = vision.answer
        self._old_extract = vision.extract_identifiers
        self._old_agent_answer = app_module.agent.answer

        async def no_identifiers(llm, images, question, **kwargs):
            return ""

        vision.extract_identifiers = no_identifiers
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        uploads.STORE_DIR = self._old_dir
        vision.answer = self._old_answer
        vision.extract_identifiers = self._old_extract
        app_module.agent.answer = self._old_agent_answer
        uploads.reset(self.tmp)

    def upload(self, mime: str = "image/png", name: str = "meter.png", raw: bytes = PNG):
        return self.client.post(
            "/anthropic/v1/files",
            json={
                "filename": name,
                "media_type": mime,
                "data": base64.b64encode(raw).decode(),
            },
            headers=HEADERS,
        )

    def messages(self, content: list[dict], stream: bool = False):
        return self.client.post(
            "/anthropic/v1/messages",
            json={"model": "m", "max_tokens": 200, "stream": stream, "messages": [{"role": "user", "content": content}]},
            headers=HEADERS,
        )

    def fake_vision(self, captured: dict, answer: str = "### 图片内容\nMETER A-102"):
        async def fake(llm, images, question, *, history=None, progress=None):
            captured["images"] = images
            captured["question"] = question
            captured["history"] = history
            return vision.ImageAnswer(
                intent="image",
                title="图片分析",
                answer=answer,
                facts={"mode": "vision", "images": len(images)},
            )

        vision.answer = fake

    def test_upload_returns_file_id(self) -> None:
        response = self.upload()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["id"].startswith("file-api-"))
        self.assertEqual(body["type"], "file")
        self.assertEqual(body["mime_type"], "image/png")
        self.assertEqual(body["size_bytes"], len(PNG))
        self.assertIsNotNone(uploads.load(body["id"]))

    def test_upload_rejects_non_image(self) -> None:
        response = self.upload(mime="text/plain", name="a.txt", raw=b"hello")
        self.assertEqual(response.status_code, 415, response.text)

    def test_upload_rejects_bad_base64(self) -> None:
        response = self.client.post(
            "/anthropic/v1/files",
            json={"filename": "a.png", "media_type": "image/png", "data": "not-base64!!"},
            headers=HEADERS,
        )
        self.assertEqual(response.status_code, 400, response.text)

    def test_upload_rejects_fake_image(self) -> None:
        response = self.upload(name="fake.png", raw=b"<html>hi</html>")
        self.assertEqual(response.status_code, 415, response.text)

    def test_too_many_images_is_400(self) -> None:
        file_id = self.upload().json()["id"]
        block = {"type": "image", "source": {"type": "file", "file_id": file_id}}
        response = self.messages([block] * (vision.MAX_IMAGES + 1) + [{"type": "text", "text": "看图"}])
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("最多", response.text)

    def test_message_with_uploaded_image(self) -> None:
        file_id = self.upload().json()["id"]
        captured: dict = {}
        self.fake_vision(captured)
        response = self.messages(
            [
                {"type": "image", "source": {"type": "file", "file_id": file_id}},
                {"type": "text", "text": "这张表写了什么？"},
            ]
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("METER A-102", response.json()["content"][0]["text"])
        self.assertEqual(captured["question"], "这张表写了什么？")
        self.assertEqual(captured["images"], [("image/png", PNG)])

    def test_image_only_message_uses_default_question(self) -> None:
        file_id = self.upload().json()["id"]
        captured: dict = {}
        self.fake_vision(captured)
        response = self.messages(
            [{"type": "image", "source": {"type": "file", "file_id": file_id}}]
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(captured["question"], vision.DEFAULT_QUESTION)

    def test_data_question_with_image_queries_db(self) -> None:
        file_id = self.upload().json()["id"]
        captured: dict = {}

        async def identify(llm, images, question, **kwargs):
            return "设备名称：工艺冷水机4\n表计编号：4-AH09-2"

        vision.extract_identifiers = identify

        async def fake_agent(
            question,
            thinking=False,
            history=None,
            progress=None,
            feedback_context="",
            image_context="",
        ):
            captured["question"] = question
            captured["image_context"] = image_context
            return AgentResult(
                intent="total",
                title="今日用电量",
                answer="4-AH09-2 今日用电量 12.3 kWh。",
                thinking=[],
                facts={"mode": "image+db"},
            )

        app_module.agent.answer = fake_agent
        response = self.messages(
            [
                {"type": "image", "source": {"type": "file", "file_id": file_id}},
                {"type": "text", "text": "再调查一下图中表计的今日用电量"},
            ]
        )
        self.assertEqual(response.status_code, 200, response.text)
        text = response.json()["content"][0]["text"]
        self.assertIn("图中识别", text)
        self.assertIn("4-AH09-2", text)
        self.assertIn("12.3", text)
        self.assertEqual(captured["image_context"], "设备名称：工艺冷水机4\n表计编号：4-AH09-2")
        self.assertEqual(captured["question"], "再调查一下图中表计的今日用电量")

    def test_pure_image_question_does_not_touch_db(self) -> None:
        file_id = self.upload().json()["id"]
        captured: dict = {}
        self.fake_vision(captured)

        async def fail_agent(*args, **kwargs):
            raise AssertionError("纯看图问题不应进 agent")

        async def fail_identify(*args, **kwargs):
            raise AssertionError("纯看图问题不应抽标识")

        app_module.agent.answer = fail_agent
        vision.extract_identifiers = fail_identify
        response = self.messages(
            [
                {"type": "image", "source": {"type": "file", "file_id": file_id}},
                {"type": "text", "text": "这张图里写了什么？"},
            ]
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("METER A-102", response.json()["content"][0]["text"])

    def test_expired_file_id_is_410(self) -> None:
        response = self.messages(
            [
                {"type": "image", "source": {"type": "file", "file_id": "file-api-0123456789abcdef"}},
                {"type": "text", "text": "看图"},
            ]
        )
        self.assertEqual(response.status_code, 410, response.text)

    def test_inline_base64_image(self) -> None:
        captured: dict = {}
        self.fake_vision(captured)
        response = self.messages(
            [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": base64.b64encode(PNG).decode(),
                    },
                },
                {"type": "text", "text": "看图"},
            ]
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(captured["images"], [("image/png", PNG)])

    def test_stream_image_answer(self) -> None:
        file_id = self.upload().json()["id"]
        self.fake_vision({}, answer="### 结论\n图片里是 A-102。")
        response = self.messages(
            [
                {"type": "image", "source": {"type": "file", "file_id": file_id}},
                {"type": "text", "text": "看图"},
            ],
            stream=True,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        self.assertIn("text_delta", body)
        self.assertIn("A-102", body)
        self.assertIn("message_stop", body)

    def test_delete_file(self) -> None:
        file_id = self.upload().json()["id"]
        response = self.client.delete(f"/anthropic/v1/files/{file_id}", headers=HEADERS)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(uploads.load(file_id))


class ImageIntentTest(unittest.TestCase):
    """哪些带图问题需要查库：数据问题查，纯看图问题不查。"""

    def test_data_questions_need_database(self) -> None:
        for question in (
            "再调查一下图中表计的今日用电量",
            "这张图里的设备昨天用了多少电",
            "图中表计最近一周的用电趋势",
            "这几台设备今天室温多少",
        ):
            self.assertTrue(app_module._image_wants_data(question), question)

    def test_pure_image_questions_do_not(self) -> None:
        for question in (
            "这张图里写了什么？",
            "帮我看看这张图有什么问题",
            "图里的表计是什么型号",
            vision.DEFAULT_QUESTION,
            "",
        ):
            self.assertFalse(app_module._image_wants_data(question), question)


if __name__ == "__main__":
    unittest.main()
