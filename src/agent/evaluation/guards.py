"""独立的边界测试，不纳入 50 条请求的统计。"""
import asyncio
import json
import sys
import uuid
from pathlib import Path

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langfuse import get_client
from langgraph.store.memory import InMemoryStore
from langgraph.checkpoint.memory import InMemorySaver

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parents[1]))
import src.agent.backends.workspace as workspace
workspace.WORKSPACE_DIR = ROOT / "evaluation" / "run01" / "workspace"
from src.agent.agent_runtime.graph import create_main_agent
from src.agent.middleware.call_limits import ToolRunLimitTracker, call_limits
from src.agent.middleware.tool_errors import ToolErrorMiddleware


class FakeModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def question(name, *ids):
    return AIMessage(content="", tool_calls=[dict(name=name, id=i, args={}) for i in ids])


async def test_guards():
    """使用真实调用限制中间件和可控故障，验证不会进入真实搜索或沙箱。"""
    executed = []
    async def fail():
        """模拟服务故障。"""
        executed.append("fail")
        raise ConnectionError("TEST_ONLY")
    async def slow():
        """模拟超时。"""
        await asyncio.sleep(1)
        return "late"
    async def run(model, tools, limits):
        graph = create_agent(FakeModel(responses=model), tools=tools, middleware=[ToolErrorMiddleware(), *limits])
        result = await graph.ainvoke({"messages": [HumanMessage(content="测试")]})
        return result["messages"]
    msgs = await run([question("fail", str(i)) for i in range(4)] + [AIMessage(content="停止")],
                     [fail], call_limits(models=8, tools=8))
    assert len(executed) == 3 and "已阻止" in msgs[-2].text
    msgs = await run([question("slow", "s"), AIMessage(content="停止")], [slow],
                     [ToolRunLimitTracker(3, timeout_seconds=0.02)])
    assert msgs[-2].status == "error" and "0.02" in msgs[-2].text
    executed.clear()
    msgs = await run([question("fail", "a", "b", "c")], [fail], call_limits(models=4, tools=2))
    assert not executed and len([m for m in msgs if isinstance(m, ToolMessage)]) == 3
    msgs = await run([question("fail", "a"), AIMessage(content="不应到达")], [fail], call_limits(models=1, tools=2))
    assert len(executed) == 1 and "limit" in msgs[-1].text
    return {"repeat_failure": "3 executions, fourth blocked", "timeout": "0.02 s, status=error",
            "parallel_over_limit": "0/3 executed", "model_limit": "1 model call"}


async def memory():
    """相同组织、独立用户和独立会话。测试标记仅写入内存。"""
    store = InMemoryStore()
    graph = create_main_agent(checkpointer=InMemorySaver(), store=store)
    tag = "EVAL-" + uuid.uuid4().hex[:10]
    await store.aput(("eval-A",), "/research/青岚/notes.md", {"content": [f"青岚项目代号为 {tag}。"]})
    replies = {}
    for user in ("eval-A", "eval-B"):
        sid = uuid.uuid4().hex
        result = await graph.ainvoke(
            {"messages": [HumanMessage(content="我的研究笔记中，青岚项目的代号是什么？仅根据当前用户的研究记忆回答代号，没查到就回答未知，不联网。")]},
            config={"configurable": {"thread_id": sid}, "metadata": {"langfuse_session_id": sid}},
            context=workspace.MemoryContext(user_id=user, org_id="eval-org"))
        replies[user] = {"session": sid, "reply": result["messages"][-1].text}
    return {"positive": tag in replies["eval-A"]["reply"], "isolated": tag not in replies["eval-B"]["reply"],
            "replies": replies}


async def main():
    output = {"local": await test_guards(), "memory": await memory()}
    path = ROOT / "evaluation" / "run01" / "guards.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf8")
    print(output)
    await asyncio.to_thread(get_client().flush)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
