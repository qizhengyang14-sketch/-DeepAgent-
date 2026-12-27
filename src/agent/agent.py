import argparse
import asyncio
import logging
import sys
from contextlib import AsyncExitStack
from uuid import uuid4

from langchain_core.messages import HumanMessage
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from src.agent.agent_runtime.session import enter_agent, invoke_turn
from src.agent.backends.workspace import MemoryContext
from src.agent.middleware.task_compaction import BackgroundTaskCompaction
from src.agent.middleware.tracing import SafeCallbackHandler
from src.agent.model import model


async def read_message() -> str:
    """读取一条用户消息，支持多行粘贴。"""
    message = (await asyncio.to_thread(input, "你：")).strip()
    if message != "/paste":
        return message
    print("请粘贴多行内容，最后单独输入 /end 提交。", flush=True)
    lines = []
    while True:
        line = await asyncio.to_thread(input)
        if line.strip() == "/end":
            return "\n".join(lines).strip()
        lines.append(line)


async def edit_todos(todos: list[dict]) -> list[dict]:
    """逐行输入替换清单，保留未改动条目的状态。"""
    print("逐行输入修改后的完整清单，输入 /end 提交。留空提交可清空清单。", flush=True)
    statuses = {item["content"]: item["status"] for item in todos}
    edited = []
    while True:
        content = (await asyncio.to_thread(input, "待办：")).strip()
        if content == "/end":
            return edited
        if content:
            edited.append({"content": content, "status": statuses.get(content, "pending")})


async def review_plan(request: dict) -> dict | None:
    """展示官方 HITLRequest，构造 Command(resume=...) 接受的 HITLResponse。"""
    action = request["action_requests"][0]
    todos = action["args"]["todos"]
    statuses = {"pending": "待执行", "in_progress": "进行中", "completed": "已完成"}
    if action.get("description"):
        print(action["description"], flush=True)
    print("\n请确认本次待办方案", flush=True)
    for index, todo in enumerate(todos, 1):
        print(f"  {index}. [{statuses[todo['status']]}] {todo['content']}", flush=True)
    if not todos:
        print("  清空待办列表", flush=True)

    while True:
        prompt = "确认 [approve] / 编辑 [edit] / 拒绝 [reject] / 代答 [respond] / 暂停 [/exit]："
        choice = (await asyncio.to_thread(input, prompt)).strip().lower()
        if choice == "/exit":
            return None
        if choice == "approve":
            return {"decisions": [{"type": "approve"}]}
        if choice == "edit":
            edited = await edit_todos(todos)
            replacement = {"name": "write_todos", "args": {"todos": edited}}
            return {"decisions": [{"type": "edit", "edited_action": replacement}]}
        if choice in {"reject", "respond"}:
            prompt = "拒绝原因（可留空）：" if choice == "reject" else "代替工具返回的内容："
            message = (await asyncio.to_thread(input, prompt)).strip()
            if message or choice == "reject":
                return {"decisions": [{"type": choice, "message": message}]}


async def chat(thread_id: str | None = None):
    thread_id = thread_id or uuid4().hex
    config = {"configurable": {"thread_id": thread_id}}

    async with AsyncExitStack() as stack:
        graph = await enter_agent(stack)
        context = MemoryContext()
        compaction = BackgroundTaskCompaction(
            model.with_config(callbacks=[SafeCallbackHandler()], metadata={"langfuse_session_id": thread_id}),
        )
        stack.push_async_callback(compaction.close)
        print(f"主 Agent 会话：{thread_id}", flush=True)
        print("输入消息开始对话，输入 /paste 粘贴多行消息，输入 /exit 退出。", flush=True)

        try:
            # 重启后用同一 thread_id 继续审核，避免把决定当作新的用户消息。
            pending = (await graph.aget_state(config)).interrupts
            while True:
                if pending:
                    actions = pending[0].value.get("action_requests", [])
                    if len(pending) != 1 or len(actions) != 1 or actions[0]["name"] != "write_todos":
                        raise RuntimeError("当前会话存在无法由命令行处理的中断。")
                    decision = await review_plan(pending[0].value)
                    if decision is None:
                        print(f"审核已暂停，使用 --thread-id {thread_id} 继续。", flush=True)
                        break
                    request = Command(resume=decision)
                else:
                    message = await read_message()
                    if message == "/exit":
                        break
                    if not message:
                        continue
                    request = HumanMessage(content=message, id=uuid4().hex)

                try:
                    result = await invoke_turn(graph, compaction, config, context, request)
                except GraphRecursionError:
                    print("本轮已达到图执行步数上限，已停止执行。可以继续输入新消息。", flush=True)
                    pending = ()
                    continue
                pending = result.get("__interrupt__", ())
                if not pending:
                    print(f"\nAgent：{result['messages'][-1].text}\n", flush=True)
        except (EOFError, KeyboardInterrupt):
            pass


if __name__ == "__main__":
    # 仅显示工具计时信息，其他模块沿用默认日志级别。
    logging.basicConfig(format="%(message)s")
    logging.getLogger("src.agent.middleware.call_limits").setLevel(logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--thread-id", help="继续已保存的主 Agent 会话")
    args = parser.parse_args()
    if sys.platform == "win32":
        # Psycopg 的异步连接需要 Windows Selector 事件循环。
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(chat(args.thread_id))
