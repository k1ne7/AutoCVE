"""Offline stream checks and opt-in PostgreSQL tests using temporary tables."""
import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.schema import CreateTable

from app.api.v1.endpoints import token_usage as api
from app.models.agent_task import AgentEvent, AgentTask
from app.models.llm_usage import LLMUsageRecord as Record
from app.services.llm import usage_recorder as recorder
from app.services.llm.adapters.litellm_adapter import LiteLLMAdapter
from app.services.llm.types import LLMConfig, LLMProvider, LLMRequest
from scripts import backfill_llm_usage as history


class Accounting(unittest.IsolatedAsyncioTestCase):
    async def test_stream(self):
        import litellm

        adapter = LiteLLMAdapter(LLMConfig(LLMProvider.OPENAI, "test", "gpt-4o"))

        async def chunks():
            yield NS(choices=[NS(delta={"content": "ok"}, finish_reason="stop")])
            if tail == "broken":
                raise OSError("trailer interrupted")
            if tail:
                yield NS(choices=[], usage=NS(prompt_tokens=12, completion_tokens=3, total_tokens=15))

        for tail in (True, False, "broken"):
            with patch.object(litellm, "acompletion", return_value=chunks()), patch.object(recorder, "_persist", AsyncMock(return_value=True)):
                events = [e async for e in adapter.stream_complete(LLMRequest(messages=[]))]
            self.assertEqual([e["type"] for e in events], ["token", "done"])
            self.assertEqual(events[-1]["usage_estimated"], tail is not True)
            if tail is True:
                self.assertEqual(events[-1]["usage"]["total_tokens"], 15)

    def test_window(self):
        for zone in ("UTC", "Asia/Shanghai", "America/New_York"):
            with patch.object(api, "ZONE", ZoneInfo(zone)):
                start, today, _ = api._window(7)
                self.assertEqual(today, datetime.now(api.ZONE).date())
                self.assertEqual((today - start).days, 6)

    @unittest.skipUnless(os.getenv("USAGE_TEST_URL"), "requires disposable PostgreSQL")
    async def test_postgres(self):
        engine = create_async_engine(os.environ["USAGE_TEST_URL"])
        self.addAsyncCleanup(engine.dispose)
        async with engine.connect() as conn:
            for model in (AgentTask, AgentEvent, Record):
                ddl = CreateTable(model.__table__, include_foreign_key_constraints=[])
                sql = str(ddl.compile(dialect=engine.dialect))
                await conn.exec_driver_sql(sql.replace("CREATE TABLE", "CREATE TEMPORARY TABLE"))
            self.assertEqual(len({idx.name for idx in Record.__table__.indexes}), len(Record.__table__.indexes))
            await conn.commit()

            @asynccontextmanager
            async def session():
                async with AsyncSession(conn, expire_on_commit=False) as db:
                    yield db

            with patch.object(recorder, "async_session_factory", session), patch.object(
                history, "async_session_factory", session
            ):
                await self.check_rows(session)

    async def check_rows(self, session):
        from app.services.agent.core import context
        now = datetime.now(timezone.utc)
        user = NS(id="alice")
        async with session() as db:
            db.add(AgentTask(id="a", created_by=user.id, project_id="p", version_label="v"))
            db.add_all([
                Record(task_id="a", total_tokens=23, created_at=now, source="agent_event_backfill"),
                Record(task_id="a", total_tokens=7, created_at=now - timedelta(days=100)),
                Record(user_id="bob", total_tokens=999),
                Record(user_id="alice", total_tokens=5),
                Record(total_tokens=200),
            ])
            for n in (23, 11):
                db.add(AgentEvent(task_id="a", tokens_used=n, event_type="llm_usage", created_at=now))
            await db.commit()
        self.assertEqual((await history.backfill())["tokens"], 11)
        self.assertEqual((await history.backfill())["records"], 0)
        with patch.object(context, "get_task_id", return_value="a"), patch.object(
            context, "get_user_id", return_value="alice"
        ):
            for usage, estimated in (({"total_tokens": 9}, True), (None, False), ({"total_tokens": 0}, False)):
                recorder.record_llm_usage(NS(model="mock"), usage, estimated=estimated)
                await recorder.flush_usage()
            calls = 0

            def flaky():
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("temporary")
                return session()

            with patch.object(recorder, "async_session_factory", flaky):
                rid = recorder.record_llm_usage(NS(model="mock"), {"prompt_tokens": 2, "completion_tokens": 1})
                await recorder.flush_usage()
                self.assertEqual(calls, 2)
        async with session() as db:
            db.add(AgentEvent(task_id="a", tokens_used=3, event_type="llm_usage",
                              event_metadata={"usage_record_id": rid}))
            await db.commit()
        self.assertEqual((await history.backfill())["records"], 0)
        async with session() as db:
            info = await api.get_usage_overview(7, db, user)
            self.assertEqual(info["all_time"]["total"], 58)
            self.assertEqual(info["range"]["total"], 51)
            self.assertEqual(sum(day["total"] for day in info["daily"]), 51)
            self.assertEqual(info["range"]["estimated"], 9)
            self.assertEqual(info["range"]["reported"], 3)
            self.assertEqual(info["range"]["missing"], 1)
            self.assertEqual(info["range"]["unassigned"], 5)
            page = await api.list_task_usage(7, 1, 10, db, user)
            self.assertEqual(page["items"][0]["total_tokens"], 46)
            self.assertEqual(page["items"][0]["lifetime_tokens"], 53)
            self.assertEqual((await api.list_task_usage(None, 2, 10, db, user))["total"], 1)
            self.assertEqual((await api.get_task_usage("a", db, user))["total_tokens"], 53)
            self.assertEqual((await db.scalar(select(Record).where(Record.id == rid))).total_tokens, 3)
