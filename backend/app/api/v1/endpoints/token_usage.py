"""Token 用量统计接口

- /overview: 今日、近 N 天、累计用量 + 每日趋势 + 按模型分布
- /tasks: 按任务聚合的用量列表
- /tasks/{task_id}: 单个任务的用量明细（按 Agent / 模型）
"""

from __future__ import annotations

import os
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.orm import load_only
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.db.session import get_db
from app.models.agent_task import AgentTask
from app.models.llm_usage import LLMUsageRecord

router = APIRouter()

# 统计口径时区：默认按北京时间切分自然日
USAGE_TIMEZONE = os.getenv("USAGE_TIMEZONE", "Asia/Shanghai")


R = LLMUsageRecord
ZONE = ZoneInfo(USAGE_TIMEZONE)


def _window(days: int):
    today = datetime.now(ZONE).date()
    first = today - timedelta(days=days - 1)

    def midnight(day):
        return datetime.combine(day, time.min, tzinfo=ZONE).astimezone(timezone.utc)

    return first, today, and_(R.created_at >= midnight(first), R.created_at < midnight(today + timedelta(days=1)))


def _owned(user_id):
    # Old records may only carry a task id. Never infer ownership from a missing task.
    return or_(R.user_id == user_id, and_(
        R.user_id.is_(None),
        R.task_id.in_(select(AgentTask.id).where(AgentTask.created_by == user_id).correlate(None)),
    ))


def _metrics():
    return (
        func.sum(R.prompt_tokens).label("prompt"),
        func.sum(R.completion_tokens).label("completion"),
        func.sum(R.total_tokens).label("total"),
        func.count().label("calls"),
        func.sum(R.total_tokens).filter(R.source == "reported").label("reported"),
        func.sum(R.total_tokens).filter(R.source == "estimated").label("estimated"),
        func.count().filter(R.source == "missing").label("missing"),
        func.count().filter(R.source == "pending").label("pending"),
        func.count().filter(R.request_status.in_(["error", "cancelled", "interrupted"])).label("failed"),
        func.sum(R.total_tokens).filter(R.task_id.is_(None)).label("unassigned"),
        func.count().filter(or_(R.source.in_(["missing", "pending"]), and_(
            R.total_tokens > 0, R.prompt_tokens == 0, R.completion_tokens == 0
        ))).label("unknown_split"),
    )


def _sums_stmt(*conditions):
    return select(*_metrics()).select_from(R).where(*conditions)


def _pack(row=None):
    keys = ("prompt", "completion", "total", "calls", "reported", "estimated", "missing",
            "unassigned", "unknown_split", "pending", "failed")
    data = {key: int(getattr(row, key, 0) or 0) for key in keys}
    data["historical"] = data["total"] - data["reported"] - data["estimated"]
    return data


@router.get("/overview")
async def get_usage_overview(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(deps.get_current_user),
) -> Dict[str, Any]:
    start_date, today, window = _window(days)
    owned = _owned(current_user.id)
    date_expr = func.date(func.timezone(USAGE_TIMEZONE, R.created_at)).label("day")
    all_time = _pack((await db.execute(_sums_stmt(owned))).one())
    daily_rows = (await db.execute(
        select(date_expr, *_metrics()).where(owned, window).group_by(date_expr)
    )).all()
    by_day = {row.day: _pack(row) for row in daily_rows}
    daily = []
    totals = _pack()
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        bucket = by_day.get(day, _pack())
        daily.append({"date": day.isoformat(), **bucket})
        for key in totals:
            totals[key] += bucket[key]

    # 按模型分布（近 N 天）
    model_rows = (
        await db.execute(
            select(
                LLMUsageRecord.provider,
                LLMUsageRecord.model,
                func.coalesce(func.sum(LLMUsageRecord.total_tokens), 0),
                func.count(),
            )
            .where(owned, window)
            .group_by(LLMUsageRecord.provider, LLMUsageRecord.model)
            .order_by(desc(func.sum(LLMUsageRecord.total_tokens)))
        )
    ).all()

    return {
        "timezone": USAGE_TIMEZONE,
        "today": by_day.get(today, _pack()),
        "range": {"days": days, **totals},
        "all_time": all_time,
        "daily": daily,
        "by_model": [
            {
                "provider": row[0] or "unknown",
                "model": row[1] or "unknown",
                "total": int(row[2] or 0),
                "calls": int(row[3] or 0),
            }
            for row in model_rows
        ],
    }


@router.get("/tasks")
async def list_task_usage(
    days: Optional[int] = Query(None, ge=1, le=365),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(deps.get_current_user),
) -> Dict[str, Any]:
    owned = _owned(current_user.id)
    filters = [owned, R.task_id.isnot(None)]
    if days:
        filters.append(_window(days)[2])
    agg = (
        select(R.task_id, *_metrics())
        .where(*filters)
        .group_by(R.task_id)
        .subquery()
    )
    # Count and page over the same grouped rows, with deterministic tie breaking.
    base = (
        select(AgentTask, agg, func.count().over().label("row_count"))
        .options(load_only(AgentTask.id, AgentTask.name, AgentTask.status, AgentTask.project_id,
                           AgentTask.created_at, AgentTask.completed_at))
        .join(agg, agg.c.task_id == AgentTask.id)
        .where(AgentTask.created_by == current_user.id)
    )
    rows = (await db.execute(
        base.order_by(desc(agg.c.total), AgentTask.id).offset((page - 1) * page_size).limit(page_size)
    )).all()
    total = rows[0].row_count if rows else 0
    if not rows and page > 1:
        total = await db.scalar(
            select(func.count()).select_from(agg).join(AgentTask, agg.c.task_id == AgentTask.id)
            .where(AgentTask.created_by == current_user.id)
        )
    lifetime = {}
    if days and rows:
        lifetime = dict((await db.execute(
            select(R.task_id, func.sum(R.total_tokens))
            .where(owned, R.task_id.in_([row.task_id for row in rows]))
            .group_by(R.task_id)
        )).all())

    items = []
    for row in rows:
        task = row[0]
        items.append(
            {
                "task_id": task.id,
                "name": task.name or f"任务 {str(task.id)[:8]}",
                "status": task.status,
                "project_id": task.project_id,
                "created_at": task.created_at.isoformat() if task.created_at else None,
                "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                **_pack(row),
                "lifetime_tokens": int(lifetime.get(task.id, row.total)),
                "prompt_tokens": int(row.prompt or 0),
                "completion_tokens": int(row.completion or 0),
                "total_tokens": int(row.total or 0),
                "calls": int(row.calls or 0),
            }
        )

    return {"items": items, "total": int(total or 0), "page": page, "page_size": page_size}


@router.get("/tasks/{task_id}")
async def get_task_usage(
    task_id: str,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(deps.get_current_user),
) -> Dict[str, Any]:
    task = await db.get(AgentTask, task_id)
    if not task or task.created_by != current_user.id:
        raise HTTPException(status_code=404, detail="任务不存在")

    agent_rows = (
        await db.execute(
            select(
                LLMUsageRecord.agent_name,
                func.coalesce(func.sum(LLMUsageRecord.total_tokens), 0),
                func.count(),
            )
            .where(_owned(current_user.id), R.task_id == task_id)
            .group_by(LLMUsageRecord.agent_name)
            .order_by(desc(func.sum(LLMUsageRecord.total_tokens)))
        )
    ).all()

    model_rows = (
        await db.execute(
            select(
                LLMUsageRecord.provider,
                LLMUsageRecord.model,
                func.coalesce(func.sum(LLMUsageRecord.total_tokens), 0),
                func.count(),
            )
            .where(_owned(current_user.id), R.task_id == task_id)
            .group_by(LLMUsageRecord.provider, LLMUsageRecord.model)
            .order_by(desc(func.sum(LLMUsageRecord.total_tokens)))
        )
    ).all()

    total_row = (
        await db.execute(_sums_stmt(_owned(current_user.id), R.task_id == task_id))
    ).one()

    return {
        **_pack(total_row),
        "task_id": task_id,
        "name": task.name,
        "status": task.status,
        "prompt_tokens": int(total_row[0] or 0),
        "completion_tokens": int(total_row[1] or 0),
        "total_tokens": int(total_row[2] or 0),
        "calls": int(total_row[3] or 0),
        "by_agent": [
            {"agent_name": row[0] or "unknown", "total": int(row[1] or 0), "calls": int(row[2] or 0)}
            for row in agent_rows
        ],
        "by_model": [
            {
                "provider": row[0] or "unknown",
                "model": row[1] or "unknown",
                "total": int(row[2] or 0),
                "calls": int(row[3] or 0),
            }
            for row in model_rows
        ],
    }



@router.get("/records")
async def list_usage_records(
    task_id: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(deps.get_current_user),
):
    conditions = [_owned(current_user.id)]
    if task_id:
        task = await db.get(AgentTask, task_id)
        if not task or task.created_by != current_user.id:
            raise HTTPException(status_code=404, detail="任务不存在")
        conditions.append(R.task_id == task_id)
    total = await db.scalar(select(func.count()).select_from(R).where(*conditions))
    rows = (await db.execute(
        select(R).where(*conditions).order_by(desc(R.created_at), R.id)
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars()
    return {
        "total": total, "page": page, "page_size": page_size,
        "items": [{
            "id": row.id, "task_id": row.task_id, "agent_name": row.agent_name,
            "provider": row.provider, "model": row.model, "source": row.source,
            "request_status": row.request_status, "prompt_tokens": row.prompt_tokens,
            "completion_tokens": row.completion_tokens, "total_tokens": row.total_tokens,
            "started_at": row.started_at, "finished_at": row.finished_at,
            "created_at": row.created_at, "raw_usage": row.raw_usage,
        } for row in rows],
    }
