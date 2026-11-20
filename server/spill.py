"""工具结果溢出（spill）：超长结果落盘，上下文里只留摘要 + 路径。

对标 deepseek-harness 的 spill 策略：模型看到的是“行数 + 前几行 + 落盘路径”，
需要细节时再用 spill_read 分段取回，既不丢证据，也不把上下文撑爆。
"""
from __future__ import annotations

import hashlib
import time
from pathlib import Path

SPILL_DIR = Path(__file__).resolve().parent.parent / "logs" / "spill"


def store(text: str, *, kind: str = "rows") -> Path:
    """把超长文本写到 spill 目录，返回路径；写失败抛 OSError 由调用方降级。"""
    SPILL_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    name = f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{digest}.txt"
    path = SPILL_DIR / name
    path.write_text(text, encoding="utf-8")
    return path


def resolve(path: str) -> Path:
    """只允许读 spill 目录内的文件，防止被诱导读任意路径。"""
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = SPILL_DIR / candidate
    resolved = candidate.resolve()
    root = SPILL_DIR.resolve()
    if root not in resolved.parents and resolved != root:
        raise ValueError(f"spill 路径不在 {root} 下：{path}")
    if not resolved.is_file():
        raise ValueError(f"spill 文件不存在：{path}")
    return resolved


def read(path: str, *, offset: int = 0, limit: int = 4000) -> tuple[str, int]:
    """按字符区间读取 spill 文件，返回 (片段, 总长度)。"""
    target = resolve(path)
    text = target.read_text(encoding="utf-8")
    start = max(int(offset), 0)
    end = start + max(int(limit), 1)
    return text[start:end], len(text)


__all__ = ["SPILL_DIR", "read", "resolve", "store"]
