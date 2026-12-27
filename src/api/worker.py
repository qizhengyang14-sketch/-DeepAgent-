"""单个 Agent Worker。"""

import asyncio
import logging
from contextlib import AsyncExitStack

from redis.exceptions import RedisError

from src.agent.backends.redis_queue import run_queue
from src.agent.backends.runs import run_store

from .agent_loader import load_agent


logger = logging.getLogger(__name__)


async def main():
    async with AsyncExitStack() as stack:
        runs = await stack.enter_async_context(run_store())
        queue = await stack.enter_async_context(run_queue())
        loader = await stack.enter_async_context(load_agent(runs, queue))
        logger.info("Agent Worker 已启动，等待任务。")
        while True:
            try:
                run_id = await queue.receive()
                claimed = await runs.claim(run_id)
                if claimed is not None:
                    job, payload = claimed
                    logger.info("领取任务 run_id=%s thread_id=%s", job.run_id, job.thread_id)
                    await loader.process(job, payload)
                    # 先前的补充消息可能已被其他 Worker 出队，释放会话后重新通知队首。
                    next_job = await runs.next_queued(job.thread_id)
                    if next_job:
                        await queue.enqueue(next_job)
            except RedisError as error:
                logger.warning("Redis 连接异常，稍后重试。error=%s", type(error).__name__)
                await asyncio.sleep(1)
