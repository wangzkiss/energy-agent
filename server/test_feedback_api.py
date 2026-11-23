"""反馈接口的 API 级单测：鉴权、写入、读取、撤销（不连库、不调模型）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import app as bff
import feedback


class FeedbackApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._feedback_dir = feedback.FEEDBACK_DIR
        self._conversation_dir = feedback.CONVERSATION_DIR
        feedback.FEEDBACK_DIR = root / "feedback"
        feedback.CONVERSATION_DIR = root / "conversations"
        self.client = TestClient(bff.app)
        self.headers = {"x-api-key": bff.settings.bff_token}

    def tearDown(self) -> None:
        feedback.FEEDBACK_DIR = self._feedback_dir
        feedback.CONVERSATION_DIR = self._conversation_dir
        self.tmp.cleanup()

    def payload(self, **overrides):
        body = {
            "session_id": "session-1",
            "message_id": "msg-1",
            "rating": "down",
            "comment": "数字对不上",
            "question": "本月总用电是多少？",
            "answer": "本月总用电 123 kWh",
        }
        body.update(overrides)
        return body

    def test_put_then_list(self) -> None:
        res = self.client.post("/feedback", headers=self.headers, json=self.payload())
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["item"]["rating"], "down")

        res = self.client.get(
            "/feedback", headers=self.headers, params={"session_id": "session-1"}
        )
        self.assertEqual(res.status_code, 200, res.text)
        items = res.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["comment"], "数字对不上")

    def test_filter_by_rating(self) -> None:
        self.client.post("/feedback", headers=self.headers, json=self.payload(message_id="m1"))
        self.client.post(
            "/feedback",
            headers=self.headers,
            json=self.payload(message_id="m2", rating="up", comment=""),
        )
        res = self.client.get(
            "/feedback",
            headers=self.headers,
            params={"session_id": "session-1", "rating": "up"},
        )
        self.assertEqual([item["message_id"] for item in res.json()["items"]], ["m2"])

    def test_delete_retracts(self) -> None:
        self.client.post("/feedback", headers=self.headers, json=self.payload())
        res = self.client.request(
            "DELETE",
            "/feedback",
            headers=self.headers,
            params={"session_id": "session-1", "message_id": "msg-1"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        res = self.client.get(
            "/feedback", headers=self.headers, params={"session_id": "session-1"}
        )
        self.assertEqual(res.json()["items"], [])

    def test_rejects_invalid_payload(self) -> None:
        res = self.client.post(
            "/feedback", headers=self.headers, json=self.payload(rating="meh")
        )
        self.assertEqual(res.status_code, 400)
        res = self.client.post(
            "/feedback", headers=self.headers, json=self.payload(session_id="")
        )
        self.assertEqual(res.status_code, 400)

    def test_conversation_turns(self) -> None:
        feedback.record_turn("session-1", "本月总用电", "123 kWh", intent="total")
        res = self.client.get(
            "/conversations",
            headers=self.headers,
            params={"session_id": "session-1"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        turns = res.json()["turns"]
        self.assertEqual(turns[0]["question"], "本月总用电")
        self.assertEqual(turns[0]["intent"], "total")

    def test_requires_token(self) -> None:
        res = self.client.post(
            "/feedback", headers={"x-api-key": "wrong"}, json=self.payload()
        )
        self.assertEqual(res.status_code, 401)


if __name__ == "__main__":
    unittest.main()
