"""上传图片存储：写入 / 读取 / 过期 / 路径穿越。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

import uploads

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class UploadStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="uploads-"))
        self._old = uploads.STORE_DIR
        uploads.STORE_DIR = self.tmp

    def tearDown(self) -> None:
        uploads.STORE_DIR = self._old
        uploads.reset(self.tmp)

    def test_save_and_load_roundtrip(self) -> None:
        meta = uploads.save(PNG, "账单.png", "image/png")
        self.assertTrue(meta["id"].startswith("file-api-"))
        self.assertEqual(meta["size"], len(PNG))
        loaded = uploads.load(meta["id"])
        assert loaded is not None
        self.assertEqual(loaded["data"], PNG)
        self.assertEqual(loaded["mime_type"], "image/png")
        self.assertEqual(loaded["filename"], "账单.png")

    def test_rejects_non_image_and_empty(self) -> None:
        with self.assertRaises(uploads.UploadError):
            uploads.save(b"hello", "a.txt", "text/plain")
        with self.assertRaises(uploads.UploadError):
            uploads.save(b"", "a.png", "image/png")

    def test_rejects_fake_image_bytes(self) -> None:
        with self.assertRaises(uploads.UploadError) as caught:
            uploads.save(b"<html>not an image</html>", "a.png", "image/png")
        self.assertIn("不是有效", str(caught.exception))

    def test_mime_normalization(self) -> None:
        self.assertTrue(uploads.is_supported("image/jpg"))
        self.assertEqual(uploads._normalize_mime("image/JPG"), "image/jpeg")

    def test_rejects_oversized(self) -> None:
        old = uploads.MAX_BYTES
        uploads.MAX_BYTES = 10
        try:
            with self.assertRaises(uploads.UploadError) as caught:
                uploads.save(PNG, "a.png", "image/png")
            self.assertIn("太大", str(caught.exception))
        finally:
            uploads.MAX_BYTES = old

    def test_delete_and_unknown_id(self) -> None:
        meta = uploads.save(PNG, "a.png", "image/png")
        self.assertTrue(uploads.delete(meta["id"]))
        self.assertIsNone(uploads.load(meta["id"]))
        self.assertFalse(uploads.delete(meta["id"]))

    def test_rejects_path_traversal(self) -> None:
        for bad in ("../secret", "file-api-../../x", "", "file-api-ZZZZZZZZZZZZZZZZ"):
            self.assertIsNone(uploads.load(bad))
            self.assertFalse(uploads.delete(bad))

    def test_expired_file_is_removed(self) -> None:
        meta = uploads.save(PNG, "a.png", "image/png")
        meta_path = self.tmp / f"{meta['id']}.json"
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        payload["created_at"] = int(time.time()) - uploads.TTL_SECONDS - 10
        meta_path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertIsNone(uploads.load(meta["id"]))
        self.assertFalse(meta_path.exists())

    def test_cleanup_keeps_newest(self) -> None:
        old = uploads.MAX_FILES
        uploads.MAX_FILES = 2
        ids = []
        try:
            for index in range(4):
                meta = uploads.save(PNG + bytes([index]), f"{index}.png", "image/png")
                ids.append(meta["id"])
                # 显式错开 mtime，避免同一秒内创建导致顺序不确定
                stamp = time.time() + index
                os.utime(self.tmp / f"{meta['id']}.json", (stamp, stamp))
        finally:
            uploads.MAX_FILES = old
        remaining = [file_id for file_id in ids if uploads.load(file_id)]
        self.assertEqual(remaining, ids[-2:])

    def test_mime_from_name(self) -> None:
        self.assertEqual(uploads.mime_for_name("a.JPG"), "image/jpeg")
        self.assertEqual(uploads.mime_for_name("a.webp"), "image/webp")
        self.assertEqual(uploads.mime_for_name("a.txt"), "")


if __name__ == "__main__":
    unittest.main()
