"""从项目根目录运行 python -B evaluation/run.py。使用独立测试目录和内存 checkpoint。"""
import asyncio
import argparse
import json
import os
import shutil
import sys
import time
import uuid
from dataclasses import asdict
from pathlib import Path

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langfuse import get_client
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command

from cases import CASES, TASK

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parents[1]))
import src.agent.backends.workspace as workspace

parser = argparse.ArgumentParser()
parser.add_argument("--run", default="run01", help="独立评测目录名，已有用例会跳过")
parser.add_argument("cases", nargs="*", help="用例 ID，省略则运行全部")
options = parser.parse_args()
if not options.run.isidentifier():
    parser.error("请使用单个目录名，例如 run02")
SOURCE = workspace.WORKSPACE_DIR
OUT = ROOT / "evaluation" / options.run
WORK = OUT / "workspace"
WORK.mkdir(parents=True, exist_ok=True)
workspace.WORKSPACE_DIR = WORK

from src.agent.agent_runtime.graph import create_main_agent
from src.agent.model import model
from src.agent.backends.postgres import postgres_memory
from src.agent.middleware.task_compaction import (
    BackgroundTaskCompaction, TASK_COMPACTION_CONFIG,
)
from src.agent.middleware.tracing import SafeCallbackHandler

THREAD = "665432f218ac494f982a3c1c0970fad2"


class Usage(BaseCallbackHandler):
    """从实际模型响应读取用量。并行调用分别记录，按会话汇总。"""
    def __init__(self):
        self.started = time.monotonic()
        self.models = []
        self.tools = []
        self.start_times = {}

    def on_llm_end(self, response, *, run_id, **kwargs):
        message = response.generations[0][0].message
        usage = message.usage_metadata or {}
        self.models.append({"at": round(time.monotonic() - self.started, 3),
                            "in": usage.get("input_tokens"), "out": usage.get("output_tokens")})

    def on_tool_start(self, serialized, input_str, *, run_id, **kwargs):
        self.start_times[run_id] = (time.monotonic(), (serialized or {}).get("name"))

    def _finish(self, run_id, output, error):
        start, name = self.start_times.pop(run_id, (time.monotonic(), None))
        item = {"name": name, "seconds": round(time.monotonic() - start, 3), "error": error}
        if name in ("github_search", "web_search") and output is not None:
            try:
                data = json.loads(output.text)
                item["error"] = bool(data.get("error"))
                item["results"] = [
                    {k: v for k, v in r.items() if k in ("name", "url", "stars", "forks", "language", "license", "title")}
                    for r in data.get("results", [])
                ]
            except (AttributeError, ValueError, TypeError):
                pass
        self.tools.append(item)

    def on_tool_end(self, output, *, run_id, **kwargs):
        self._finish(run_id, output, getattr(output, "status", "") == "error")

    def on_tool_error(self, error, *, run_id, **kwargs):
        self._finish(run_id, None, True)


async def fixture():
    async with postgres_memory() as (cp, store):
        graph = create_main_agent(checkpointer=cp, store=store)
        old = (await graph.aget_state({"configurable": {"thread_id": THREAD}})).values
    record = old["task_history"][TASK]
    messages = old["messages"]
    start = next(i for i, m in enumerate(messages) if m.id == record["start_id"])
    end = next(i for i, m in enumerate(messages) if m.id == record["end_id"])
    for path in record["artifact_paths"]:
        relative = path.removeprefix("/workspace/")
        target = WORK / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            shutil.copyfile(SOURCE / relative, target)
    return {"messages": messages[start:end+1], "task_history": {TASK: record},
            "active_task_id": TASK, "task_start_id": record["start_id"],
            "todos": old["todos"]}


def collect(messages):
    calls = {}
    results = {}
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                args = call["args"]
                kind = args.get("subagent_type", call["name"])
                calls[call["id"]] = {"name": kind, "args": args}
        if isinstance(message, ToolMessage):
            results[message.tool_call_id] = message
    for key, call in calls.items():
        result = results.get(key)
        call["status"] = result.status if result else "missing"
        if not result:
            continue
        if call["name"] in ("analysis", "researcher", "report_writer", "read_task_history", "list_tasks"):
            try:
                value = json.loads(result.text)
                if call["name"] == "list_tasks":
                    value = {"next_offset": value.get("next_offset"),
                             "task_ids": [task["task_id"] for task in value["tasks"]]}
                elif call["name"] == "read_task_history":
                    value = {"next_cursor": value.get("next_cursor"), "task_id": value.get("task_id"),
                             "stop_reason": value.get("stop_reason"),
                             "count": value.get("message_count", len(value.get("tasks", value.get("messages", []))))}
                call["result"] = value
            except ValueError:
                call["result"] = result.text[:200]
    return list(calls.values())


async def run(case, baseline):
    sid = uuid.uuid4().hex
    cfg = {"configurable": {"thread_id": sid}, "metadata": {"langfuse_session_id": sid}}
    context = workspace.MemoryContext(user_id=f"eval-{sid}", org_id="evaluation")
    graph = create_main_agent(checkpointer=InMemorySaver(), store=InMemoryStore())
    # 将历史快照放到已完成节点。停在 model 节点会让 prepare 误判为仍在执行。
    await graph.aupdate_state(cfg, baseline, as_node="_ParentNotifierMiddleware.after_agent")
    if (await graph.aget_state(cfg)).next:
        raise RuntimeError("Historical fixture is not idle")
    incoming = HumanMessage(id=uuid.uuid4().hex, content=case.prompt)
    usage = Usage()
    cfg["callbacks"] = [usage]
    comp = BackgroundTaskCompaction(model.with_config(
        callbacks=[SafeCallbackHandler(), usage], metadata={"langfuse_session_id": sid}))
    row = {**asdict(case), "required": case.required, "session": sid, "reviews": []}
    try:
        control = await comp.prepare(await graph.aget_state(cfg), incoming)
        row["boundary"] = bool(control.get("new_task"))
        row["boundary_seconds"] = round(time.monotonic() - usage.started, 3)
        request = {"messages": [incoming]}
        current = {**cfg, "configurable": {**cfg["configurable"], TASK_COMPACTION_CONFIG: control}}
        async with asyncio.timeout(240):
            for _ in range(8):
                result = await graph.ainvoke(request, config=current, context=context)
                pending = result.get("__interrupt__", ())
                if not pending:
                    break
                actions = pending[0].value["action_requests"]
                if len(actions) != 1 or actions[0]["name"] != "write_todos":
                    raise RuntimeError("Unexpected review")
                row["reviews"].append([todo["content"] for todo in actions[0]["args"]["todos"]])
                decision = {"type": "reject", "message": "取消这次任务，停止执行。"} if case.reject else {"type": "approve"}
                request = Command(resume={"decisions": [decision]})
                current = cfg
            else:
                raise RuntimeError("Too many reviews")
        row["response_seconds"] = round(time.monotonic() - usage.started, 3)
        snapshot = await graph.aget_state(cfg)
        if comp.jobs:
            await asyncio.wait(comp.jobs, timeout=125)
            controls = await comp.prepare(snapshot, HumanMessage(id=uuid.uuid4().hex, content="谢谢"))
            row["summary"] = bool(controls.get("summary"))
        else:
            row["summary"] = False
    except Exception as exc:
        row["exception"] = type(exc).__name__
    finally:
        await comp.close()
    snapshot = (await graph.aget_state(cfg)).values
    messages = snapshot.get("messages", [])
    start = next((i+1 for i, m in enumerate(messages) if m.id == incoming.id), len(messages))
    current_messages = messages[start:]
    row["calls"] = collect(current_messages)
    row["reply"] = current_messages[-1].text if current_messages and isinstance(current_messages[-1], AIMessage) else ""
    row["todos"] = [item["status"] for item in snapshot.get("todos", [])]
    row["models"] = usage.models
    row["tools"] = usage.tools
    row["elapsed"] = round(time.monotonic() - usage.started, 3)
    (OUT / f"{case.key}.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    print(case.key, case.intent, row.get("exception", "done"), row["elapsed"],
          len(row["models"]), len(row["tools"]), len(row["reviews"]), flush=True)


async def main():
    baseline = await fixture()
    selected = [c for c in CASES if not options.cases or c.key in options.cases]
    selected = [c for c in selected if not (OUT / f"{c.key}.json").exists()]
    print("planned", len(selected), flush=True)
    semaphore = asyncio.Semaphore(3)
    sandbox = asyncio.Semaphore(1)
    async def schedule(c):
        if "analysis" in c.required:
            async with sandbox, semaphore:
                await run(c, baseline)
        else:
            async with semaphore:
                await run(c, baseline)
    try:
        for case in selected[:1]:
            await schedule(case)
        await asyncio.gather(*(schedule(c) for c in selected[1:]))
    finally:
        await asyncio.to_thread(get_client().flush)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
