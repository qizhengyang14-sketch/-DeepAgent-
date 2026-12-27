"""Redis 任务通知和按次分隔的 SSE 事件流。"""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypeVar

from dotenv import load_dotenv
from redis.asyncio import Redis
from redis.asyncio.lock import Lock

from config import EVENT_TTL_SECONDS, THREAD_LOCK_SECONDS
from src.agent.backends.runs import Dispatch


QUEUE_KEY = "deepagent:queue"
T = TypeVar("T")


def thread_lock_key(thread_id: str) -> str:
    return f"deepagent:thread:{thread_id}:lock"


async def renew_lock(lock: Lock):
    """重新设置租期。Redis 只允许持有原令牌的 Worker 续期。"""
    while True:
        await asyncio.sleep(THREAD_LOCK_SECONDS / 3)
        async with asyncio.timeout(THREAD_LOCK_SECONDS / 3):
            await lock.reacquire()


class RunQueue:
    def __init__(self, redis: Redis):
        self.redis = redis

    async def thread_busy(self, thread_id: str) -> bool:
        return bool(await self.redis.exists(thread_lock_key(thread_id)))

    async def run_locked(self, thread_id: str, action: Callable[[], Awaitable[T]]) -> T:
        """整个 Agent 执行期间独占会话。失去租约时立即取消本次执行。"""
        lock = self.redis.lock(
            thread_lock_key(thread_id), timeout=THREAD_LOCK_SECONDS,
            blocking_timeout=THREAD_LOCK_SECONDS + 1, sleep=0.5,
            thread_local=False, raise_on_release_error=False,
        )
        async with lock:
            work = asyncio.ensure_future(action())
            renewal = asyncio.create_task(renew_lock(lock))
            try:
                done, _ = await asyncio.wait({work, renewal}, return_when=asyncio.FIRST_COMPLETED)
                if renewal in done:
                    await renewal
                return await work
            finally:
                renewal.cancel()
                work.cancel()
                await asyncio.gather(renewal, work, return_exceptions=True)

    async def enqueue(self, job: Dispatch):
        await self.redis.rpush(QUEUE_KEY, job.run_id)

    async def receive(self) -> str | None:
        item = await self.redis.blpop(QUEUE_KEY, timeout=10)
        return item[1] if item else None

    async def publish(self, job: Dispatch, event: str, data: dict):
        key = f"deepagent:events:{job.dispatch_id}"
        async with self.redis.pipeline(transaction=True) as pipe:
            index = f"deepagent:thread:{job.thread_id}:events"
            pipe.sadd(index, key)
            pipe.expire(index, EVENT_TTL_SECONDS)
            pipe.xadd(key, {"event": event, "data": json.dumps(data, ensure_ascii=False)})
            pipe.expire(key, EVENT_TTL_SECONDS)
            await pipe.execute()

    async def read(self, job: Dispatch, after: str):
        key = f"deepagent:events:{job.dispatch_id}"
        streams = await self.redis.xread({key: after}, block=5000, count=100)
        if not streams:
            return []
        return [(event_id, item["event"], json.loads(item["data"])) for event_id, item in streams[0][1]]


@asynccontextmanager
async def run_queue():
    load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    # 读超时需长于 BLPOP 的 10 秒阻塞等待。
    async with Redis.from_url(
        url, decode_responses=True, socket_connect_timeout=5, socket_timeout=15,
    ) as redis:
        await redis.ping()
        yield RunQueue(redis)
