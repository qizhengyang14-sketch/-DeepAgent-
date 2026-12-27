"""管理主 Agent 资源和单轮会话执行。"""

from contextlib import AsyncExitStack

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from src.agent.agent_runtime.graph import create_main_agent
from src.agent.backends.postgres import postgres_memory
from src.agent.backends.workspace import MemoryContext
from src.agent.middleware.task_compaction import TASK_COMPACTION_CONFIG, BackgroundTaskCompaction


async def enter_agent(stack: AsyncExitStack):
    """将主 Agent 依赖交给调用方的退出栈，按进入顺序的逆序释放。"""
    checkpointer, store = await stack.enter_async_context(postgres_memory())
    return create_main_agent(checkpointer=checkpointer, store=store)


async def prepare_turn(
    graph,
    compaction: BackgroundTaskCompaction,
    config: dict,
    message: HumanMessage | Command,
    *,
    snapshot=None,
) -> tuple[dict | Command, dict]:
    """新消息先检查后台摘要，审核恢复直接从原中断点继续。"""
    if isinstance(message, Command):
        return message, config

    if snapshot is None:
        snapshot = await graph.aget_state(config)
    controls = await compaction.prepare(snapshot, message)
    run_config = {
        **config,
        "configurable": {**config["configurable"], TASK_COMPACTION_CONFIG: controls},
    }
    return {"messages": [message]}, run_config


async def invoke_turn(
    graph,
    compaction: BackgroundTaskCompaction,
    config: dict,
    context: MemoryContext,
    message: HumanMessage | Command,
) -> dict:
    """命令行等待整轮执行完成后再展示结果。"""
    inputs, run_config = await prepare_turn(graph, compaction, config, message)
    return await graph.ainvoke(inputs, config=run_config, context=context)
