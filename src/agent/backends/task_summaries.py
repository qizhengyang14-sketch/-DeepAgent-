"""Worker 之间临时交接已经生成的任务摘要。"""

import json
import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError

from config import SUMMARY_TTL_SECONDS
from src.agent.tools.task_history import TaskHistoryRecord


logger = logging.getLogger(__name__)


class RedisTaskSummaries:
    def __init__(self, redis: Redis, thread_id: str):
        self.redis = redis
        self.key = f"deepagent:summary:{thread_id}"
        self.event_index = f"deepagent:thread:{thread_id}:events"
        self.deleted_key = f"{self.key}:deleted"

    async def clear(self, events: list[str]):
        # 后台摘要可能在会话结束后才返回，阻止它重新写入已删除的内容。
        streams = await self.redis.smembers(self.event_index)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(self.deleted_key, "1", ex=SUMMARY_TTL_SECONDS)
            pipe.delete(self.key, self.event_index, *events, *streams)
            await pipe.execute()

    async def save(self, summary: dict):
        """只有完成的摘要才会进入 Redis，字段名为任务 ID。"""
        try:
            await self.redis.eval("""
                if redis.call('EXISTS', KEYS[2]) == 0 then
                    redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
                    redis.call('EXPIRE', KEYS[1], ARGV[3])
                end
            """, 2, self.key, self.deleted_key, summary["task_id"],
                json.dumps(summary, ensure_ascii=False), SUMMARY_TTL_SECONDS)
        except RedisError:
            logger.exception("后台摘要写入失败，保留原始对话")

    async def load(self, history: dict[str, TaskHistoryRecord]) -> dict | None:
        """仅在 checkpoint 已记录摘要后清理，避免领取后中途退出丢失结果。"""
        if not history:
            return None
        try:
            stored = await self.redis.hgetall(self.key)
            applied = [task_id for task_id in stored if history.get(task_id, {}).get("summary")]
            if applied:
                await self.redis.hdel(self.key, *applied)
        except RedisError:
            logger.exception("后台摘要读取失败，继续使用原始对话")
            return None

        for task_id, record in history.items():
            if task_id not in stored or record.get("summary"):
                continue
            try:
                summary = json.loads(stored[task_id])
            except ValueError:
                logger.warning("跳过无效的后台摘要 JSON")
                continue
            if not isinstance(summary, dict) or summary.get("task_id") != task_id:
                continue
            ids = summary.get("message_ids")
            text = summary.get("text")
            if (isinstance(ids, list) and record["end_id"] in ids
                    and all(isinstance(item, str) and item for item in ids)
                    and isinstance(summary.get("cutoff_id"), str)
                    and isinstance(text, str) and 0 < len(text) <= 6000):
                return summary
        return None
