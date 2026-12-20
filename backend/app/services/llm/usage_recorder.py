"""LLM token 用量记录器

在 LLMService 的每次调用结束后写入一条用量记录，用于按任务 / 按天统计。
请求前记录状态，请求后更新用量。写库失败时保留共享数据卷中的补写文件。
"""

from __future__ import annotations

import asyncio
import logging
import json
import os
import time
from pathlib import Path
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabaseTimeout

from app.db.session import async_session_factory
from app.models.llm_usage import LLMUsageRecord

logger = logging.getLogger(__name__)

_pending: set[asyncio.Task] = set()
failed_writes = 0
_last_replay = 0.0


def _normalize_usage(usage: Any) -> Dict[str, int]:
    """把 dict / LLMUsage 统一成 prompt/completion/total。"""
    if usage is None:
        return {"prompt": 0, "completion": 0, "total": 0}

    if isinstance(usage, dict):
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or 0)
    else:
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        total = int(getattr(usage, "total_tokens", 0) or 0)

    if not total:
        total = prompt + completion
    return {"prompt": max(prompt, 0), "completion": max(completion, 0), "total": max(total, 0)}


def _provider_name(config: Any) -> Optional[str]:
    provider = getattr(config, "provider", None)
    if provider is None:
        return None
    return str(getattr(provider, "value", provider))


async def _persist(payload: Dict[str, Any]) -> bool:
    global failed_writes
    from sqlalchemy import select
    from app.models.agent_task import AgentTask

    for attempt in range(3):
        try:
            async with async_session_factory() as db:
                if not payload["user_id"] and payload["task_id"]:
                    payload["user_id"] = await db.scalar(
                        select(AgentTask.created_by).where(AgentTask.id == payload["task_id"])
                    )
                # A lost commit acknowledgement must not duplicate the same call.
                stmt = insert(LLMUsageRecord).values(**payload)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["id"],
                    set_={key: getattr(stmt.excluded, key) for key in payload if key != "id"},
                    where=(LLMUsageRecord.finished_at.is_(None) | stmt.excluded.finished_at.isnot(None)),
                )
                await db.execute(stmt)
                await db.commit()
                return True
        except Exception as exc:
            if attempt < 2 and isinstance(exc, (DBAPIError, DatabaseTimeout, OSError, TimeoutError)):
                await asyncio.sleep(0.1 * (2 ** attempt))
                continue
            failed_writes += 1
            logger.warning("Usage write failed id=%s failures=%d", payload["id"], failed_writes, exc_info=True)
            return False


async def flush_usage() -> None:
    await replay_usage()
    loop = asyncio.get_running_loop()
    tasks = [task for task in _pending if task.get_loop() is loop]
    if tasks:
        _, unfinished = await asyncio.wait(tasks, timeout=5)
        if unfinished:
            logger.warning("Shutdown with %d pending usage records", len(unfinished))


def record_llm_usage(
    config: Any,
    usage: Any,
    *,
    agent_type: Optional[str] = None,
    estimated: bool = False,
) -> Optional[str]:
    """记录一次 LLM 调用的 token 用量（非阻塞）。"""
    try:
        tokens = _normalize_usage(usage)
    except Exception:  # noqa: BLE001
        tokens = _normalize_usage(None)
        usage = None

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    # 延迟导入，避免 llm.service <- agent.core 的循环依赖
    from app.services.agent.core.context import get_current_agent, get_task_id, get_user_id

    source = "estimated" if estimated else "reported"
    if usage is None or (isinstance(usage, dict) and not any(
        usage.get(key) is not None for key in ("prompt_tokens", "completion_tokens", "total_tokens")
    )):
        source = "missing"
    payload = {
        "id": str(uuid.uuid4()),
        "created_at": datetime.now(timezone.utc),
        "user_id": get_user_id() or None,
        "task_id": get_task_id() or None,
        "agent_name": (get_current_agent() or agent_type or None),
        "provider": _provider_name(config),
        "model": getattr(config, "model", None),
        "prompt_tokens": tokens["prompt"],
        "completion_tokens": tokens["completion"],
        "total_tokens": tokens["total"],
        "source": source,
    }
    now = payload["created_at"]
    payload.update(request_status="completed", started_at=now, finished_at=now, raw_usage=_raw(usage))
    task = loop.create_task(_save(payload))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return payload["id"]


def _raw(usage):
    if usage is None:
        return None
    if isinstance(usage, dict):
        return dict(usage)
    raw = getattr(usage, "raw_usage", None)
    if isinstance(raw, dict):
        return raw
    if hasattr(usage, "model_dump"):
        return usage.model_dump(mode="json")
    return {key: getattr(usage, key, None) for key in ("prompt_tokens", "completion_tokens", "total_tokens")}


def _outbox():
    return Path(os.environ.get("USAGE_OUTBOX_DIR", "/app/uploads/llm_usage_outbox"))


def _journal(payload):
    directory = _outbox()
    directory.mkdir(parents=True, exist_ok=True)
    state = "final" if payload.get("finished_at") else "pending"
    target = directory / (payload["id"] + "." + state + ".json")
    temporary = directory / (target.name + "." + str(uuid.uuid4()) + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, default=lambda value: value.isoformat())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)
    if hasattr(os, "O_DIRECTORY"):
        descriptor = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return target


async def _save(payload):
    path = None
    try:
        path = await asyncio.to_thread(_journal, payload)
    except Exception:
        logger.warning("Usage outbox write failed id=%s", payload["id"], exc_info=True)
    success = await _persist(payload)
    if success and path:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Usage outbox cleanup failed id=%s", payload["id"])
    if not success and path is None:
        # Before a provider request starts, inability to record it must be visible.
        raise RuntimeError("Token accounting storage is unavailable")
    return success


async def replay_usage():
    directory = _outbox()
    if not directory.exists():
        return
    for path in directory.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            for key in ("created_at", "started_at", "finished_at"):
                if payload.get(key):
                    payload[key] = datetime.fromisoformat(payload[key])
            if await _persist(payload):
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except Exception:
            logger.warning("Cannot replay usage file %s", path.name, exc_info=True)


async def start_usage(config, *, task_id=None, user_id=None, agent_type=None):
    from app.services.agent.core.context import get_current_agent, get_task_id, get_user_id

    global _last_replay
    if time.monotonic() - _last_replay > 30:
        _last_replay = time.monotonic()
        await replay_usage()
    now = datetime.now(timezone.utc)
    payload = {
        "id": str(uuid.uuid4()), "created_at": now, "started_at": now, "finished_at": None,
        "user_id": user_id if user_id is not None else (get_user_id() or None),
        "task_id": (task_id if task_id is not None else get_task_id()) or None,
        "agent_name": agent_type or get_current_agent() or None,
        "provider": _provider_name(config), "model": config.model,
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        "source": "pending", "request_status": "in_flight", "raw_usage": None,
    }
    from app.services.collaboration.context import current_scope
    collaboration = current_scope.get()
    if collaboration is not None:
        payload["raw_usage"] = {"collaboration": {"run_id": collaboration.run_id, "agent_id": collaboration.agent_id}}
    await _save(payload)
    return payload


async def finish_usage(payload, usage, *, status, estimated=False):
    raw = _raw(usage)
    try:
        tokens = _normalize_usage(usage)
    except (ValueError, TypeError, OverflowError):
        raw = None
        tokens = _normalize_usage(None)
    known = raw is not None and any(raw.get(key) is not None for key in (
        "prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
        "promptTokenCount", "totalTokenCount",
    ))
    collaboration = (payload.get("raw_usage") or {}).get("collaboration")
    if collaboration:
        raw = {**(raw or {}), "collaboration": collaboration}
    now = datetime.now(timezone.utc)
    payload.update(
        created_at=now, finished_at=now, request_status=status, raw_usage=raw,
        source=("estimated" if estimated else "reported") if known else "missing",
        prompt_tokens=tokens["prompt"], completion_tokens=tokens["completion"], total_tokens=tokens["total"],
    )
    try:
        await _save(payload)
    except Exception:
        # Preserve the model outcome. The previously persisted in-flight row remains visible.
        logger.error("Cannot finalize usage id=%s", payload["id"], exc_info=True)
