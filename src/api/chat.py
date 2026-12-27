"""本地 Web 服务只提交任务并转发 Worker 的事件。"""

import logging
from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from langchain.agents.middleware.human_in_the_loop import Decision
from langchain.agents.middleware.todo import WriteTodosInput
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import LockError, RedisError
from src.agent.backends.task_summaries import RedisTaskSummaries

from src.agent.backends.runs import Dispatch, RunConflict, failure_message

logger = logging.getLogger(__name__)
router = APIRouter(tags=["聊天与审核"])


class ChatRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    message: str = Field(min_length=1)
    thread_id: UUID | None = None


class FollowupRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    message: str = Field(min_length=1)


@router.post("/threads/{thread_id}/followups", status_code=202)
async def enqueue_followup(thread_id: UUID, request: FollowupRequest, http: Request):
    """同一会话的追加消息持久化排队，避免等待当前执行持有的会话锁。"""
    runs = http.app.state.runs
    try:
        summaries = RedisTaskSummaries(http.app.state.queue.redis, thread_id.hex)
        if await summaries.redis.exists(summaries.deleted_key):
            raise HTTPException(409, "会话已删除，请新建会话。")
        job = await runs.create(thread_id.hex, request.message, enqueue=True)
    except RedisError as error:
        raise HTTPException(503, "会话服务暂时不可用，请稍后重试。") from error
    await submit(http, job)
    return {**job.identity, "status": "queued", "question": request.message}


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interrupt_id: str = Field(min_length=1)
    run_id: UUID | None = None
    decision: Decision

    def validate_decision(self):
        if self.decision["type"] != "edit":
            return
        action = self.decision["edited_action"]
        if action["name"] != "write_todos":
            raise HTTPException(422, "只能编辑待办方案。")
        try:
            WriteTodosInput.model_validate(action["args"])
        except ValidationError as error:
            raise HTTPException(422, "待办清单格式错误。") from error


async def submit(http: Request, job: Dispatch) -> Dispatch:
    try:
        await http.app.state.queue.enqueue(job)
    except RedisError as error:
        # 输入已经提交，Worker 会在队列空闲时从 PostgreSQL 补领。
        logger.warning("Redis 通知失败，等待 Worker 补领 run_id=%s error=%s", job.run_id, type(error).__name__)
    return job


async def chat_job(request: ChatRequest, http: Request) -> Dispatch:
    thread_id = (request.thread_id or uuid4()).hex
    try:
        # 运行中的会话直接在 Redis 拦截。排队和审核状态由数据库约束兜底。
        if request.thread_id is not None and await http.app.state.queue.thread_busy(thread_id):
            raise HTTPException(409, "该会话正在执行，请稍后再试。")
        async def create():
            summaries = RedisTaskSummaries(http.app.state.queue.redis, thread_id)
            if await summaries.redis.exists(summaries.deleted_key):
                raise RunConflict("会话已删除，请新建会话。")
            return await http.app.state.runs.create(thread_id, request.message)

        job = await http.app.state.queue.run_locked(thread_id, create)
    except LockError as error:
        raise HTTPException(409, "该会话正在执行，请稍后再试。") from error
    except RedisError as error:
        raise HTTPException(503, "会话锁服务暂时不可用，请稍后重试。") from error
    except RunConflict as error:
        raise HTTPException(409, str(error)) from error
    return await submit(http, job)


async def interrupt_job(thread_id: UUID, request: FollowupRequest, http: Request) -> Dispatch:
    try:
        job = await http.app.state.runs.interrupt(thread_id.hex, request.message)
    except RunConflict as error:
        raise HTTPException(409, str(error)) from error
    return await submit(http, job)


async def promote_job(thread_id: UUID, run_id: UUID, http: Request) -> Dispatch:
    try:
        job = await http.app.state.runs.promote(thread_id.hex, run_id.hex)
    except RunConflict as error:
        raise HTTPException(409, str(error)) from error
    return await submit(http, job)


async def review_job(thread_id: UUID, request: ReviewRequest, http: Request) -> Dispatch:
    request.validate_decision()
    try:
        job = await http.app.state.runs.resume(
            thread_id.hex, request.interrupt_id, request.run_id.hex if request.run_id else None, request.decision,
        )
    except RunConflict as error:
        raise HTTPException(409, str(error)) from error
    return await submit(http, job)


@router.post("/threads/{thread_id}/runs/{run_id}/stop")
async def stop_run(thread_id: UUID, run_id: UUID, http: Request):
    try:
        job, status = await http.app.state.runs.request_stop(thread_id.hex, run_id.hex)
    except RunConflict as error:
        raise HTTPException(409, str(error)) from error
    data = {**job.identity, "status": status}
    if status == "stopped":
        try:
            await http.app.state.queue.publish(job, "stopped", data)
        except RedisError:
            logger.warning("停止事件发布失败，run_id=%s", job.run_id)
    return data


async def stream_response(http: Request, job: Dispatch) -> AsyncIterator[ServerSentEvent]:
    """从头读取本次入队对应的事件流。断开 SSE 不会取消 Worker 执行。"""
    yield ServerSentEvent(event="queued", data={**job.identity, "status": "queued"})
    last_id = "0-0"
    terminal_status = None
    try:
        while True:
            events = await http.app.state.queue.read(job, last_id)
            if not events:
                row = await http.app.state.runs.get(job.run_id)
                if row is None or row["status"] == "stopped":
                    yield ServerSentEvent(event="stopped", data={**job.identity, "status": "stopped"})
                    return
                if row["status"] == "failed":
                    yield ServerSentEvent(event="error", data={
                        **job.identity, "status": "failed", "message": failure_message(row["error_code"]),
                    })
                    return
                if row["status"] in ("completed", "waiting_review"):
                    # Worker 先写数据库再发布终态，允许下一次 XREAD 收到最后的事件。
                    if terminal_status == row["status"]:
                        yield ServerSentEvent(event="error", data={
                            **job.identity, "status": row["status"], "message": "事件流已中断，请查询任务状态。",
                        })
                        return
                    terminal_status = row["status"]
            for last_id, name, data in events:
                yield ServerSentEvent(event=name, data=data, id=last_id)
                if name in ("done", "waiting_review", "stopped", "error"):
                    return
    except RedisError:
        yield ServerSentEvent(event="error", data={
            **job.identity, "message": "事件流连接中断，请查询任务状态。",
        })


@router.post("/chat/stream", response_class=EventSourceResponse)
async def chat_stream(http: Request, job: Annotated[Dispatch, Depends(chat_job)]) -> AsyncIterator[ServerSentEvent]:
    async for event in stream_response(http, job):
        yield event


@router.post("/threads/{thread_id}/interrupt/stream", response_class=EventSourceResponse)
async def interrupt_stream(http: Request, job: Annotated[Dispatch, Depends(interrupt_job)]) -> AsyncIterator[ServerSentEvent]:
    async for event in stream_response(http, job):
        yield event


@router.post("/threads/{thread_id}/runs/{run_id}/interrupt/stream", response_class=EventSourceResponse)
async def promote_stream(http: Request, job: Annotated[Dispatch, Depends(promote_job)]) -> AsyncIterator[ServerSentEvent]:
    async for event in stream_response(http, job):
        yield event


@router.post("/threads/{thread_id}/review/stream", response_class=EventSourceResponse)
async def review_stream(http: Request, job: Annotated[Dispatch, Depends(review_job)]) -> AsyncIterator[ServerSentEvent]:
    async for event in stream_response(http, job):
        yield event
