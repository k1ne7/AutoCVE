from __future__ import annotations

import hashlib
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select, text, or_, func

from app.db.session import AsyncSessionLocal
from app.models.collaboration import (
    AuditRelation, BlackboardEntry, BlackboardRevision, CollaborationAgent,
    CollaborationCommand, CollaborationEvent, CollaborationRun,
)

TERMINAL = {"completed", "failed", "cancelled", "blocked"}
ENTRY_KINDS = {"goal", "work_item", "hypothesis", "fact", "evidence", "candidate", "progress", "conclusion", "instruction", "knowledge"}
ENTRY_STATES = {"open", "running", "completed", "confirmed", "rejected", "blocked", "superseded", "review_required"}
RELATIONS = {"derived", "depends_on", "assigned", "produced", "supports", "refutes", "verifies", "supersedes"}


def now():
    return datetime.now(timezone.utc)


def redact(value):
    text = str(value or "")
    text = re.sub(r"\b(?:github_pat_[A-Za-z0-9_]+|gh[pousr]_[A-Za-z0-9]+|sk-[A-Za-z0-9_-]{12,})", "[REDACTED]", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)\S+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)((?:api[_-]?key|password|secret|access_token)\s*[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+", r"\1[REDACTED]", text)
    return text


def scrub(value):
    if isinstance(value, dict): return {key:scrub(item) for key,item in value.items()}
    if isinstance(value, list): return [scrub(item) for item in value]
    return redact(value) if isinstance(value,str) else value



def dump(row):
    result = {}
    for column in row.__table__.columns:
        value = getattr(row, column.name)
        if column.name == "owner_token":
            continue
        result[column.name] = value.isoformat() if isinstance(value, datetime) else value
    return result


class Conflict(ValueError):
    pass


class CollaborationStore:
    def __init__(self, session_factory=AsyncSessionLocal):
        self.sessions = session_factory

    @asynccontextmanager
    async def transaction(self, run_id):
        async with self.sessions() as db:
            async with db.begin():
                if db.bind.dialect.name == "sqlite":
                    await db.execute(text("BEGIN IMMEDIATE"))
                run = (await db.execute(select(CollaborationRun).where(CollaborationRun.id == run_id).with_for_update())).scalar_one()
                yield db, run

    async def emit(self, db, run, kind, entity_id=None, payload=None):
        run.revision += 1
        event = CollaborationEvent(run_id=run.id, sequence=run.revision, kind=kind,
                                   entity_id=entity_id, payload=payload or {})
        db.add(event)
        await db.flush()
        return event

    async def open_run(self, task_id, settings_snapshot):
        async with self.sessions() as db:
            async with db.begin():
                # Parent task is the stable lock, including first-run creation.
                from app.models.agent_task import AgentTask
                await db.execute(select(AgentTask.id).where(AgentTask.id == task_id).with_for_update())
                run = (await db.execute(select(CollaborationRun).where(CollaborationRun.task_id == task_id))).scalar_one_or_none()
                if run is None:
                    run = CollaborationRun(id=str(uuid4()), task_id=task_id, settings_snapshot=settings_snapshot)
                    db.add(run)
                    await db.flush()
                    await self.emit(db, run, "run.created", run.id, {"status": "running"})
                if run.status in {"needs_review", "cancelled", "cancelling"}:
                    # A new task attempt retains knowledge/guidance, but past control
                    # commands must not immediately cancel the resumed executor.
                    run.settings_snapshot = {**run.settings_snapshot, "control_after": run.revision}
                    run.status = "running"
                    await self.emit(db, run, "run.resumed", run.id, {"status":"running", "settings_snapshot":run.settings_snapshot})
                return dump(run)

    async def get_agent(self, agent_id):
        async with self.sessions() as db:
            row = await db.get(CollaborationAgent, agent_id)
            return dump(row) if row else None

    async def create_agent(self, run_id, role, name, work, stable_key):
        async with self.transaction(run_id) as (db, run):
            existing = (await db.execute(select(BlackboardEntry).where(
                BlackboardEntry.run_id == run_id, BlackboardEntry.stable_key == stable_key))).scalar_one_or_none()
            if existing:
                agent = await db.get(CollaborationAgent, existing.agent_id)
                if agent:
                    return dump(agent)
            agent = CollaborationAgent(id=str(uuid4()), run_id=run_id, role=role, name=name, work=work)
            db.add(agent)
            await db.flush()
            entry = BlackboardEntry(id=str(uuid4()), run_id=run_id, agent_id=agent.id,
                stable_key=stable_key, kind="work_item", title=name, content=work.get("objective", ""),
                attributes={"role": role, "checks": work.get("checks", [])}, status="open")
            db.add(entry)
            await db.flush()
            db.add(BlackboardRevision(entry_id=entry.id, version=1, snapshot=dump(entry)))
            await self._relation(db, run_id, run_id, entry.id, "derived")
            await self._relation(db, run_id, entry.id, agent.id, "assigned")
            await self.emit(db, run, "agent.created", agent.id, {"agent": dump(agent), "work_item": dump(entry)})
            return dump(agent)

    async def claim(self, run_id, agent_id, *, recover=False):
        async with self.transaction(run_id) as (db, run):
            agent = await db.get(CollaborationAgent, agent_id)
            if not agent or agent.run_id != run_id:
                raise ValueError("Unknown agent")
            if agent.status == "completed":
                return None
            heartbeat = agent.heartbeat_at
            if heartbeat and heartbeat.tzinfo is None:
                heartbeat = heartbeat.replace(tzinfo=timezone.utc)
            if agent.status not in TERMINAL and agent.owner_token and heartbeat and (now() - heartbeat).total_seconds() < 120:
                raise Conflict("This agent is already executing")
            if run.status == "cancelled":
                raise Conflict("Audit has been cancelled")
            agent.generation += 1
            agent.owner_token = str(uuid4())
            agent.heartbeat_at = now()
            agent.status = "running"
            await self.emit(db, run, "agent.claimed", agent.id, {"generation": agent.generation})
            return agent.owner_token

    async def owned(self, db, run_id, agent_id, token):
        agent = await db.get(CollaborationAgent, agent_id)
        if not agent or agent.run_id != run_id or agent.owner_token != token:
            raise Conflict("Agent execution lease has changed")
        return agent

    async def heartbeat(self, run_id, agent_id, token):
        async with self.transaction(run_id) as (db, run):
            agent = await self.owned(db, run_id, agent_id, token)
            agent.heartbeat_at = now()

    async def complete_work(self, run_id, agent_id, token, checks, remaining_gaps):
        async with self.transaction(run_id) as (db, run):
            agent = await self.owned(db, run_id, agent_id, token)
            expected = list(agent.work.get("checks") or [])
            if sorted(item["id"] for item in checks) != [str(i) for i in range(len(expected))]:
                raise ValueError("Submit exactly one disposition for every assigned check ID")
            for item in checks:
                if not item.get("reason", "").strip():
                    raise ValueError("Every disposition requires an explanation")
                if item["status"] != "blocked" and not item["evidence_refs"]:
                    raise ValueError("Completed or excluded checks require actual source inspection evidence")
                for ref in item["evidence_refs"]:
                    entry = await db.get(BlackboardEntry, ref)
                    if not entry or entry.run_id != run_id or entry.kind != "evidence" or entry.status != "completed":
                        raise ValueError("Check evidence must reference successful tool execution in this audit")
                    if entry.attributes.get("tool_name") not in {"Read", "read_file", "read_many_files", "Grep", "search_code"}:
                        raise ValueError("Completion tools and model conclusions are not source inspection evidence")
            review = {"checks": checks, "remaining_gaps": remaining_gaps,
                      "ready": not remaining_gaps and all(item["status"] != "blocked" for item in checks)}
            agent.work = {**agent.work, "review": review}
            await self.emit(db, run, "work.reviewed", agent.id, {"review": review})
            return review

    async def finalization_gate(self, run_id, agent_id, token):
        async with self.transaction(run_id) as (db, run):
            agent = await self.owned(db, run_id, agent_id, token)
            review = agent.work.get("review") or {}
            rows = (await db.execute(select(BlackboardEntry).where(BlackboardEntry.agent_id == agent_id,
                BlackboardEntry.kind.in_(["hypothesis", "candidate"]),
                BlackboardEntry.status.in_(["open", "running", "blocked"])))).scalars()
            unresolved = [item.id for item in rows if item.attributes.get("priority") == "high"]
            return {"allowed": bool(review.get("ready")) and not unresolved, "review": review,
                    "unresolved_high_priority": unresolved}

    async def recent_entries(self, run_id, kinds=None, limit=30, search=""):
        async with self.sessions() as db:
            query = select(BlackboardEntry).where(BlackboardEntry.run_id == run_id)
            if kinds: query = query.where(BlackboardEntry.kind.in_(kinds))
            if search:
                pattern = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                query = query.where(or_(BlackboardEntry.id.ilike(pattern, escape="\\"),
                    BlackboardEntry.title.ilike(pattern, escape="\\"), BlackboardEntry.content.ilike(pattern, escape="\\")))
            rows = (await db.execute(query.order_by(BlackboardEntry.updated_at.desc(), BlackboardEntry.id).limit(limit))).scalars()
            return [dump(row) for row in rows]

    async def control_status(self, run_id, agent_id):
        async with self.sessions() as db:
            rows = (await db.execute(select(CollaborationCommand).where(CollaborationCommand.run_id == run_id)
                .order_by(CollaborationCommand.sequence))).scalars()
            run = await db.get(CollaborationRun, run_id)
            after = int(run.settings_snapshot.get("control_after", 0))
            return {"cancelled": run.status == "cancelled" or any(item.sequence > after and item.kind == "cancel" and item.target_id in (None, agent_id) for item in rows)}

    async def agent_state(self, run_id, agent_id, token, status, summary="", session_id=None, result=None):
        async with self.transaction(run_id) as (db, run):
            agent = await self.owned(db, run_id, agent_id, token)
            agent.status = status
            agent.summary = redact(summary)[:12000]
            agent.heartbeat_at = now()
            if session_id:
                agent.session_id = session_id
            if result is not None:
                agent.work = {**agent.work, "result": result}
            items = (await db.execute(select(BlackboardEntry).where(
                BlackboardEntry.agent_id == agent_id, BlackboardEntry.kind == "work_item"))).scalars()
            for item in items:
                desired = status if status in ENTRY_STATES else "open" if status == "queued" else "blocked" if status in {"failed", "cancelled"} else "running"
                if item.status != desired:
                    item.status = desired
                    item.version += 1
                    await db.flush()
                    db.add(BlackboardRevision(entry_id=item.id, version=item.version, snapshot=dump(item)))
                    await self.emit(db, run, "blackboard.updated", item.id, {"entry":dump(item)})
            await self.emit(db, run, "agent.state", agent.id, {"status": status, "summary": agent.summary, "session_id": agent.session_id})

    async def publish(self, run_id, agent_id, token, *, kind, title, content="", status="open",
                      evidence_refs=None, attributes=None, entry_id=None, expected_version=None,
                      relation=None, stable_key=None):
        if kind not in ENTRY_KINDS or status not in ENTRY_STATES:
            raise ValueError("Unsupported blackboard type or status")
        refs = list(dict.fromkeys(evidence_refs or []))
        async with self.transaction(run_id) as (db, run):
            if agent_id:
                await self.owned(db, run_id, agent_id, token)
            if stable_key:
                prior = (await db.execute(select(BlackboardEntry).where(
                    BlackboardEntry.run_id == run_id, BlackboardEntry.stable_key == stable_key))).scalar_one_or_none()
                if prior:
                    return dump(prior)
            for ref in refs:
                evidence = await db.get(BlackboardEntry, ref)
                if not evidence or evidence.run_id != run_id or evidence.kind not in {"evidence", "fact", "knowledge"}:
                    raise ValueError("Evidence must reference a record in this audit")
            if kind == "fact" and not refs:
                raise ValueError("A fact requires evidence references. Publish an unsupported assertion as a hypothesis.")
            if entry_id:
                entry = await db.get(BlackboardEntry, entry_id)
                if not entry or entry.run_id != run_id or (agent_id and entry.agent_id != agent_id):
                    raise ValueError("Cannot replace another agent's blackboard entry")
                if expected_version != entry.version:
                    raise Conflict("Blackboard version changed, reload before updating")
                entry.version += 1
            else:
                entry = BlackboardEntry(id=str(uuid4()), run_id=run_id, agent_id=agent_id, stable_key=stable_key)
                db.add(entry)
            entry.kind, entry.title, entry.content, entry.status = kind, redact(title)[:500], redact(content)[:30000], status
            entry.evidence_refs = refs
            entry.attributes = attributes or {}
            await db.flush()
            db.add(BlackboardRevision(entry_id=entry.id, version=entry.version, snapshot=dump(entry)))
            for ref in refs:
                await self._relation(db, run_id, ref, entry.id, "supports")
            if relation:
                await self._relation(db, run_id, relation[0], entry.id, relation[1])
            elif agent_id:
                await self._relation(db, run_id, agent_id, entry.id, "produced")
            await self.emit(db, run, "blackboard.updated", entry.id, {"entry": dump(entry)})
            return dump(entry)

    async def _relation(self, db, run_id, source, target, kind):
        if kind not in RELATIONS or source == target:
            raise ValueError("Unsupported relationship")
        for value in (source, target):
            if value == run_id:
                continue
            entry = await db.get(BlackboardEntry, value)
            agent = None if entry else await db.get(CollaborationAgent, value)
            if not (entry or agent) or (entry or agent).run_id != run_id:
                raise ValueError("Relationships cannot cross audit boundaries")
        prior = (await db.execute(select(AuditRelation).where(AuditRelation.run_id == run_id,
            AuditRelation.source_id == source, AuditRelation.target_id == target, AuditRelation.kind == kind))).scalar_one_or_none()
        if not prior:
            relation = AuditRelation(run_id=run_id, source_id=source, target_id=target, kind=kind)
            db.add(relation)
            await db.flush()
            run = await db.get(CollaborationRun, run_id)
            await self.emit(db, run, "relation.created", target, {"relation":dump(relation)})

    async def relate(self, run_id, agent_id, token, source, target, kind):
        async with self.transaction(run_id) as (db, run):
            await self.owned(db, run_id, agent_id, token)
            await self._relation(db, run_id, source, target, kind)

    async def snapshot(self, run_id, *, summary=False):
        async with self.sessions() as db:
            run = await db.scalar(select(CollaborationRun).where(CollaborationRun.id == run_id).with_for_update(read=True))
            if not run:
                return None
            result = {"run": dump(run)}
            for key, model in [("agents", CollaborationAgent), ("entries", BlackboardEntry),
                               ("relations", AuditRelation), ("commands", CollaborationCommand)]:
                if summary and model is BlackboardEntry:
                    columns = [func.substr(column,1,700).label("content") if column.name == "content" else column
                               for column in model.__table__.columns]
                    rows = (await db.execute(select(*columns).where(model.run_id == run_id).order_by(model.created_at,model.id))).mappings()
                    result[key] = [{k:v.isoformat() if isinstance(v,datetime) else v for k,v in row.items()} for row in rows]
                else:
                    rows = (await db.execute(select(model).where(model.run_id == run_id).order_by(model.created_at, model.id))).scalars()
                    result[key] = [dump(row) for row in rows]
            return result

    async def history(self, run_id, sequence):
        async with self.sessions() as db:
            run = await db.get(CollaborationRun, run_id)
            output = {"run":{**dump(run), "status":"running", "revision":sequence},
                      "agents":{}, "entries":{}, "relations":{}, "commands":{}}
            rows = (await db.execute(select(CollaborationEvent).where(
                CollaborationEvent.run_id == run_id, CollaborationEvent.sequence <= sequence)
                .order_by(CollaborationEvent.sequence))).scalars()
            for row in rows:
                payload = row.payload
                if row.kind.startswith("run."):
                    output["run"].update({k:v for k,v in payload.items() if k in {"status","settings_snapshot"}})
                    if row.kind == "run.paused": output["run"]["status"] = "paused"
                if row.kind == "agent.created":
                    output["agents"][row.entity_id] = payload["agent"]
                    output["entries"][payload["work_item"]["id"]] = payload["work_item"]
                elif row.kind == "agent.claimed" and row.entity_id in output["agents"]:
                    output["agents"][row.entity_id].update({**payload, "status":"running"})
                elif row.kind == "agent.state" and row.entity_id in output["agents"]:
                    output["agents"][row.entity_id].update(payload)
                elif row.kind == "work.reviewed" and row.entity_id in output["agents"]:
                    output["agents"][row.entity_id]["work"]["review"] = payload["review"]
                elif row.kind == "blackboard.updated":
                    output["entries"][row.entity_id] = payload["entry"]
                elif row.kind == "relation.created":
                    relation = payload["relation"]
                    output["relations"][relation["id"]] = relation
                elif "command" in payload:
                    output["commands"][row.entity_id] = payload["command"]
                    command = payload["command"]
                    if not command.get("target_id") and row.kind == "command.accepted":
                        state = {"pause":"pausing", "resume":"running", "cancel":"cancelling"}.get(command["kind"])
                        if state: output["run"]["status"] = state
            for key in ("agents","entries","relations","commands"):
                output[key] = list(output[key].values())
            return output

    async def events(self, run_id, after=0, limit=250):
        async with self.sessions() as db:
            rows = (await db.execute(select(CollaborationEvent).where(CollaborationEvent.run_id == run_id,
                CollaborationEvent.sequence > after).order_by(CollaborationEvent.sequence).limit(limit))).scalars()
            return [dump(row) for row in rows]

    async def command(self, run_id, user_id, *, kind, content="", target_id=None, target_entry_id=None, request_id):
        if kind not in {"guide", "pause", "resume", "cancel"}:
            raise ValueError("Unsupported audit command")
        if kind == "guide" and not content.strip():
            raise ValueError("Guidance cannot be empty")
        async with self.transaction(run_id) as (db, run):
            prior = (await db.execute(select(CollaborationCommand).where(
                CollaborationCommand.run_id == run_id, CollaborationCommand.request_id == request_id))).scalar_one_or_none()
            if prior:
                return dump(prior)
            if run.status in {"completed", "cancelled"}:
                raise Conflict("This audit is no longer running")
            if target_id:
                agent = await db.get(CollaborationAgent, target_id)
                if not agent or agent.run_id != run_id or agent.status in TERMINAL:
                    raise ValueError("Target agent is not active")
            if target_entry_id:
                entry = await db.get(BlackboardEntry, target_entry_id)
                if not entry or entry.run_id != run_id:
                    raise ValueError("Unknown target entry")
                if not target_id:
                    owner = await db.get(CollaborationAgent, entry.agent_id) if entry.agent_id else None
                    target_id = owner.id if owner and owner.status not in TERMINAL else None
            command = CollaborationCommand(id=str(uuid4()), run_id=run_id, request_id=request_id, sequence=run.revision+1,
                kind=kind, target_id=target_id, target_entry_id=target_entry_id, content=redact(content), created_by=user_id)
            db.add(command)
            await db.flush()
            instruction = BlackboardEntry(id=str(uuid4()), run_id=run_id, stable_key="command:"+command.id,
                kind="instruction", title={"guide":"人工引导", "pause":"暂停请求", "resume":"继续请求", "cancel":"取消请求"}[kind],
                content=redact(content), status="open", attributes={"command_id":command.id,"created_by":user_id,"command_status":"queued"})
            db.add(instruction)
            await db.flush()
            await self._relation(db, run_id, run_id, instruction.id, "derived")
            if target_entry_id or target_id:
                await self._relation(db, run_id, instruction.id, target_entry_id or target_id, "assigned")
            db.add(BlackboardRevision(entry_id=instruction.id, version=1, snapshot=dump(instruction)))
            await self.emit(db, run, "blackboard.updated", instruction.id, {"entry":dump(instruction)})
            if not target_id:
                if kind == "pause": run.status = "pausing"
                elif kind == "resume": run.status = "running"
                elif kind == "cancel": run.status = "cancelling"
            await self.emit(db, run, "command.accepted", command.id, {"command": dump(command)})
            return dump(command)

    async def checkpoint(self, run_id, agent_id, token, *, deliver_guidance=False):
        async with self.transaction(run_id) as (db, run):
            agent = await self.owned(db, run_id, agent_id, token)
            commands = (await db.execute(select(CollaborationCommand).where(
                CollaborationCommand.run_id == run_id).order_by(CollaborationCommand.sequence))).scalars().all()
            paused, cancelled, instructions = False, False, []
            applicable = [item for item in commands if item.target_id in (None, agent_id)]
            control_after = int(run.settings_snapshot.get("control_after", 0))
            final_paused = False
            for item in applicable:
                if item.sequence > control_after and item.kind in {"pause","resume"}:
                    final_paused = item.kind == "pause"
            final_cancelled = any(item.sequence > control_after and item.kind == "cancel" for item in applicable)
            # Bound dynamic prompt growth. Older guidance stays queryable on the
            # instruction blackboard; only guidance actually included is acknowledged.
            selected, budget = set(), 14000
            for item in reversed(applicable):
                if item.kind == "guide" and len(item.content) <= budget:
                    selected.add(item.id)
                    budget -= len(item.content)
                    if len(selected) >= 12: break
            for command in commands:
                if command.sequence <= int(run.settings_snapshot.get("control_after", 0)) and command.kind != "guide":
                    continue
                if command.target_id and command.target_id != agent_id:
                    continue
                if command.kind == "pause": paused = True
                elif command.kind == "resume": paused = False
                elif command.kind == "cancel": cancelled = True
                elif command.kind == "guide" and command.id in selected:
                    instructions.append({"command_id": command.id, "content": command.content, "target_entry_id": command.target_entry_id})
                if agent_id not in command.acknowledgements and (command.kind != "guide" or
                        deliver_guidance and command.id in selected and not final_paused and not final_cancelled):
                    command.acknowledgements = {**command.acknowledgements, agent_id: {"at": now().isoformat(), "generation": agent.generation,
                        "delivery":"model_request" if command.kind == "guide" else "safe_boundary"}}
                    if command.target_id:
                        command.status = "applied"
                    else:
                        active = (await db.execute(select(CollaborationAgent.id).where(
                            CollaborationAgent.run_id == run_id, CollaborationAgent.status.notin_(TERMINAL)))).scalars().all()
                        command.status = "applied" if all(value in command.acknowledgements for value in active) else "partial"
                    await self.emit(db, run, "command.applied", command.id,
                                    {"agent_id": agent_id, "status": command.status, "kind": command.kind, "command":dump(command)})
                    instruction = (await db.execute(select(BlackboardEntry).where(BlackboardEntry.run_id == run_id,
                        BlackboardEntry.stable_key == "command:"+command.id))).scalar_one_or_none()
                    if instruction:
                        instruction.status = "completed" if command.status == "applied" else "running"
                        instruction.attributes = {**instruction.attributes, "command_status":command.status,
                                                  "acknowledged_agents":list(command.acknowledgements)}
                        instruction.version += 1
                        await db.flush()
                        db.add(BlackboardRevision(entry_id=instruction.id, version=instruction.version, snapshot=dump(instruction)))
                        await self.emit(db, run, "blackboard.updated", instruction.id, {"entry":dump(instruction)})
            desired = "cancelled" if cancelled else "paused" if paused else "running"
            if agent.status != desired:
                agent.status = desired
                await self.emit(db, run, "agent.state", agent_id, {"status": desired})
            agent.heartbeat_at = now()
            if run.status == "pausing":
                active = (await db.execute(select(CollaborationAgent.status).where(
                    CollaborationAgent.run_id == run_id, CollaborationAgent.status.notin_(TERMINAL)))).scalars().all()
                if active and all(value == "paused" for value in active):
                    run.status = "paused"
                    await self.emit(db, run, "run.paused", run.id)
            return {"paused": paused, "cancelled": cancelled, "instructions": instructions,
                    "checks": [{"id":str(i), "description":item} for i,item in enumerate(agent.work.get("checks") or [])]}

    async def finish(self, run_id, status, summary):
        async with self.transaction(run_id) as (db, run):
            status = "cancelled" if run.status == "cancelling" else status
            run.status = status
            await self.emit(db, run, "run.finished", run.id, {"status": status, "summary": redact(summary)[:12000]})
            return status

    async def evidence(self, run_id, agent_id, token, *, session_id, tool_call_id, tool_name, status, output):
        content = redact(json.dumps(output, ensure_ascii=False, default=str))
        return await self.publish(run_id, agent_id, token, kind="evidence", title=f"{tool_name} · {status}",
            content=content[:16000], status="completed" if status == "completed" else "blocked",
            attributes={"session_id": session_id, "tool_call_id": tool_call_id, "tool_name": tool_name,
                        "execution_status": status, "sha256": hashlib.sha256(content.encode()).hexdigest(),
                        "input": {key:scrub(value) for key,value in (output.get("input") or {}).items()
                                  if key in {"file_path", "file_paths", "path", "offset", "limit", "pattern", "glob"}}},
            stable_key="tool:"+str(tool_call_id))
