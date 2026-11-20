"""请求级 trace：一行一个 JSON，用于回放、成本核算和问题定位。

写失败只记 debug 日志，绝不影响对话主链路。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger("energy-trace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TRACE_PATH = Path(
    os.getenv("AGENT_TRACE_PATH") or (PROJECT_ROOT / "logs" / "trace.jsonl")
)


def write(record: dict[str, Any], *, path: Path | str | None = None) -> None:
    target = Path(path) if path is not None else TRACE_PATH
    line = json.dumps(record, ensure_ascii=False, default=str)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        logger.debug("trace write failed: %s", target, exc_info=True)
