"""End-to-end accounting with real adapters and disposable PostgreSQL."""
import asyncio
import json
import os
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.schema import CreateTable

from app.models.agent_task import AgentTask
from app.models.llm_usage import LLMUsageRecord as R
from app.api.v1.endpoints import token_usage as api
from app.services.llm import usage_recorder as ledger
from app.services.llm.metering import usage_scope, metered_completion, metered_stream
from app.services.llm.service import LLMService
from app.services.llm.types import LLMConfig, LLMProvider, LLMRequest, LLMUsage, LLMResponse
from app.services.llm.adapters.anthropic_adapter import AnthropicAdapter
from app.services.llm.adapters.openai_responses_adapter import OpenAIResponsesAdapter
from app.services.llm.adapters.gemini_native_adapter import GeminiNativeAdapter
from app.services.finding_runtime.bridge import RuntimeLLMModelClient

CONFIG = LLMConfig(LLMProvider.OPENAI, "test", "gpt-4o")


class RequestMetering(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if not os.getenv("USAGE_TEST_URL"):
            self.skipTest("requires disposable PostgreSQL")
        self.engine = create_async_engine(os.environ["USAGE_TEST_URL"])
        self.conn = await self.engine.connect()
        for model in (AgentTask, R):
            sql = str(CreateTable(model.__table__, include_foreign_key_constraints=[]).compile(dialect=self.engine.dialect))
            await self.conn.exec_driver_sql(sql.replace("CREATE TABLE", "CREATE TEMPORARY TABLE"))
        await self.conn.commit()

        @asynccontextmanager
        async def session():
            async with AsyncSession(self.conn, expire_on_commit=False) as db:
                yield db
        self.session = session
        self.factory = patch.object(ledger, "async_session_factory", session)
        self.factory.start()
        async with session() as db:
            db.add(AgentTask(id="task", project_id="p", version_label="v", created_by="owner"))
            await db.commit()
        self.service = LLMService(usage_task_id="task", usage_user_id="owner")
        self.service.get_agent_config = lambda _=None: CONFIG
        self.service._await_provider_gap = AsyncMock()
        LLMService._provider_semaphores.clear()

    async def asyncTearDown(self):
        if hasattr(self, "factory"):
            await ledger.flush_usage()
            self.factory.stop()
            await self.conn.close()
            await self.engine.dispose()

    async def rows(self):
        async with self.session() as db:
            return list((await db.execute(select(R).order_by(R.started_at))).scalars())

    async def test_all_stages_and_runtime_share_one_ledger(self):
        import litellm
        response = NS(choices=[NS(message=NS(content="ok"), finish_reason="stop")],
                      usage=NS(prompt_tokens=100, completion_tokens=10, total_tokens=110), model="test")

        async def chunks():
            yield NS(choices=[NS(delta={"content": "ok"}, finish_reason="stop")])
            yield NS(choices=[], usage={"prompt_tokens": 200, "completion_tokens": 20, "total_tokens": 220,
                                       "prompt_tokens_details": {"cached_tokens": 150},
                                       "completion_tokens_details": {"reasoning_tokens": 8}})

        with patch.object(litellm, "acompletion", AsyncMock(return_value=response)):
            for stage in ("orchestrator", "recon", "analysis", "scan", "triage", "finding", "verification", "audit_chat"):
                result = await self.service.chat_completion([{"role": "user", "content": "test"}], agent_type=stage)
                self.assertIsNotNone(result["usage_record_id"])
            client = RuntimeLLMModelClient(llm_service=self.service)
            with patch.object(client, "_build_messages", return_value=[{"role": "user", "content": "runtime"}]):
                await client.complete(system_prompt="", recon_payload={}, transcript=[], model_name="", tool_definitions=[])

        with patch.object(litellm, "acompletion", AsyncMock(return_value=chunks())):
            client = RuntimeLLMModelClient(llm_service=self.service)
            with patch.object(client, "_build_messages", return_value=[{"role": "user", "content": "runtime"}]):
                result = await client.complete_stream(system_prompt="", recon_payload={}, transcript=[], model_name="", tool_definitions=[])
                self.assertEqual(result.usage["total_tokens"], 220)
        rows = await self.rows()
        self.assertEqual(len(rows), 10)  # no service / adapter double counting
        self.assertEqual(sum(r.total_tokens for r in rows), 1210)
        self.assertTrue(all(r.user_id == "owner" and r.task_id == "task" for r in rows))
        self.assertTrue(all(r.source == "reported" and r.request_status == "completed" for r in rows))
        self.assertEqual(rows[-1].raw_usage["completion_tokens_details"]["reasoning_tokens"], 8)
        async with self.session() as db:
            summary = await api.get_task_usage("task", db, NS(id="owner"))
            self.assertEqual(summary["total_tokens"], 1210)
            self.assertEqual(summary["calls"], 10)
            detail = await api.list_usage_records("task", 1, 50, db, NS(id="owner"))
            self.assertEqual(detail["total"], 10)
            self.assertTrue(all(item["raw_usage"] for item in detail["items"]))
            from fastapi import HTTPException
            with self.assertRaises(HTTPException):
                await api.list_usage_records("task", 1, 50, db, NS(id="another"))


    async def test_real_http_stream_without_sdk_mock(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        import time
        attempts = {"nonstream": 0}
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                usage={"prompt_tokens":1234, "completion_tokens":56,"total_tokens":1290}
                if not body.get("stream"):
                    attempts["nonstream"] += 1
                    failed = attempts["nonstream"] == 1
                    self.send_response(503 if failed else 200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    response = {"error":{"message":"temporary","type":"server_error"}} if failed else {
                        "id":"chatcmpl-metering", "object":"chat.completion", "created":1, "model":"gpt-4o",
                        "choices":[{"index":0,"message":{"role":"assistant","content":"OK"},"finish_reason":"stop"}],
                        "usage":usage,
                    }
                    self.wfile.write(json.dumps(response).encode())
                    return
                base={"id":"chatcmpl-metering","object":"chat.completion.chunk","created":1,"model":"gpt-4o"}
                self.send_response(200)
                self.send_header("Content-Type","text/event-stream")
                self.end_headers()
                for frame in [
                    {**base,"choices":[{"index":0,"delta":{"role":"assistant","content":"OK"},"finish_reason":None}]},
                    {**base,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]},
                    {**base,"choices":[],"usage":usage},
                ]:
                    self.wfile.write(("data: "+json.dumps(frame)+"\n\n").encode())
                    self.wfile.flush()
                    if frame.get("choices") and frame["choices"][0].get("finish_reason"):
                        time.sleep(2.2)  # A late provider usage trailer must still be read.
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        config=LLMConfig(LLMProvider.OPENAI,"local-test","gpt-4o",base_url=f"http://127.0.0.1:{server.server_port}/v1")
        self.service.get_agent_config=lambda _=None:config
        try:
            events=[event async for event in self.service.chat_completion_stream(
                [{"role":"user","content":"OK"}],agent_type="finding",retry_enabled=False
            )]
            self.assertEqual(events[-1]["usage"]["total_tokens"],1290)
            self.assertFalse(events[-1]["usage_estimated"])
            rows=await self.rows()
            self.assertEqual(len(rows),1)
            self.assertEqual((rows[0].source,rows[0].total_tokens),("reported",1290))
            self.assertEqual(rows[0].raw_usage["prompt_tokens"],1234)
            await self.service.chat_completion([{"role":"user","content":"OK"}],agent_type="finding")
            rows=await self.rows()
            self.assertEqual(attempts["nonstream"],2)
            self.assertEqual(len(rows),3)  # every real HTTP attempt, including 503, is visible
            self.assertEqual(sum(row.total_tokens for row in rows),2580)
            self.assertEqual(sum(row.request_status=="error" for row in rows),1)
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()

    async def test_native_retry_and_service_retry_each_attempt(self):
        from app.services.llm.adapters.litellm_adapter import LiteLLMAdapter
        adapter = LiteLLMAdapter(CONFIG)
        original_retry = adapter.retry
        async def quick_retry(fn):
            return await original_retry(fn, max_attempts=2, delay=0)
        async def provider():
            nonlocal count
            count += 1
            if count == 1:
                raise OSError("retry")
            return LLMResponse(content="ok", usage=LLMUsage(10, 2, 12))
        # Exercise the native retry loop around the metered provider method.
        decorated = metered_completion(lambda self, request: provider())
        count = 0
        with usage_scope(task_id="task", user_id="owner", agent_type="finding"):
            await quick_retry(lambda: decorated(adapter, LLMRequest(messages=[])))
        rows = await self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].request_status, "error")
        self.assertEqual(rows[0].source, "missing")
        self.assertEqual(rows[1].total_tokens, 12)

    async def test_service_stream_retry_is_visible(self):
        import litellm
        count = 0
        async def chunks():
            nonlocal count
            count += 1
            if count == 1:
                yield {"type": "error", "error_type": "connection", "error": "connection unavailable", "usage": None}
            else:
                yield {"type": "done", "content": "ok", "usage": {"total_tokens": 42}}
        from app.services.llm.metering import metered_stream
        class Adapter:
            config = CONFIG
            @metered_stream
            async def stream_complete(self, request):
                async for event in chunks():
                    yield event
        from app.services.agent.core.retry import RetryConfig
        with patch.object(RetryConfig, "calculate_delay", return_value=0):
            events = [e async for e in self.service._execute_chat_completion_stream(
                Adapter(), LLMRequest(messages=[]), CONFIG, agent_type="finding"
            )]
        self.assertEqual(events[-1]["type"], "done")
        rows = await self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual([(r.source, r.request_status) for r in rows], [("missing", "error"), ("reported", "completed")])
        self.assertEqual(rows[-1].total_tokens, 42)

    async def test_cancel_disconnect_and_missing_usage(self):
        class Adapter:
            config = CONFIG
            @metered_stream
            async def stream(self):
                yield {"type": "token", "content": "partial"}
                await asyncio.sleep(30)
            @metered_completion
            async def empty(self):
                return LLMResponse(content="ok")
        with usage_scope(task_id="task", user_id="owner", agent_type="finding"):
            stream = Adapter().stream()
            await anext(stream)
            await stream.aclose()
            stream = Adapter().stream()
            await anext(stream)
            task = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await Adapter().empty()
        rows = await self.rows()
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r.source == "missing" for r in rows))
        self.assertEqual([r.request_status for r in rows], ["interrupted", "interrupted", "completed"])

    async def test_outbox_replay_is_idempotent_and_pending_cannot_overwrite_final(self):
        with patch.object(ledger, "_persist", AsyncMock(return_value=False)):
            payload = await ledger.start_usage(CONFIG, task_id="task", user_id="owner")
            pending = dict(payload)
            await ledger.finish_usage(payload, {"prompt_tokens": 25, "completion_tokens": 5, "total_tokens": 30}, status="completed")
        self.assertEqual(len(list(ledger._outbox().glob(payload["id"] + "*.json"))), 2)
        await ledger.replay_usage()
        await ledger.replay_usage()
        await ledger._persist(pending)
        rows = await self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].total_tokens, 30)
        self.assertEqual(rows[0].request_status, "completed")
        self.assertFalse(list(ledger._outbox().glob(payload["id"] + "*.json")))

    async def test_unfinished_request_is_visible_without_fake_zero_usage(self):
        payload = await ledger.start_usage(CONFIG, task_id="task", user_id="owner", agent_type="finding")
        async with self.session() as db:
            overview = await api.get_usage_overview(7, db, NS(id="owner"))
            self.assertEqual(overview["all_time"]["pending"], 1)
            self.assertEqual(overview["all_time"]["missing"], 0)
        rows = await self.rows()
        self.assertEqual(rows[0].source, "pending")
        self.assertIsNone(rows[0].finished_at)

    async def test_no_request_when_both_storage_paths_fail(self):
        invoked = False
        class Adapter:
            config = CONFIG
            @metered_completion
            async def complete(self):
                nonlocal invoked
                invoked = True
        with patch.object(ledger, "_journal", side_effect=OSError("disk unavailable")), patch.object(
            ledger, "_persist", AsyncMock(return_value=False)
        ):
            with self.assertRaises(RuntimeError):
                await Adapter().complete()
        self.assertFalse(invoked)

    async def test_concurrent_services_do_not_mix_ownership(self):
        saved = []
        async def capture(payload):
            await asyncio.sleep(0)
            saved.append(dict(payload))
            return True
        class Adapter:
            config = CONFIG
            @metered_completion
            async def complete(self, request):
                await asyncio.sleep(0)
                return LLMResponse(content="ok", usage=LLMUsage(1, 1, 2))
        other = LLMService(usage_task_id="other-task", usage_user_id="other-owner")
        other._await_provider_gap = AsyncMock()
        with patch.object(ledger, "_save", side_effect=capture):
            await asyncio.gather(
                self.service._execute_chat_completion(Adapter(), LLMRequest(messages=[]), CONFIG, agent_type="recon"),
                other._execute_chat_completion(Adapter(), LLMRequest(messages=[]), CONFIG, agent_type="finding"),
            )
        finished = [row for row in saved if row["finished_at"]]
        self.assertEqual({(r["task_id"], r["user_id"], r["agent_name"]) for r in finished},
                         {("task", "owner", "recon"), ("other-task", "other-owner", "finding")})

    def test_provider_usage_details(self):
        usage = AnthropicAdapter._usage_from_payload({"input_tokens": 10, "output_tokens": 5,
                      "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30})
        self.assertEqual((usage.prompt_tokens, usage.total_tokens), (60, 65))
        self.assertEqual(usage.raw_usage["cache_read_input_tokens"], 30)
        usage = OpenAIResponsesAdapter._usage_from_payload({"input_tokens": 100, "output_tokens": 20,
                       "total_tokens": 120, "output_tokens_details": {"reasoning_tokens": 12}})
        self.assertEqual(usage.total_tokens, 120)
        self.assertEqual(usage.raw_usage["output_tokens_details"]["reasoning_tokens"], 12)
        usage = GeminiNativeAdapter._usage_from_payload({"promptTokenCount": 100, "candidatesTokenCount": 20,
                       "thoughtsTokenCount": 10, "totalTokenCount": 130})
        self.assertEqual((usage.completion_tokens, usage.total_tokens), (30, 130))
