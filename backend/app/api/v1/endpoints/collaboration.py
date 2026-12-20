from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, BackgroundTasks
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
    if run is None and not (task.agent_config or {}).get("execution_mode") == "collaborative":
        from app.services.collaboration.legacy import snapshot as legacy_snapshot
        return await legacy_snapshot(db,task)
    if run is None:
        return {"enabled":True,"pending":True,"run":None,"agents":[],"entries":[],"relations":[],"commands":[]}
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
    if run is None:
        from app.services.collaboration.legacy import detail
        task=await owned_task(db,task_id,user)
        record=await detail(db,task,entry_id)
        if record:return {"entry":record,"revisions":[]}
        raise HTTPException(404,"Historical record not found")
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

class FollowupInput(BaseModel):
    content: str = Field(min_length=1,max_length=8000)
    request_id: str = Field(min_length=1,max_length=80)
    context_entry_id: str | None = None


@router.post("/tasks/{task_id}/followup",status_code=202)
async def followup(task_id: str,payload: FollowupInput,background: BackgroundTasks,
                   db: AsyncSession=Depends(get_db),user: User=Depends(deps.get_current_user)):
    from uuid import uuid4
    import copy
    from app.api.v1.endpoints.agent_tasks import _schedule_agent_task
    parent=await owned_task(db,task_id,user)
    await db.execute(select(AgentTask.id).where(AgentTask.id==parent.id).with_for_update())
    prior=await db.scalar(select(AgentTask).where(AgentTask.created_by==user.id,
        AgentTask.agent_config["collaboration_parent_task_id"].as_string()==parent.id,
        AgentTask.agent_config["followup_request_id"].as_string()==payload.request_id))
    if prior:return {"task_id":prior.id,"parent_task_id":parent.id,"status":prior.status}
    content=payload.content.strip()
    if not content:raise HTTPException(400,"引导内容不能为空")
    if payload.context_entry_id:
        from app.services.collaboration.legacy import detail
        record=await detail(db,parent,payload.context_entry_id)
        if record is None:
            run=await owned_run(db,parent.id,user)
            candidate=await db.get(BlackboardEntry,payload.context_entry_id)
            if run and candidate and candidate.run_id==run.id:record=dump(candidate)
        if record is None:raise HTTPException(404,"Historical record not found")
        content+="\n历史记录仅供参考，请重新读取代码核对："+record["title"]+"\n"+record["content"][:4000]
    scope=copy.deepcopy(parent.audit_scope or {})
    scope.pop("one_click_cve",None)
    scope["user_instructions"]=str(scope.get("user_instructions") or "")+"\n操作者追加的只读审查要求：\n"+content
    task=AgentTask(id=str(uuid4()),project_id=parent.project_id,created_by=user.id,
        name=(parent.name or "审计")[:240]+" · 只读后续审查",version_label=parent.version_label,
        branch_name=parent.branch_name,version_tag=parent.version_tag,commit_sha=parent.commit_sha,
        repository_url_snapshot=parent.repository_url_snapshot,target_files=copy.deepcopy(parent.target_files),
        exclude_patterns=copy.deepcopy(parent.exclude_patterns),max_iterations=parent.max_iterations,
        timeout_seconds=parent.timeout_seconds,verification_level="analysis_only",audit_scope=scope,
        status=AgentTaskStatus.PENDING,agent_config={"execution_mode":"collaborative","finding_runtime_stack":"runtime",
            "collaboration_concurrency":3,"collaboration_parent_task_id":parent.id,"followup_request_id":payload.request_id})
    db.add(task);await db.commit()
    try:
        await _schedule_agent_task(background,task.id,attempt=str(uuid4()),unlimited=task.timeout_seconds==0)
    except Exception as exc:
        task.status=AgentTaskStatus.FAILED;task.error_message="后续只读审查入队失败"
        await db.commit()
        raise HTTPException(503,"后续审查入队失败，原任务保留") from exc
    return {"task_id":task.id,"parent_task_id":parent.id,"status":task.status}
