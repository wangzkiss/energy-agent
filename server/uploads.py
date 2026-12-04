"""上传图片的临时存储：给 `/anthropic/v1/files` 用（只收图片，落盘 + 24h TTL）。

前端上传后拿到的 `file_id` 会被写进消息的 `image` 块；`/anthropic/v1/messages`
再按 `file_id` 取回原始字节交给模型。这里只做“本地演示级”的存储：
进程内不需要共享状态，重启后历史图片会失效（会话里的本地原件仍在 IndexedDB）。
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("energy-uploads")

STORE_DIR = Path(__file__).resolve().parent / ".cache" / "uploads"
TTL_SECONDS = 24 * 3600
MAX_BYTES = 10 * 1024 * 1024
MAX_FILES = 200

# 只接受模型能直接吃的图片格式；GIF 按首帧处理，动图不做拆帧。
ALLOWED_MIME = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}

ID_PATTERN = re.compile(r"^file-api-[0-9a-f]{16}$")


class UploadError(ValueError):
    """上传参数不合法；调用方转成 4xx。"""


def is_supported(mime_type: str) -> bool:
    return str(mime_type or "").lower() in ALLOWED_MIME


def _normalize_mime(mime_type: str) -> str:
    mime = str(mime_type or "").lower()
    return "image/jpeg" if mime == "image/jpg" else mime


def looks_like_image(data: bytes, mime_type: str) -> bool:
    """按文件头校验，避免把任意字节伪装成图片喂给模型。"""
    mime = _normalize_mime(mime_type)
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    if mime == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def mime_for_name(filename: str) -> str:
    suffix = Path(str(filename or "")).suffix.lower().lstrip(".")
    return {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}.get(suffix, "")


def _meta_path(root: Path, file_id: str) -> Path:
    return root / f"{file_id}.json"


def _data_path(root: Path, file_id: str) -> Path:
    return root / f"{file_id}.bin"


def save(data: bytes, filename: str, mime_type: str, *, root: Path | None = None) -> dict[str, Any]:
    """保存一张图片，返回 Files API 形状的元数据。"""
    mime = _normalize_mime(mime_type)
    if not is_supported(mime):
        raise UploadError(f"只支持 PNG/JPEG/WebP/GIF 图片，收到 {mime or '未知类型'}")
    if not data:
        raise UploadError("图片是空的")
    if len(data) > MAX_BYTES:
        raise UploadError(f"图片太大（{len(data) / 1024 / 1024:.1f}MB），上限 {MAX_BYTES // 1024 // 1024}MB")
    if not looks_like_image(data, mime):
        raise UploadError("不是有效的图片文件（内容与声明的格式不符）")

    directory = root or STORE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    # 给即将写入的这张留一个名额，保证清理后总数不超过 MAX_FILES。
    _cleanup(directory, keep=max(0, MAX_FILES - 1))

    file_id = f"file-api-{secrets.token_hex(8)}"
    meta = {
        "id": file_id,
        "type": "file",
        "filename": str(filename or f"{file_id}.png")[:200],
        "mime_type": mime,
        "size": len(data),
        "created_at": int(time.time()),
    }
    # 先写临时文件再改名，避免读到写了一半的图片。
    tmp = _data_path(directory, file_id).with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(_data_path(directory, file_id))
    _meta_path(directory, file_id).write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8"
    )
    return meta


def load(file_id: str, *, root: Path | None = None) -> dict[str, Any] | None:
    """按 file_id 取回图片；不存在或过期返回 None。"""
    if not ID_PATTERN.match(str(file_id or "")):
        return None
    directory = root or STORE_DIR
    meta_path = _meta_path(directory, file_id)
    data_path = _data_path(directory, file_id)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        data = data_path.read_bytes()
    except (OSError, ValueError):
        return None
    created = int(meta.get("created_at") or 0)
    if created and time.time() - created > TTL_SECONDS:
        delete(file_id, root=directory)
        return None
    if not isinstance(meta, dict) or not data:
        return None
    return {
        "id": file_id,
        "filename": str(meta.get("filename") or ""),
        "mime_type": str(meta.get("mime_type") or ""),
        "size": len(data),
        "data": data,
    }


def delete(file_id: str, *, root: Path | None = None) -> bool:
    """删除一张图片；不存在时返回 False。"""
    if not ID_PATTERN.match(str(file_id or "")):
        return False
    directory = root or STORE_DIR
    removed = False
    for path in (_meta_path(directory, file_id), _data_path(directory, file_id)):
        try:
            path.unlink()
            removed = True
        except OSError:
            continue
    return removed


def _cleanup(directory: Path, keep: int = MAX_FILES) -> None:
    """清掉过期文件；顺便限制总数量，避免本地演示把磁盘占满。"""
    now = time.time()
    metas = sorted(
        directory.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True
    )
    for index, meta_path in enumerate(metas):
        try:
            expired = now - meta_path.stat().st_mtime > TTL_SECONDS
            too_many = index >= keep
            if not expired and not too_many:
                continue
            file_id = meta_path.stem
            meta_path.unlink()
            _data_path(directory, file_id).unlink()
        except OSError:
            continue
    for stale in directory.glob("*.tmp"):
        try:
            if now - stale.stat().st_mtime > 3600:
                stale.unlink()
        except OSError:
            continue


def reset(root: Path | None = None) -> None:
    """测试用：清空存储目录。"""
    directory = root or STORE_DIR
    shutil.rmtree(directory, ignore_errors=True)
