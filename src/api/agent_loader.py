"""Worker 持有主 Agent，复用数据库记忆和每个会话的后台摘要。"""

import asyncio
import logging
from contextlib import AsyncExitStack, aclosing, asynccontextmanager

from langchain_core.messages import AIMessageChunk, HumanMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph import END
from langgraph.types import Command
from redis.exceptions import LockError
from openai import APIStatusError

from src.agent.agent_runtime.session import enter_agent, prepare_turn
from src.agent.backends.redis_queue import RunQueue
from src.agent.backends.runs import Dispatch, RunStore, failure_message
from src.agent.backends.task_summaries import RedisTaskSummaries
from src.agent.backends.workspace import MemoryContext
from src.agent.middleware.task_compaction import BackgroundTaskCompaction, TASK_COMPACTION_CONFIG
from src.agent.middleware.tracing import SafeCallbackHandler
from src.agent.model import model


logger = logging.getLogger(__name__)


class ReviewMismatch(ValueError):
    """审批请求与当前检查点不一致。"""


class AgentLoader:
    def __init__(self, graph, runs: RunStore, queue: RunQueue):
        self.graph = graph
        self.runs = runs
        self.queue = queue
        self._background_jobs: set[asyncio.Task] = set()

    async def execute(self, job: Dispatch, payload: dict):
        """从数据库取出的输入只在 Worker 中转换为 LangGraph 消息。"""
        thread_id = job.thread_id
        config = {
            "configurable": {"thread_id": thread_id},
            "metadata": {"langfuse_session_id": thread_id, "run_id": job.run_id},
        }
        snapshot = await self.graph.aget_state(config)
        known_tasks = {
            key: task["run_id"] for key, task in (snapshot.values.get("async_tasks") or {}).items()
        }
        after_stop = payload["type"] == "message" and payload.get("after_stop")
        if after_stop and (snapshot.next or snapshot.interrupts):
            # 关闭上次的待执行节点，保留已写入的历史和检查点。
            await self.graph.aupdate_state({"configurable": config["configurable"]}, None, as_node=END)
            snapshot = await self.graph.aget_state(config)
        if payload["type"] == "review":
            pending = snapshot.interrupts
            if len(pending) != 1 or pending[0].id != payload["interrupt_id"]:
                raise ReviewMismatch("审核与 checkpoint 不匹配。")
            message = Command(resume={"decisions": [payload["decision"]]})
        elif payload["type"] == "message" and not snapshot.interrupts:
            message = HumanMessage(content=payload["message"], id=payload["message_id"])
        else:
            raise ValueError("当前会话无法执行该输入。")

        compaction = BackgroundTaskCompaction(
            model.with_config(callbacks=[SafeCallbackHandler()], metadata=config["metadata"]),
            summary_store=RedisTaskSummaries(self.queue.redis, thread_id),
        )
        inputs, config = await prepare_turn(self.graph, compaction, config, message, snapshot=snapshot)
        if after_stop:
            config["configurable"][TASK_COMPACTION_CONFIG].update(new_task=True, after_stop=True)
            # 新要求可能早于旧任务第一次写入 checkpoint，补齐缺失的用户消息。
            existing = {item.id for item in snapshot.values.get("messages", [])}
            previous = []
            for item in payload.get("previous_inputs", []):
                message_id = item.get("message_id")
                if not item.get("message") or not message_id or message_id in existing:
                    continue
                previous.append(HumanMessage(content=item["message"], id=message_id))
                existing.add(message_id)
            inputs["messages"] = previous + inputs["messages"]
        for task in compaction.jobs:
            self._background_jobs.add(task)
            task.add_done_callback(self._background_jobs.discard)
        events = self.graph.astream(
            inputs, config=config, context=MemoryContext(), stream_mode=["messages", "values"], version="v2",
        )
        pending = None
        reply = None
        todos = None
        async with aclosing(events):
            async for part in events:
                if part["ns"]:
                    continue
                if part["type"] == "messages":
                    chunk, metadata = part["data"]
                    if (metadata.get("langgraph_node") == "model" and isinstance(chunk, AIMessageChunk)
                            and not chunk.tool_call_chunks and chunk.text):
                        await self.queue.publish(job, "text_delta", {"text": chunk.text})
                elif part["type"] == "values":
                    state = part["data"]
                    for task_id, task in (state.get("async_tasks") or {}).items():
                        if task["agent_name"] != "analysis" or known_tasks.get(task_id) == task["run_id"]:
                            continue
                        await self.runs.record_analysis(job, task_id, task["run_id"])
                        known_tasks[task_id] = task["run_id"]
                        await self.queue.publish(job, "analysis_task", {**job.identity, "task_id": task_id})
                    if part["interrupts"]:
                        pending = part["interrupts"][0]
                    elif state.get("messages"):
                        reply = state["messages"][-1].text
                    current = state.get("todos")
                    if current is not None and current != todos:
                        todos = current
                        await self.queue.publish(job, "todo_delta", {"todos": todos})

        return pending, reply, todos or []

    async def execute_until_stopped(self, job: Dispatch, payload: dict):
        """运行期间只轮询本次派发的停止标记，取消时等待图和沙箱完成清理。"""
        if await self.runs.stop_requested(job):
            return None
        execution = asyncio.create_task(self.execute(job, payload))
        try:
            while True:
                done, _ = await asyncio.wait({execution}, timeout=0.5)
                if done:
                    return execution.result()
                if await self.runs.stop_requested(job):
                    return None
        finally:
            if not execution.done():
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)

    async def process(self, job: Dispatch, payload: dict):
        """失败时只持久化错误类型，避免把工具异常原文发送到前端。"""
        async def execute_and_publish():
            await self.queue.publish(job, "running", {**job.identity, "status": "running"})
            outcome = await self.execute_until_stopped(job, payload)
            pending, reply, todos = outcome or (None, None, [])
            if outcome is not None and pending is None and reply is None:
                raise RuntimeError("未收到主 Agent 的最终状态。")
            result = {"review": pending.value, "todos": todos} if pending else {"reply": reply, "todos": todos}
            status = await self.runs.finish(job, pending.id if pending else None, result)
            if status == "stopped":
                await self.queue.publish(job, "stopped", {**job.identity, "status": status})
            elif pending:
                await self.queue.publish(job, "waiting_review", {
                    **job.identity, "status": status, "interrupt_id": pending.id, "review": pending.value,
                })
            else:
                await self.queue.publish(job, "done", {**job.identity, "status": status, "reply": reply})
        try:
            await self.queue.run_locked(job.thread_id, execute_and_publish)
        except asyncio.CancelledError:
            await self.runs.fail(job, "worker_stopped")
            raise
        except Exception as error:
            if isinstance(error, APIStatusError) and error.status_code == 402:
                code = "model_balance"
            elif isinstance(error, LockError):
                code = "thread_lock_failed"
            elif isinstance(error, GraphRecursionError):
                code = "recursion_limit"
            elif isinstance(error, ReviewMismatch):
                code = "review_mismatch"
            else:
                code = "execution_error"
            # 记录异常位置，避免输出原始工具参数、文件内容或凭据。
            trace = error.__traceback__
            while trace.tb_next:
                trace = trace.tb_next
            logger.error("执行失败 run_id=%s error=%s function=%s line=%s", job.run_id,
                         type(error).__name__, trace.tb_frame.f_code.co_name, trace.tb_lineno)
            await self.runs.fail(job, code)
            row = await self.runs.get(job.run_id)
            if row["status"] == "stopped":
                await self.queue.publish(job, "stopped", {**job.identity, "status": "stopped"})
                return
            message = failure_message(code)
            await self.queue.publish(job, "error", {
                **job.identity, "status": row["status"], "message": message,
            })

    async def close(self):
        for task in self._background_jobs:
            task.cancel()
        await asyncio.gather(*self._background_jobs, return_exceptions=True)


@asynccontextmanager
async def load_agent(runs: RunStore, queue: RunQueue):
    async with AsyncExitStack() as stack:
        graph = await enter_agent(stack)
        loader = AgentLoader(graph, runs, queue)
        stack.push_async_callback(loader.close)
        yield loader
