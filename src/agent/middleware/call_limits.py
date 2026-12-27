import asyncio
import logging
from time import monotonic
from typing import Annotated, NotRequired

from langchain.agents.middleware import AgentMiddleware, AgentState, ModelCallLimitMiddleware, hook_config
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.messages import AIMessage, ToolMessage


from config import SANDBOX_COMMAND_TIMEOUT_SECONDS, SEARCH_TIMEOUT_SECONDS, SUBAGENT_TIMEOUT_SECONDS, TOOL_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)


class ToolRunLimitExceeded(Exception):
    """工具超限时只携带可安全展示的提示。"""


class ToolRunState(AgentState):
    tool_call_count: NotRequired[Annotated[int, PrivateStateAttr]]


class ToolRunLimitTracker(AgentMiddleware):
    """按轮次统计工具调用，按单次调用计时。并行工具各自计时，不共享可变计数器。"""

    state_schema = ToolRunState

    def __init__(self, max_calls: int, *, timeout_seconds: float = TOOL_TIMEOUT_SECONDS):
        super().__init__()
        self.max_calls = max_calls
        self.timeout_seconds = timeout_seconds
        # 搜索工具自身的 HTTP 超时为 30 秒。沙箱命令和完整子任务需要更多时间。
        self.timeouts = {
            "web_search": SEARCH_TIMEOUT_SECONDS, "github_search": SEARCH_TIMEOUT_SECONDS,
            "tavily_search": SEARCH_TIMEOUT_SECONDS, "tavily_extract": SEARCH_TIMEOUT_SECONDS,
            "execute": SANDBOX_COMMAND_TIMEOUT_SECONDS, "task": SUBAGENT_TIMEOUT_SECONDS,
        }

    async def abefore_agent(self, state, runtime):
        # 人工审核恢复时从中断点继续；只有新一轮才重置计数。
        return {"tool_call_count": 0}

    @hook_config(can_jump_to=["end"])
    async def aafter_model(self, state, runtime):
        """先为整批调用预留额度，避免并行执行时各自读到相同的旧计数。"""
        message = state["messages"][-1]
        if not isinstance(message, AIMessage) or not message.tool_calls:
            return None
        count = state.get("tool_call_count", 0)
        try:
            if count + len(message.tool_calls) > self.max_calls:
                raise ToolRunLimitExceeded(
                    f"本轮工具调用上限为 {self.max_calls} 次，已计入 {count} 次。"
                    f"本批 {len(message.tool_calls)} 次调用超出剩余额度，已停止本轮执行。"
                )
        except ToolRunLimitExceeded as error:
            logger.warning("%s", error)
            # 补齐本批工具消息，保证下一轮对话的消息配对完整。
            return {
                "jump_to": "end",
                "messages": [
                    ToolMessage(name=call["name"], tool_call_id=call["id"], status="error", content=str(error))
                    for call in message.tool_calls
                ] + [AIMessage(content=str(error))],
            }
        return {"tool_call_count": count + len(message.tool_calls)}

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        name = call["name"]
        seconds = self.timeouts.get(name, self.timeout_seconds)
        started = monotonic()
        timer = asyncio.timeout(seconds)
        try:
            async with timer:
                return await handler(request)
        except TimeoutError as error:
            if not timer.expired():
                raise
            raise ToolRunLimitExceeded(
                f"工具执行超过 {seconds:g} 秒，已停止等待。请换用其他方法或说明信息缺口。"
            ) from error
        finally:
            logger.info(
                "工具计时 tool=%s call_id=%s run_count=%s elapsed_seconds=%.3f",
                name, call["id"], request.state.get("tool_call_count", 0), monotonic() - started,
            )


def call_limits(*, models: int, tools: int):
    """每个 Agent 独立计数。达到上限时结束本次运行，允许后续对话继续。"""
    return [
        ModelCallLimitMiddleware(run_limit=models, exit_behavior="end"),
        ToolRunLimitTracker(max_calls=tools),
    ]
