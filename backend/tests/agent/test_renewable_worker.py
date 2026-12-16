import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arq.worker import Worker, func

from app.worker.renewable_worker import RenewableWorker, job_timeout


@pytest.mark.asyncio
async def test_unlimited_worker_renews_owned_lease_and_still_accepts_cancellation(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def parent(self, job_id, score):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(Worker, "run_job", parent)
    worker = RenewableWorker([func(parent, name="test")], job_timeout=math.inf, handle_signals=False)
    assert math.isinf(worker.job_timeout_s)
    assert math.isfinite(worker.in_progress_timeout_s)
    worker.renew_interval = 0.001
    worker._pool = SimpleNamespace(eval=AsyncMock(return_value=1))
    job = asyncio.create_task(worker.run_job("test", 0))
    await started.wait()
    while worker._pool.eval.await_count < 3:
        await asyncio.sleep(0.001)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert cancelled.is_set()
    calls = worker._pool.eval.await_args_list
    assert calls[0].args[3] == calls[1].args[3]  # Same lease owner.


@pytest.mark.asyncio
async def test_lost_lease_stops_execution_instead_of_running_twice(monkeypatch):
    cancelled = asyncio.Event()

    async def parent(self, job_id, score):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(Worker, "run_job", parent)
    worker = RenewableWorker([func(parent, name="test")], handle_signals=False)
    worker.renew_interval = 0.001
    worker._pool = SimpleNamespace(eval=AsyncMock(side_effect=[1, 0]))
    with pytest.raises(RuntimeError, match="lost execution lease"):
        await worker.run_job("test", 0)
    assert cancelled.is_set()


def test_zero_is_unlimited_and_positive_timeouts_remain_supported():
    assert math.isinf(job_timeout(0))
    assert job_timeout(3000) == 3000
