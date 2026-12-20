from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, func, cast, String, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.db.session import get_db
from app.models.agent_task import AgentTask, AgentTaskStatus
from app.models.collaboration import BlackboardEntry, BlackboardRevision, CollaborationRun, KnowledgeCase, KnowledgeCaseRevision
from app.models.user import User
from app.services.collaboration.store import CollaborationStore, Conflict, dump, redact

router = APIRouter()


async def owned_task(db, task_id, user):
    task = await db.get(AgentTask, task_id)
    if task is None or task.created_by != user.id:
        raise HTTPException(404, "Audit task not found")
    return task


async def owned_run(db, task_id, user):
    await owned_task(db, task_id, user)
    return (await db.execute(select(CollaborationRun).where(CollaborationRun.task_id == task_id))).scalar_one_or_none()


@router.get("/tasks/{task_id}")
async def snapshot(task_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(deps.get_current_user)):
    task = await owned_task(db, task_id, user)
    run = await owned_run(db, task_id, user)
    if run is None:
        return {"enabled": task.agent_config.get("execution_mode") == "collaborative" if task.agent_config else False,
                "pending": task.status == "pending", "run": None, "agents": [], "entries": [], "relations": [], "commands": []}
    data = await CollaborationStore().snapshot(run.id, summary=True)
    # The parent task records cancellation even if its worker died before it
    # could publish a final collaboration event. Allow explicit task recovery.
    if task.status == AgentTaskStatus.CANCELLED and data["run"]["status"] == "cancelling":
        data["run"]["status"] = "cancelled"
    from app.models.llm_usage import LLMUsageRecord
    instance_id = LLMUsageRecord.raw_usage["collaboration"]["agent_id"].as_string()
    usage = (await db.execute(select(instance_id, LLMUsageRecord.source, func.sum(LLMUsageRecord.total_tokens), func.count())
        .where(LLMUsageRecord.task_id == task_id).group_by(instance_id, LLMUsageRecord.source))).all()
    data["usage"] = [{"agent_id": row[0], "source": row[1], "tokens": int(row[2] or 0), "requests": row[3]} for row in usage]
    # Graph payloads are summaries. Full evidence is fetched only on selection.
    for entry in data["entries"]:
        entry["content"] = entry["content"][:700]
    for agent in data["agents"]:
        agent["work"] = {k:v for k,v in agent["work"].items() if k != "result"}
    return {"enabled": True, **data}


@router.get("/tasks/{task_id}/history")
async def history(task_id: str, sequence: int = Query(ge=0), db: AsyncSession = Depends(get_db),
                  user: User = Depends(deps.get_current_user)):
    run = await owned_run(db, task_id, user)
    if not run:
        raise HTTPException(404, "Collaboration not found")
    data = await CollaborationStore().history(run.id, min(sequence, run.revision))
    return {"enabled":True, **data}


@router.get("/tasks/{task_id}/entries/{entry_id}")
async def entry_detail(task_id: str, entry_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(deps.get_current_user)):
    run = await owned_run(db, task_id, user)
    entry = await db.get(BlackboardEntry, entry_id)
    if not run or not entry or entry.run_id != run.id:
        raise HTTPException(404, "Blackboard entry not found")
    revisions = (await db.execute(select(BlackboardRevision).where(BlackboardRevision.entry_id == entry.id)
                                  .order_by(BlackboardRevision.version))).scalars()
    return {"entry": dump(entry), "revisions": [dump(row) for row in revisions]}


class CommandInput(BaseModel):
    kind: Literal["guide", "pause", "resume", "cancel"]
    request_id: str = Field(min_length=1, max_length=80)
    content: str = Field(default="", max_length=8000)
    target_id: str | None = None
    target_entry_id: str | None = None


@router.post("/tasks/{task_id}/commands", status_code=202)
async def command(task_id: str, payload: CommandInput, db: AsyncSession = Depends(get_db), user: User = Depends(deps.get_current_user)):
    run = await owned_run(db, task_id, user)
    if not run:
        raise HTTPException(409, "This task has not started collaborative execution")
    try:
        result = await CollaborationStore().command(run.id, user.id, **payload.model_dump())
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if payload.kind == "cancel" and not payload.target_id and not payload.target_entry_id:
        task = await db.get(AgentTask, task_id, populate_existing=True)
        task.status = AgentTaskStatus.CANCELLED
        task.completed_at = datetime.now(timezone.utc)
        await db.commit()
    return result


@router.get("/tasks/{task_id}/events")
async def stream(task_id: str, request: Request, after: int = Query(0, ge=0),
                 db: AsyncSession = Depends(get_db), user: User = Depends(deps.get_current_user)):
    run = await owned_run(db, task_id, user)
    if not run:
        raise HTTPException(409, "Collaboration has not started")
    run_id = run.id
    # Close the request transaction before holding a long-lived stream.
    await db.rollback()

    async def events():
        cursor = after
        store = CollaborationStore()
        while not await request.is_disconnected():
            rows = await store.events(run_id, cursor)
            if rows:
                for row in rows:
                    cursor = row["sequence"]
                    yield f"id: {cursor}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
            else:
                yield ": heartbeat\n\n"
                await asyncio.sleep(1)
    return StreamingResponse(events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class CaseInput(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=1, max_length=150000)
    status: Literal["draft", "published", "withdrawn"] = "draft"
    source_url: str = Field(default="", max_length=2000)
    cve: str = Field(default="", max_length=64)
    cwe: str = Field(default="", max_length=64)
    language: str = Field(default="", max_length=64)
    framework: str = Field(default="", max_length=100)
    affected_version: str = Field(default="", max_length=160)
    fixed_version: str = Field(default="", max_length=160)
    root_cause: str = Field(default="", max_length=12000)
    false_positive_conditions: str = Field(default="", max_length=12000)
    expected_version: int | None = None

    @field_validator("title", "content")
    @classmethod
    def non_blank(cls, value):
        if not value.strip():
            raise ValueError("This field cannot be blank")
        return value.strip()


@router.get("/knowledge")
async def list_cases(q: str = Query("", max_length=200), skip: int = Query(0,ge=0),
                     limit: int = Query(50,ge=1,le=100), db: AsyncSession = Depends(get_db),
                     user: User = Depends(deps.get_current_user)):
    query = select(KnowledgeCase).where(KnowledgeCase.owner_id == user.id)
    for term in set(re.findall(r"[\w-]+", q.casefold())):
        pattern = "%"+term.replace("\\","\\\\").replace("%","\\%").replace("_","\\_")+"%"
        query = query.where(or_(KnowledgeCase.title.ilike(pattern,escape="\\"),
            KnowledgeCase.content.ilike(pattern,escape="\\"),cast(KnowledgeCase.attributes,String).ilike(pattern,escape="\\"),
            *(KnowledgeCase.attributes[key].as_string().ilike(pattern,escape="\\")
              for key in ("root_cause","false_positive_conditions","framework","language"))))
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await db.execute(query.order_by(KnowledgeCase.updated_at.desc(),KnowledgeCase.id).offset(skip).limit(limit))).scalars()
    return {"items":[dump(row) for row in rows], "total":total, "skip":skip, "limit":limit}


@router.post("/knowledge", status_code=201)
async def create_case(payload: CaseInput, db: AsyncSession = Depends(get_db), user: User = Depends(deps.get_current_user)):
    content = redact(payload.content)
    digest = hashlib.sha256(content.encode()).hexdigest()
    existing = (await db.execute(select(KnowledgeCase).where(KnowledgeCase.owner_id == user.id,
                                    KnowledgeCase.content_hash == digest))).scalar_one_or_none()
    if existing:
        raise HTTPException(409, "This case content has already been imported")
    row = KnowledgeCase(owner_id=user.id, title=redact(payload.title.strip()), content=content, content_hash=digest,
        status=payload.status, attributes={key:redact(value) for key,value in payload.model_dump(exclude={"title", "content", "status", "expected_version"}).items()})
    db.add(row)
    try:
        await db.flush()
        db.add(KnowledgeCaseRevision(case_id=row.id, version=row.version, snapshot=dump(row)))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, "This case content has already been imported") from exc
    await db.refresh(row)
    return dump(row)


@router.put("/knowledge/{case_id}")
async def update_case(case_id: str, payload: CaseInput, db: AsyncSession = Depends(get_db), user: User = Depends(deps.get_current_user)):
    row = (await db.execute(select(KnowledgeCase).where(KnowledgeCase.id == case_id,
        KnowledgeCase.owner_id == user.id).with_for_update())).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "Knowledge case not found")
    if payload.expected_version != row.version:
        raise HTTPException(409, "Case version changed. Reload before editing.")
    row.title, row.content, row.status = redact(payload.title.strip()), redact(payload.content), payload.status
    row.version += 1
    row.content_hash = hashlib.sha256(row.content.encode()).hexdigest()
    row.attributes = {key:redact(value) for key,value in payload.model_dump(exclude={"title", "content", "status", "expected_version"}).items()}
    try:
        await db.flush()
        db.add(KnowledgeCaseRevision(case_id=row.id, version=row.version, snapshot=dump(row)))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, "This case content has already been imported") from exc
    await db.refresh(row)
    return dump(row)


@router.get("/knowledge/{case_id}/history")
async def case_history(case_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(deps.get_current_user)):
    row = await db.get(KnowledgeCase, case_id)
    if not row or row.owner_id != user.id:
        raise HTTPException(404, "Knowledge case not found")
    revisions = (await db.execute(select(KnowledgeCaseRevision).where(KnowledgeCaseRevision.case_id == case_id)
                    .order_by(KnowledgeCaseRevision.version))).scalars()
    return {"items":[dump(item) for item in revisions]}
