"""按主会话查询后台分析任务，结果取自本地 Agent Server。"""
import json
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request
from langgraph_sdk import get_client

from src.agent.backends.workspace import ANALYSIS_SERVER_URL

router = APIRouter(tags=["后台分析"])
client = get_client(url=ANALYSIS_SERVER_URL, timeout=8)


async def task_run(request: Request, thread_id: UUID, task_id: UUID) -> str:
    cursor = await request.app.state.runs.connection.execute("""
        SELECT analysis_tasks ->> %s AS child_run FROM runs
        WHERE thread_id = %s AND analysis_tasks ? %s
        ORDER BY created_at DESC LIMIT 1
    """, (str(task_id), thread_id, str(task_id)))
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "该会话没有此分析任务。")
    return row["child_run"]


@router.get("/threads/{thread_id}/analysis/{task_id}")
async def analysis_status(thread_id: UUID, task_id: UUID, request: Request):
    run_id = await task_run(request, thread_id, task_id)
    try:
        run = await client.runs.get(str(task_id), run_id)
        status = run["status"]
        if status in {"pending", "running"}:
            return {"status": status}
        if status in {"interrupted", "cancelled"}:
            return {"status": "cancelled"}
        if status != "success":
            return {"status": "error", "summary": "后台分析执行失败。"}
        thread = await client.threads.get(str(task_id))
        message = thread["values"]["messages"][-1]
        result = json.loads(message["content"])
        return {
            "status": result["status"],
            "summary": result["summary"],
            "artifacts": [item["file_path"] for item in result.get("artifacts", [])],
            "errors": result.get("errors", []),
        }
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return {"status": "error", "summary": "后台任务记录已失效。"}
        raise HTTPException(503, "分析服务暂时不可用。") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(503, "分析服务暂时不可用。") from exc
    except (KeyError, TypeError, IndexError, ValueError):
        return {"status": "error", "summary": "分析结果格式无效。"}


@router.post("/threads/{thread_id}/analysis/{task_id}/stop")
async def stop_analysis(thread_id: UUID, task_id: UUID, request: Request):
    await task_run(request, thread_id, task_id)
    try:
        # 取消同一分析任务中仍待执行或正在执行的运行。
        runs = await client.runs.list(str(task_id), limit=100)
        for run in runs:
            if run["status"] in {"pending", "running"}:
                await client.runs.cancel(str(task_id), run["run_id"])
    except httpx.HTTPError as exc:
        raise HTTPException(503, "无法停止后台分析，请稍后重试。") from exc
    return {"status": "stopping"}
