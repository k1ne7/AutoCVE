"""One accounting record per adapter request attempt, including interrupted streams."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from .usage_recorder import start_usage, finish_usage

_scope: ContextVar[dict] = ContextVar("llm_usage_scope", default={})


@contextmanager
def usage_scope(*, task_id=None, user_id=None, agent_type=None):
    token = _scope.set({"task_id": task_id, "user_id": user_id, "agent_type": agent_type})
    try:
        yield
    finally:
        _scope.reset(token)


def metered_completion(fn):
    @wraps(fn)
    async def wrapped(self, *args, **kwargs):
        payload = await start_usage(self.config, **_scope.get())
        try:
            response = await fn(self, *args, **kwargs)
        except BaseException as exc:
            await finish_usage(payload, getattr(exc, "usage", None), status="cancelled" if isinstance(exc, asyncio.CancelledError) else "error")
            raise
        await finish_usage(payload, response.usage, status="completed")
        response.usage_record_id = payload["id"]
        return response
    return wrapped


def metered_stream(fn):
    @wraps(fn)
    async def wrapped(self, *args, **kwargs):
        payload = await start_usage(self.config, **_scope.get())
        finished = False
        interrupted = False
        try:
            async for event in fn(self, *args, **kwargs):
                if isinstance(event, dict) and event.get("type") in {"done", "finish", "error"} and not finished:
                    await finish_usage(
                        payload, event.get("usage"), status="error" if event["type"] == "error" else "completed",
                        estimated=bool(event.get("usage_estimated")),
                    )
                    finished = True
                    event["usage_record_id"] = payload["id"]
                yield event
        except BaseException:
            interrupted = True
            raise
        finally:
            if not finished:
                # EOF, cancellation and consumer disconnect can all hide final usage.
                await finish_usage(
                    payload, getattr(self, "_last_usage", None),
                    status="interrupted" if interrupted or getattr(self, "_cancelled", False) else "completed",
                )
    return wrapped


async def scoped_stream(iterator, **scope):
    """Bind accounting context during provider reads without leaking it across yields."""
    try:
        while True:
            try:
                with usage_scope(**scope):
                    event = await anext(iterator)
            except StopAsyncIteration:
                break
            yield event
    finally:
        with usage_scope(**scope):
            await iterator.aclose()
