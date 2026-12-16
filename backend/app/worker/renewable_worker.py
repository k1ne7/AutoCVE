"""ARQ worker with renewable, owned leases for jobs without a deadline."""
from __future__ import annotations

import asyncio
import math
from uuid import uuid4

from arq.constants import (
    abort_jobs_ss, in_progress_key_prefix, job_key_prefix, result_key_prefix, retry_key_prefix,
)
from arq.utils import to_ms
from arq.worker import Worker
from redis.exceptions import WatchError


def job_timeout(seconds: int) -> float:
    """ARQ treats zero as immediate cancellation; infinity disables its timer."""
    return float(seconds) if seconds > 0 else math.inf


class RenewableWorker(Worker):
    lease_seconds = 120
    renew_interval = 30

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # ARQ normally derives Redis TTL from the longest job timeout. Infinity
        # cannot be encoded as a Redis TTL; keep a renewable finite lease instead.
        self.in_progress_timeout_s = self.lease_seconds
        self._lease_tokens: dict[str, str] = {}

    async def finish_job(self, job_id, finish, result_data, result_timeout_s,
                         keep_result_forever, incr_score, keep_in_progress):
        """Never delete a replacement worker's lock or dequeue its job."""
        key = in_progress_key_prefix + job_id
        async with self.pool.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            owner = await pipe.get(key)
            token = self._lease_tokens.get(job_id)
            if token is None or owner != token.encode():
                return
            pipe.multi()
            delete = []
            if keep_in_progress is None:
                delete.append(key)
            else:
                pipe.pexpire(key, to_ms(keep_in_progress))
            if finish:
                if result_data:
                    pipe.set(result_key_prefix + job_id, result_data,
                             px=to_ms(None if keep_result_forever else result_timeout_s))
                delete += [retry_key_prefix + job_id, job_key_prefix + job_id]
                pipe.zrem(abort_jobs_ss, job_id)
                pipe.zrem(self.queue_name, job_id)
            elif incr_score:
                pipe.zincrby(self.queue_name, incr_score, job_id)
            if delete:
                pipe.delete(*delete)
            try:
                await pipe.execute()
            except WatchError:
                pass  # A new owner acquired the lease; leave its state intact.

    async def finish_failed_job(self, job_id, result_data):
        keep_result = self.keep_result_forever or self.keep_result_s > 0
        await self.finish_job(job_id, True, result_data if keep_result else None,
                              self.keep_result_s, self.keep_result_forever, None, None)

    async def run_job(self, job_id: str, score: int) -> None:
        key = in_progress_key_prefix + job_id
        token = uuid4().hex
        claimed = await self.pool.eval(
            "if redis.call('get', KEYS[1]) == '1' then "
            "redis.call('set', KEYS[1], ARGV[1], 'PX', ARGV[2]); return 1 end; return 0",
            1, key, token, int(self.lease_seconds * 1000),
        )
        if not claimed:
            return
        self._lease_tokens[job_id] = token

        execution = asyncio.create_task(super().run_job(job_id, score))

        async def renew():
            while True:
                await asyncio.sleep(self.renew_interval)
                renewed = await self.pool.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then "
                    "return redis.call('pexpire', KEYS[1], ARGV[2]) end; return 0",
                    1, key, token, int(self.lease_seconds * 1000),
                )
                if not renewed:
                    raise RuntimeError(f"Worker lost execution lease for {job_id}")

        renewal = asyncio.create_task(renew())
        try:
            done, _ = await asyncio.wait({execution, renewal}, return_when=asyncio.FIRST_COMPLETED)
            if execution in done:
                await execution
            else:
                await renewal
        finally:
            # Finish cancellation before allowing ARQ to release this job slot.
            renewal.cancel()
            execution.cancel()
            await asyncio.gather(execution, renewal, return_exceptions=True)
            self._lease_tokens.pop(job_id, None)
