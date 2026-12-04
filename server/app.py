"""FastAPI BFF：对前端暴露 Anthropic Messages 兼容接口。

启动：
    python -m uvicorn app:app --host 127.0.0.1 --port 8088 --reload
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

import feedback
import prewarm
import trace as trace_log
import uploads
import usage as usage_meter
import vision
from agent import DATA_INTENTS, EnergyAgent, detect_intent
from caches import SCHEMA_CACHE, SQL_CACHE
from config import settings
from knowledge import knowledge_payload
from llm import LLMClient, LLMError
from model_config import load as load_model_config
from model_config import normalize as normalize_model_config
from model_config import public as public_model_config
from model_config import save as save_model_config
from models import (
    ChatRequest,
    content_to_text,
    last_user_message,
    latest_user_images,
)
from providers import get_provider
from semantic import plan_question
from tenants import tenant_rows
from toolbox import metric_cache_stats

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("energy-bff")

provider = get_provider()
llm = LLMClient(max_retries=settings.llm_max_retries)
agent = EnergyAgent(provider, llm)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    task = None
    if settings.schema_prewarm:
        # 后台预热，不阻塞端口就绪；失败只写日志。
        task = asyncio.create_task(prewarm.prewarm_schemas())
    try:
        yield
    finally:
        if task is not None and not task.done():
            task.cancel()


app = FastAPI(title="能效 Agent BFF", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _apply_model_config(config: dict[str, Any]) -> None:
    """设置页保存后重建客户端，并让 Agent / 调查循环立即使用新模型。"""
    global llm
    client = LLMClient(config, max_retries=settings.llm_max_retries)
    llm = client
    agent.llm = client
    investigator = getattr(agent, "investigator", None)
    if investigator is not None:
        investigator.llm = client


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _read_token(request: Request) -> str:
    token = request.headers.get("x-api-key", "").strip()
    if token:
        return token
    authorization = request.headers.get("authorization", "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def _require_auth(request: Request) -> None:
    if not settings.bff_token:
        return
    if _read_token(request) != settings.bff_token:
        raise HTTPException(status_code=401, detail="访问令牌无效")


def _line_chunks(text: str) -> list[str]:
    """按行切分并保留换行符，让前端逐行渲染而不是整段刷出。"""
    if not text:
        return [""]
    return text.splitlines(keepends=True)


def _line_delay(line_count: int) -> float:
    """把总输出时长摊到每一行：短回答不拖沓，长回答也不会太慢。"""
    if line_count <= 0:
        return 0.0
    target = settings.answer_stream_seconds
    if target <= 0:
        return 0.0
    # 单行最少 25ms、最多 180ms；总时长受 ANSWER_STREAM_SECONDS 控制。
    return min(0.18, max(0.025, target / line_count))


def _write_trace(
    request_id: str,
    question: str,
    result: Any,
    duration: float,
    *,
    usage: dict[str, Any] | None = None,
    timeout: bool = False,
) -> None:
    """每次提问写一行 trace，供回放、成本核算和失败定位。"""
    if not settings.trace_enabled:
        return
    facts = getattr(result, "facts", None) or {}
    trace_log.write(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "request_id": request_id,
            "question": " ".join(str(question).split())[:160],
            "intent": getattr(result, "intent", None),
            "outcome": "timeout" if timeout else ("ok" if result is not None else "error"),
            "duration_seconds": round(duration, 2),
            "tool_calls": len(facts.get("tool_calls") or []),
            "sql_queries": len(facts.get("sql_log") or []),
            # 每步工具明细 + 数字回验结果：定位慢在哪、错在哪都靠这两块。
            "steps": facts.get("agent_steps") or [],
            "verify": facts.get("verify") or {},
            "usage": usage or {},
            "model": llm.model,
        }
    )


_ANSWER_LIMITER: asyncio.Semaphore | None = None
_IN_FLIGHT = 0


def _limiter() -> asyncio.Semaphore | None:
    """全局并发闸门：保护 Archery 会话和模型配额。0 表示不限制。"""
    global _ANSWER_LIMITER
    if settings.agent_max_concurrency <= 0:
        return None
    if _ANSWER_LIMITER is None:
        _ANSWER_LIMITER = asyncio.Semaphore(settings.agent_max_concurrency)
    return _ANSWER_LIMITER


async def _with_limit(coro: Any) -> Any:
    global _IN_FLIGHT
    limiter = _limiter()
    if limiter is None:
        return await coro
    async with limiter:
        _IN_FLIGHT += 1
        try:
            return await coro
        finally:
            _IN_FLIGHT -= 1


def _extract_query_log(answer: str) -> list[dict[str, Any]] | None:
    """把答案里的 ```query-log 块解析成结构化记录，供 SSE 事件和外部客户端使用。"""
    match = re.search(r"```query-log\s*(\{.*?\})\s*```", answer or "", re.S)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except (ValueError, TypeError):
        return None
    records = payload.get("records") if isinstance(payload, dict) else None
    return records if isinstance(records, list) else None


async def _stop_task(task: asyncio.Task[Any] | None) -> None:
    """客户端断开时取消仍在执行的调查任务。"""
    if task is None or task.done():
        return
    logger.info("client disconnected: cancelling in-flight investigation")
    task.cancel()
    with contextlib.suppress(BaseException):  # noqa: BLE001 - 关流只关心任务停下
        await task


def _stages(question: str) -> list[str]:
    plan = plan_question(question)
    if plan.key == "cold_station_electricity":
        return [
            "识别冷站用电指标",
            "读取冷站与设备映射",
            "检查电表是否可用",
            "按冷站聚合用电",
            "组织结论与边界",
        ]
    if plan.key == "cold_station_cooling":
        return ["识别冷站冷量指标", "读取冷站配置", "检查冷量口径", "说明边界"]
    if plan.key == "energy_anomaly":
        return [
            "识别用电异常问题",
            "读取当前区间用电",
            "读取前 7 天基线",
            "计算偏差并判断",
            "组织结论与边界",
        ]
    if plan.key in ("device_count", "meter_count", "asset_counts"):
        return ["识别实体数量", "读取 MySQL 台账", "过滤租户与删除标记", "返回数量"]
    intent = detect_intent(question)
    if intent == "capability":
        return ["读取能力清单", "整理数据口径与边界"]
    if intent == "room_temp":
        return ["解析设备名称", "解析设备 ID", "读取最近点位", "校验在线状态"]
    if intent == "control":
        return ["解析时间范围", "选择控制任务模板", "聚合成功/失败", "核对状态码口径"]
    if intent == "alarm":
        return ["解析时间范围", "探测告警表", "按级别/状态聚合", "判断是否可用"]
    if intent == "knowledge":
        return ["识别指标与问题类型", "匹配代码路由", "核对库表字段", "整理口径与边界"]
    if intent == "memory":
        return ["读取会话历史", "定位上一轮问题", "组织承接回答"]
    if intent == "data_quality":
        return ["解析数据粒度", "读取小时表", "按整点聚合", "校验表计覆盖", "组织结论"]
    if intent == "mysql":
        return [
            "选择 MySQL 业务库",
            "读取表结构",
            "生成只读 SQL",
            "执行并观察结果",
            "必要时修正查询",
            "组织结论",
        ]
    if intent == "cold_station":
        return ["解析租户与冷站意图", "读取冷站配置表", "校验配置记录", "整理冷站清单"]
    return [
        "解析问题与时间范围",
        "选择数据源与指标模板",
        "通过 Archery 查询（只读）",
        "校验数据完整性",
        "组织结论",
    ]


@app.get("/")
async def root() -> dict[str, Any]:
    return {
        "name": "能效 Agent BFF",
        "endpoints": [
            "GET /models",
            "GET /tenants",
            "GET /knowledge",
            "POST /anthropic/v1/messages",
            "GET /health",
            "POST/GET/DELETE /feedback",
            "GET /conversations",
            "GET/PUT /model/config",
            "POST /model/probe",
        ],
    }


IMAGE_QUERY_INTENTS = DATA_INTENTS | {"data_quality", "mysql", "cold_station"}
IMAGE_QUERY_HINTS = (
    "查",
    "统计",
    "多少",
    "用电",
    "电量",
    "电耗",
    "负荷",
    "功率",
    "温度",
    "告警",
    "报警",
    "趋势",
    "排名",
    "读数",
    "电费",
    "对比",
)


def _image_wants_data(question: str) -> bool:
    """图片 + 这类问题需要查库：图里只有设备/编号，数字得从库里取。"""
    text = (question or "").strip()
    # 没写问题（只发了图）时按“解读这张图”处理，不去查库。
    if not text or text == vision.DEFAULT_QUESTION:
        return False
    intent = detect_intent(text)
    if intent in IMAGE_QUERY_INTENTS:
        return True
    if intent != "unknown":
        return False
    return any(word in text for word in IMAGE_QUERY_HINTS)


async def _answer_with_images(
    question: str,
    images: list[tuple[str, bytes]],
    history: list[dict[str, str]],
    thinking_enabled: bool,
    feedback_context: str,
    progress: Any = None,
) -> Any:
    """带图问题：先抽取图中的设备/表计标识，需要业务数据时按标识查库。

    纯看图问题（这张图写了什么）仍走 vision.answer；只有问题本身要用电/设备
    数据、且图里能抽出标识时才进 agent 的工具调查，避免“图里没数字就拒答”。
    """
    identifiers = ""
    if _image_wants_data(question) and getattr(agent.config, "agent_tool_loop", True):
        if progress is not None:
            await progress("识别图片中的设备名称/表计编号")
        try:
            identifiers = await vision.extract_identifiers(llm, images, question)
        except vision.VisionError as exc:
            logger.info("图片标识抽取失败，退回看图回答：%s", exc)
            identifiers = ""
    if identifiers:
        result = await agent.answer(
            question,
            thinking_enabled,
            history=history,
            progress=progress,
            feedback_context=feedback_context,
            image_context=identifiers,
        )
        result.answer = f"> 图中识别：{identifiers.replace(chr(10), '；')}\n\n{result.answer}"
        result.facts["image_identifiers"] = identifiers
        return result
    return await vision.answer(llm, images, question, history=history, progress=progress)


@app.get("/health")
async def health() -> dict[str, Any]:
    current_tenant = next((row for row in tenant_rows() if row["current"]), None)
    model_view = public_model_config()
    return {
        "status": "ok",
        "data_provider": provider.mode,
        "dataset": provider.dataset,
        "llm_model": llm.model,
        "llm_base_url": llm.base_url,
        "llm_protocol": llm.protocol,
        "llm_configured": llm.configured,
        "llm_last_error": getattr(llm, "last_error", ""),
        "model_config": model_view,
        "auth_required": bool(settings.bff_token),
        "current_tenant_id": settings.doris_tenant_id,
        "current_tenant_name": current_tenant["name"] if current_tenant else None,
        "current_tenant_db": settings.doris_db,
        "current_project_id": settings.doris_project_id,
        "allow_tenant_query": settings.allow_tenant_query,
        "conversation_memory": "messages_history",
        "metric_semantic_layer": "semantic.py",
        "hourly_completeness": "dm_eo_e_meter_hi",
        "mysql_data_source": (
            f"{settings.mysql_db}（{settings.mysql_archery_instance} / Archery 只读）"
            if settings.mysql_enabled
            else None
        ),
        "sql_investigation": "llm_tool_loop",
        "image_input": {
            "enabled": True,
            "mode": "vision_answer",
            "max_images": vision.MAX_IMAGES,
            "max_mb": uploads.MAX_BYTES // 1024 // 1024,
            "protocol": llm.protocol,
        },
        "agent_tool_loop": settings.agent_tool_loop,
        "agent_native_tools": settings.agent_native_tools,
        "agent_max_concurrency": settings.agent_max_concurrency,
        "agent_in_flight": _IN_FLIGHT,
        "agent_progress_blocks": settings.agent_progress_blocks,
        "answer_verify": settings.answer_verify,
        "agent_max_steps": settings.agent_max_steps,
        "agent_deadline_seconds": settings.agent_deadline_seconds,
        "llm_max_retries": llm.max_retries,
        "answer_stream_seconds": settings.answer_stream_seconds,
        "agent_tools": [
            "metric",
            "run_sql",
            "find_tables",
            "search_columns",
            "describe_table",
            "table_profile",
            "knowledge",
            "read_code",
            "tenants",
        ],
        "schema_cache": SCHEMA_CACHE.stats(),
        "schema_prewarm": prewarm.STATUS.as_dict(),
        "sql_cache": SQL_CACHE.stats(),
        "metric_cache": metric_cache_stats(),
        "trace": {"enabled": settings.trace_enabled, "path": str(trace_log.TRACE_PATH)},
        "feedback": {
            "dir": str(feedback.FEEDBACK_DIR),
            "conversation_dir": str(feedback.CONVERSATION_DIR),
        },
    }


@app.get("/health/llm")
async def health_llm() -> dict[str, Any]:
    return {"ok": await llm.ping(), "model": llm.model, "protocol": llm.protocol}


@app.get("/model/config")
async def model_config_get(request: Request) -> dict[str, Any]:
    """当前生效的模型配置（API Key 只返回是否已配置）。"""
    _require_auth(request)
    return public_model_config()


@app.put("/model/config")
async def model_config_put(request: Request) -> dict[str, Any]:
    _require_auth(request)
    try:
        patch = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="请求体需要是 JSON 对象")
    try:
        config = save_model_config(patch)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _apply_model_config(config)
    logger.info(
        "model config updated: protocol=%s base=%s model=%s",
        config["protocol"],
        config["base_url"],
        config["model"],
    )
    return public_model_config()


@app.post("/model/probe")
async def model_probe(request: Request) -> dict[str, Any]:
    """用当前或草稿配置探测连通性并拉取模型列表；不落盘。"""
    _require_auth(request)
    body: dict[str, Any] = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except ValueError:
        body = {}
    current = load_model_config()
    merged = {key: current[key] for key in ("base_url", "protocol", "model", "api_key", "timeout")}
    for key in ("base_url", "protocol", "model", "api_key", "timeout"):
        if key in body:
            merged[key] = body[key]
    try:
        config = normalize_model_config(merged)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    client = LLMClient(config)
    started = time.perf_counter()
    try:
        models = await client.list_models()
    except LLMError as exc:
        return {
            "ok": False,
            "models": [],
            "error": str(exc),
            "latency_ms": round((time.perf_counter() - started) * 1000),
        }
    return {
        "ok": True,
        "models": models,
        "error": None,
        "latency_ms": round((time.perf_counter() - started) * 1000),
    }


@app.get("/models")
async def models(request: Request) -> dict[str, Any]:
    _require_auth(request)
    return {
        "data": [
            {
                "type": "model",
                "id": settings.llm_model,
                "display_name": settings.llm_model,
                "created_at": "2025-01-01T00:00:00Z",
            }
        ],
        "has_more": False,
        "first_id": settings.llm_model,
        "last_id": settings.llm_model,
    }


@app.get("/tenants")
async def tenants(request: Request) -> dict[str, Any]:
    _require_auth(request)
    rows = tenant_rows()
    return {
        "data": rows,
        "current_tenant_id": settings.doris_tenant_id,
        "current_tenant_db": settings.doris_db,
        "current_project_id": settings.doris_project_id,
        "allow_tenant_query": settings.allow_tenant_query,
    }


@app.get("/knowledge")
async def knowledge(request: Request) -> dict[str, Any]:
    _require_auth(request)
    return knowledge_payload()


@app.post("/feedback")
async def feedback_put(request: Request) -> dict[str, Any]:
    """记录/更新一条回答评价。差评原因会进入本会话后续回答的提示词。"""
    _require_auth(request)
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体需要是 JSON 对象")
    try:
        item = feedback.put(
            payload.get("session_id"),
            payload.get("message_id"),
            payload.get("rating"),
            comment=payload.get("comment"),
            question=payload.get("question"),
            answer=payload.get("answer"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info(
        "feedback %s session=%s message=%s",
        item["rating"],
        item["session_id"],
        item["message_id"],
    )
    return {"ok": True, "item": item}


@app.get("/feedback")
async def feedback_list(
    request: Request, session_id: str = "", rating: str = ""
) -> dict[str, Any]:
    """读取反馈：session_id 必填；rating 可选 up/down。"""
    _require_auth(request)
    rows = feedback.items(session_id)
    if rating in feedback.RATINGS:
        rows = [row for row in rows if row["rating"] == rating]
    return {"ok": True, "items": rows}


@app.get("/conversations")
async def conversations(
    request: Request, session_id: str = "", limit: int = 20
) -> dict[str, Any]:
    """读取某会话最近的问答轮次，供后续 agent 还原对话内容。"""
    _require_auth(request)
    keep = max(1, min(int(limit or 20), 200))
    return {"ok": True, "turns": feedback.read_turns(session_id, limit=keep)}


@app.delete("/feedback")
async def feedback_delete(
    request: Request, session_id: str = "", message_id: str = ""
) -> dict[str, Any]:
    """撤销一条反馈。"""
    _require_auth(request)
    try:
        feedback.delete(session_id, message_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/anthropic/v1/files")
async def upload_file(request: Request) -> JSONResponse:
    """上传图片（Files API 的本地实现，只收图片）。

    前端把图片压到 ~1MB 后以 JSON + base64 上传，不依赖 multipart 解析库；
    响应用 Anthropic Files API 的字段形状，前端只消费 `id`。
    """
    _require_auth(request)
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")

    filename = str(payload.get("filename") or "").strip() or "image.png"
    media_type = str(payload.get("media_type") or "").strip().lower() or uploads.mime_for_name(filename)
    data_b64 = payload.get("data")
    if not isinstance(data_b64, str) or not data_b64.strip():
        raise HTTPException(status_code=400, detail="缺少图片数据 data（base64）")
    try:
        raw = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="图片 base64 解码失败") from exc

    try:
        meta = uploads.save(raw, filename, media_type)
    except uploads.UploadError as exc:
        status = 413 if "太大" in str(exc) else 415
        raise HTTPException(status_code=status, detail=str(exc)) from exc

    return JSONResponse(
        content={
            "id": meta["id"],
            "type": "file",
            "filename": meta["filename"],
            "mime_type": meta["mime_type"],
            "size_bytes": meta["size"],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(meta["created_at"])),
        }
    )


@app.delete("/anthropic/v1/files/{file_id}")
async def delete_file(file_id: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    uploads.delete(file_id)
    return {"id": file_id, "type": "file_deleted", "deleted": True}


@app.post("/anthropic/v1/messages")
async def messages(request: Request):
    _require_auth(request)
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON") from exc

    try:
        body = ChatRequest.model_validate(payload)
    except Exception as exc:  # noqa: BLE001 - 返回前端可读的错误
        raise HTTPException(status_code=400, detail=f"请求体不符合协议: {exc}") from exc

    last_user = last_user_message(body.messages)
    question = content_to_text(last_user.content) if last_user is not None else ""
    # 只认本轮最后一条用户消息里的图片；历史图片不重复回传，追问靠上一轮回答。
    image_blocks = latest_user_images(body.messages)
    images: list[tuple[str, bytes]] = []
    if image_blocks:
        if len(image_blocks) > vision.MAX_IMAGES:
            raise HTTPException(
                status_code=400, detail=f"一次最多分析 {vision.MAX_IMAGES} 张图片"
            )
        images, missing = vision.resolve_images(image_blocks)
        if not images:
            detail = (
                "图片已过期，请重新上传"
                if missing
                else "图片格式不支持，请上传 PNG/JPEG/WebP/GIF"
            )
            raise HTTPException(status_code=410, detail=detail)
    if images and not question.strip():
        question = vision.DEFAULT_QUESTION
    if not question:
        raise HTTPException(status_code=400, detail="没有找到用户问题")
    history = [
        {"role": message.role, "content": content_to_text(message.content)}
        for message in body.messages
    ]
    # 前端在请求头带会话 ID；同一个会话的历史差评会注入提示词，供 agent 调整。
    session_id = (request.headers.get("x-chat-session") or "").strip()
    feedback_context = feedback.context_block(session_id) if session_id else ""

    thinking_enabled = bool(
        isinstance(body.thinking, dict) and body.thinking.get("type") == "enabled"
    )
    request_id = uuid.uuid4().hex
    started = time.perf_counter()

    if not body.stream:
        usage_meter.begin()
        try:
            if images:
                result = await asyncio.wait_for(
                    _with_limit(
                        _answer_with_images(
                            question, images, history, thinking_enabled, feedback_context
                        )
                    ),
                    timeout=settings.agent_deadline_seconds,
                )
            else:
                result = await asyncio.wait_for(
                    _with_limit(
                        agent.answer(
                            question,
                            thinking_enabled,
                            history=history,
                            feedback_context=feedback_context,
                        )
                    ),
                    timeout=settings.agent_deadline_seconds,
                )
        except vision.VisionError as exc:
            _write_trace(request_id, question, None, time.perf_counter() - started)
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except asyncio.TimeoutError:
            _write_trace(request_id, question, None, time.perf_counter() - started, timeout=True)
            raise HTTPException(
                status_code=504,
                detail=f"查询超时（超过 {settings.agent_deadline_seconds:.0f} 秒）",
            )
        tokens = usage_meter.snapshot()
        logger.info(
            "chat intent=%s duration=%.2fs provider=%s tokens=%s/%s",
            result.intent,
            time.perf_counter() - started,
            result.facts.get("mode", provider.mode),
            tokens["input_tokens"],
            tokens["output_tokens"],
        )
        _write_trace(request_id, question, result, time.perf_counter() - started, usage=tokens)
        feedback.record_turn(
            session_id,
            question,
            result.answer,
            intent=result.intent,
            request_id=request_id,
        )
        return JSONResponse(
            content={
                "id": request_id,
                "type": "message",
                "role": "assistant",
                "model": body.model,
                "content": [{"type": "text", "text": result.answer}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": tokens["input_tokens"],
                    "cache_creation_input_tokens": tokens["cache_creation_input_tokens"],
                    "cache_read_input_tokens": tokens["cache_read_input_tokens"],
                    "output_tokens": tokens["output_tokens"],
                },
            }
        )

    async def event_stream() -> AsyncIterator[str]:
        # 每个流式请求一个独立的计量桶；answer_task 继承该上下文。
        usage_meter.begin()
        yield _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {"id": request_id, "model": body.model},
            },
        )

        # 真实进度：agent 每执行一步（解析问题/查表结构/读知识/跑指标/跑 SQL）
        # 都会推一条 stage，前端因此看到的是实际调查过程，而不是预置文案。
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        outcome: dict[str, Any] = {"result": None, "error": None, "timeout": False}

        async def progress(text: str) -> None:
            await queue.put(("stage", text))

        async def run() -> None:
            try:
                if images:
                    pending = _answer_with_images(
                        question,
                        images,
                        history,
                        thinking_enabled,
                        feedback_context,
                        progress=progress,
                    )
                else:
                    pending = agent.answer(
                        question,
                        thinking_enabled,
                        history=history,
                        progress=progress,
                        feedback_context=feedback_context,
                    )
                outcome["result"] = await asyncio.wait_for(
                    _with_limit(pending),
                    timeout=settings.agent_deadline_seconds,
                )
            except asyncio.TimeoutError:
                outcome["timeout"] = True
                logger.warning(
                    "agent deadline exceeded: %.0fs", settings.agent_deadline_seconds
                )
            except Exception as exc:  # noqa: BLE001 - 保留可读错误
                logger.exception("agent failed")
                outcome["error"] = exc
            finally:
                await queue.put(("done", None))

        answer_task = asyncio.create_task(run())
        block_index = 0
        thinking_index: int | None = None
        progress_index: int | None = None
        first_stage = True

        if thinking_enabled:
            yield _sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": block_index,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
            )
            thinking_index = block_index
            block_index += 1
        elif settings.agent_progress_blocks:
            # 用户没勾选“分析过程”时，仍然让他看到真实进度：用一个 thinking 块承载
            # 工具步骤（前端已有渲染），同时额外发 event: stage 供其它客户端消费。
            yield _sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": block_index,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
            )
            progress_index = block_index
            block_index += 1

        stream_index = thinking_index if thinking_index is not None else progress_index

        try:
            while True:
                kind, payload = await queue.get()
                if kind == "done":
                    break
                # 结构化进度事件：不依赖 thinking 开关，任何客户端都能拿到阶段名。
                yield _sse("stage", {"type": "stage", "stage": str(payload)})
                if stream_index is None:
                    continue
                prefix = "" if first_stage else "\n\n"
                first_stage = False
                yield _sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": stream_index,
                        "delta": {
                            "type": "thinking_delta",
                            "thinking": prefix + str(payload),
                        },
                    },
                )

            if stream_index is not None:
                yield _sse(
                    "content_block_stop",
                    {"type": "content_block_stop", "index": stream_index},
                )

            result = outcome["result"]
            error_text = (
                f"查询失败：{outcome['error']}" if outcome["error"] is not None else ""
            )
            if result is None and not error_text:
                error_text = (
                    f"查询超时（超过 {settings.agent_deadline_seconds:.0f} 秒），"
                    "已停止继续查询；可以把问题拆小或缩短时间范围再试。"
                    if outcome.get("timeout")
                    else "查询没有返回结果，请稍后重试。"
                )

            text_index = block_index
            yield _sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": text_index,
                    "content_block": {"type": "text", "text": ""},
                },
            )

            answer_text = result.answer if result else error_text
            if result is not None:
                feedback.record_turn(
                    session_id,
                    question,
                    answer_text,
                    intent=result.intent,
                    request_id=request_id,
                )
            # 结构化查询记录：前端可以继续用答案里的 ```query-log 块，
            # 其它客户端直接消费这个事件，不用解析 Markdown。
            query_records = _extract_query_log(answer_text) if result else None
            if query_records:
                yield _sse(
                    "query_log",
                    {"type": "query_log", "records": query_records},
                )
            # 逐行输出：Markdown 表格/列表按整行出现，阅读节奏接近“打字机”。
            lines = _line_chunks(answer_text)
            delay = _line_delay(len(lines))
            for line in lines:
                yield _sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": text_index,
                        "delta": {"type": "text_delta", "text": line},
                    },
                )
                if delay:
                    await asyncio.sleep(delay)

            yield _sse(
                "content_block_stop",
                {"type": "content_block_stop", "index": text_index},
            )
            tokens = usage_meter.snapshot()
            yield _sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "title": result.title if result else "查询失败",
                    },
                    "usage": {
                        "input_tokens": tokens["input_tokens"],
                        "cache_creation_input_tokens": tokens["cache_creation_input_tokens"],
                        "cache_read_input_tokens": tokens["cache_read_input_tokens"],
                        "output_tokens": tokens["output_tokens"],
                    },
                },
            )
            yield _sse("message_stop", {"type": "message_stop"})
            logger.info(
                "chat intent=%s duration=%.2fs provider=%s tokens=%s/%s",
                result.intent
                if result
                else ("timeout" if outcome.get("timeout") else "error"),
                time.perf_counter() - started,
                provider.mode,
                tokens["input_tokens"],
                tokens["output_tokens"],
            )
            _write_trace(
                request_id,
                question,
                result,
                time.perf_counter() - started,
                usage=tokens,
                timeout=bool(outcome.get("timeout")),
            )
        finally:
            # 用户关页面/断连时生成器被关闭：取消仍在跑的调查，别继续空烧模型和 Archery。
            await _stop_task(answer_task)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8088, reload=False)
