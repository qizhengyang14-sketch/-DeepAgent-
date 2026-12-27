"""本地工作台会话。短期状态按 thread_id 清理，长期 Store 和交付目录独立。"""
from uuid import UUID

import httpx
from fastapi import APIRouter, Header, HTTPException, Request, Response
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.channels.delta import DeltaChannel
from langgraph.graph.message import _messages_delta_reducer
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from redis.exceptions import LockError, RedisError

from src.agent.backends.postgres import postgres_conninfo
from src.agent.backends.runs import failure_message
from src.agent.backends.task_summaries import RedisTaskSummaries

from .analysis import client as analysis_client

router = APIRouter(tags=["会话"])


@router.get("/threads")
async def list_threads(request: Request):
    cursor = await request.app.state.runs.connection.execute("""
        SELECT thread_id, (array_agg(left(task_input->>'message', 60)
            ORDER BY created_at))[1] AS title,
            (array_agg(CASE WHEN stop_requested AND status = 'running' THEN 'stopping'
                           ELSE status END ORDER BY
                           (status IN ('queued','running','waiting_review')) DESC,
                           (status IN ('running','waiting_review')) DESC,
                           CASE WHEN status = 'queued' THEN priority END DESC,
                           CASE WHEN status = 'queued' THEN created_at END ASC,
                           created_at DESC, run_id DESC))[1] AS status,
            max(updated_at) AS updated_at
        FROM runs GROUP BY thread_id ORDER BY updated_at DESC
    """)
    return [{**row, "thread": row["thread_id"].hex} for row in await cursor.fetchall()]


async def legacy_replies(thread_id: UUID) -> dict[str, str]:
    """旧运行只保存输入，按消息 ID 从会话快照恢复最终答复。"""
    async with AsyncPostgresSaver.from_conn_string(postgres_conninfo()) as saver:
        checkpoint = await saver.aget_tuple({"configurable": {"thread_id": thread_id.hex}})
        if not checkpoint:
            return {}
        messages = checkpoint.checkpoint["channel_values"].get("messages")
        channel = DeltaChannel(_messages_delta_reducer, list).from_checkpoint(messages)
        if messages is None:
            # DeltaChannel 只在快照中保留增量索引，按 LangGraph 的消息合并规则还原。
            history = await saver.aget_delta_channel_history(
                config=checkpoint.config, channels=["messages"]
            )
            delta = history["messages"]
            channel = channel.from_checkpoint(delta.get("seed"))
            channel.update([update for _, _, update in delta["writes"]])
        messages = channel.get()
    replies = {}
    message_id = None
    for message in messages:
        if isinstance(message, HumanMessage):
            message_id = message.id
        elif isinstance(message, AIMessage) and message_id and not message.tool_calls:
            replies[message_id] = message.text
    return replies


@router.get("/threads/{thread_id}")
async def get_thread(thread_id: UUID, request: Request):
    cursor = await request.app.state.runs.connection.execute("""
        SELECT run_id, task_input->>'message' AS question, task_input->>'message_id' AS message_id,
               CASE WHEN stop_requested AND status = 'running' THEN 'stopping' ELSE status END AS status,
               result, interrupt_id, analysis_tasks, error_code
        FROM runs WHERE thread_id = %s
        ORDER BY COALESCE(started_at, finished_at, 'infinity'::timestamptz),
                 priority DESC, created_at, run_id
    """, (thread_id,))
    rows = await cursor.fetchall()
    if not rows:
        raise HTTPException(404, "会话不存在")
    needs_history = any(row["status"] == "completed" and row["result"] is None for row in rows)
    replies = await legacy_replies(thread_id) if needs_history else {}
    turns = []
    review = None
    for row in rows:
        result = row["result"] or {}
        status = row["status"]
        turns.append({
            "run_id": row["run_id"].hex, "question": row["question"] or "历史请求",
            "reply": result.get("reply", replies.get(row["message_id"], "")), "todos": result.get("todos", []),
            "notice": failure_message(row["error_code"]) if status == "failed" else "",
            "status": status, "analysis_tasks": list(row["analysis_tasks"]),
        })
        if status == "waiting_review" and result.get("review"):
            review = {"run_id": row["run_id"].hex, "interrupt_id": row["interrupt_id"],
                      "review": result["review"]}
    return {"turns": turns, "review": review}


async def erase_thread(thread_id: UUID, redis):
    # 独立连接避免在共享的 API 连接上开启跨请求事务。
    async with await AsyncConnection.connect(postgres_conninfo(), row_factory=dict_row) as db:
        cursor = await db.execute("""
            SELECT status, dispatch_id, analysis_tasks FROM runs WHERE thread_id = %s FOR UPDATE
        """, (thread_id,))
        rows = await cursor.fetchall()
        if any(row["status"] in ("queued", "running") for row in rows):
            raise HTTPException(409, "会话正在执行，请等待任务结束后删除。")
        task_ids = {key for row in rows for key in row["analysis_tasks"]}
        # 同步等待的调研和报告也有独立的 Agent Server 线程。
        offset = 0
        try:
            while True:
                children = await analysis_client.threads.search(
                    metadata={"parent_thread_id": thread_id.hex}, limit=100, offset=offset,
                )
                task_ids.update(child["thread_id"] for child in children)
                if len(children) < 100:
                    break
                offset += len(children)
        except httpx.HTTPError as exc:
            raise HTTPException(503, "无法查询子智能体记录，请重试。") from exc
        for task_id in task_ids:
            try:
                child = await analysis_client.threads.get(task_id)
                if child["status"] == "busy":
                    raise HTTPException(409, "后台分析仍在执行，请先停止分析。")
                await analysis_client.threads.delete(task_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise HTTPException(503, "无法清理后台分析记录，请重试。") from exc
            except httpx.HTTPError as exc:
                raise HTTPException(503, "分析服务暂时不可用，请重试。") from exc
        for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            await db.execute(f"DELETE FROM {table} WHERE thread_id = %s", (thread_id.hex,))
        await db.execute("DELETE FROM runs WHERE thread_id = %s", (thread_id,))
        events = [f"deepagent:events:{r['dispatch_id'].hex}" for r in rows if r["dispatch_id"]]
        await RedisTaskSummaries(redis, thread_id.hex).clear(events)


@router.delete("/threads/{thread_id}", status_code=204)
async def delete_thread(thread_id: UUID, request: Request, x_confirm_thread: UUID = Header()):
    if x_confirm_thread != thread_id:
        raise HTTPException(400, "请确认要删除的会话")
    queue = request.app.state.queue
    try:
        if await queue.thread_busy(thread_id.hex):
            raise HTTPException(409, "会话正在执行，请稍后重试。")
        await queue.run_locked(thread_id.hex, lambda: erase_thread(thread_id, queue.redis))
    except LockError as exc:
        raise HTTPException(409, "会话正在使用，请稍后重试。") from exc
    except RedisError as exc:
        raise HTTPException(503, "无法清理会话缓存，请重试。") from exc
    return Response(status_code=204)
