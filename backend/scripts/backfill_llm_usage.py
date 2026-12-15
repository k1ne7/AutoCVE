"""回填历史 token 用量

把 agent_events 里已有的 llm_usage 事件转成 llm_usage_records 记录，
让用量统计页在历史任务上也有数据。按调用 ID 或历史事件 ID 幂等补录，保留原有记录。

用法：
    python -m scripts.backfill_llm_usage
"""

from __future__ import annotations

import asyncio
import logging
from uuid import NAMESPACE_URL, uuid5
from collections import defaultdict

from sqlalchemy.dialects.postgresql import insert

from sqlalchemy import select

from app.db.session import async_session_factory
from app.models.agent_task import AgentEvent, AgentTask
from app.models.llm_usage import LLMUsageRecord

logger = logging.getLogger(__name__)

BACKFILL_SOURCE = "agent_event_backfill"


async def backfill() -> dict[str, int]:
    stats = {"tasks": 0, "records": 0, "tokens": 0}
    async with async_session_factory() as db:
        task_rows = (
            await db.execute(
                select(AgentTask.id, AgentTask.created_by)
                .where(
                    AgentTask.id.in_(
                        select(AgentEvent.task_id).where(AgentEvent.event_type == "llm_usage")
                    )
                )
            )
        ).all()

        for task_id, created_by in task_rows:
            existing = (await db.execute(
                select(LLMUsageRecord).where(LLMUsageRecord.task_id == task_id)
            )).scalars().all()
            ids = {r.id for r in existing}
            legacy = defaultdict(list)
            for record in existing:
                if record.source in ("llm", "llm_stream", BACKFILL_SOURCE):
                    legacy[record.total_tokens].append(record)

            events = (await db.execute(
                select(AgentEvent.id, AgentEvent.tokens_used, AgentEvent.created_at, AgentEvent.event_metadata)
                .where(AgentEvent.task_id == task_id, AgentEvent.event_type == "llm_usage")
                .order_by(AgentEvent.created_at, AgentEvent.id)
            )).all()

            added = 0
            for event_id, tokens, created_at, metadata in events:
                total = int(tokens or 0)
                if total <= 0:
                    continue
                meta = metadata if isinstance(metadata, dict) else {}
                call_id = meta.get("usage_record_id")
                record_id = call_id or str(uuid5(NAMESPACE_URL, f"autocve:usage:{event_id}"))
                if record_id in ids:
                    continue
                # Legacy rows lack an event id. Pair each at most once. Old backfills
                # copy event time exactly, realtime commits may drift slightly.
                if not call_id and created_at:
                    matches = [
                        (abs((r.created_at - created_at).total_seconds()), r)
                        for r in legacy[total] if r.created_at
                    ]
                    if matches:
                        delay, match = min(matches, key=lambda pair: pair[0])
                        if delay == 0 or (match.source != BACKFILL_SOURCE and delay <= 60):
                            legacy[total].remove(match)
                            stats["legacy_matches"] = stats.get("legacy_matches", 0) + 1
                            continue

                usage = meta.get("usage") or {}
                source = "event_history"
                if call_id:
                    source = "estimated" if meta.get("usage_estimated") else "reported"
                stmt = insert(LLMUsageRecord).values(
                    id=record_id, user_id=created_by, task_id=task_id,
                    prompt_tokens=int(usage.get("prompt_tokens") or 0),
                    completion_tokens=int(usage.get("completion_tokens") or 0),
                    total_tokens=total, source=source, created_at=created_at,
                ).on_conflict_do_nothing(index_elements=["id"]).returning(LLMUsageRecord.id)
                if await db.scalar(stmt):
                    ids.add(record_id)
                    added += 1
                    stats["records"] += 1
                    stats["tokens"] += total
            if added:
                stats["tasks"] += 1
            await db.commit()
    return stats


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    stats = asyncio.run(backfill())
    print(
        f"backfilled tasks={stats['tasks']} records={stats['records']} tokens={stats['tokens']} legacy_matches={stats.get('legacy_matches', 0)}"
    )


if __name__ == "__main__":
    main()
