from langchain_core.messages import ToolMessage
from langfuse.langchain import CallbackHandler
from langgraph.errors import GraphBubbleUp

from src.agent.middleware.tool_errors import normalize_tool_error


class SafeCallbackHandler(CallbackHandler):
    """工具回调早于中间件返回。只清理发给 Langfuse 的错误副本，保留原始执行流程。"""

    def on_tool_end(self, output, **kwargs):
        if isinstance(output, ToolMessage):
            output = normalize_tool_error(output, output.name or "")
        return super().on_tool_end(output, **kwargs)

    def on_tool_error(self, error, **kwargs):
        if not isinstance(error, GraphBubbleUp):
            error = RuntimeError(f"工具执行失败（{type(error).__name__}）")
        return super().on_tool_error(error, **kwargs)

    def on_chain_error(self, error, **kwargs):
        # 工具异常向上传播时，父节点也会记录异常信息。
        if not isinstance(error, GraphBubbleUp):
            error = RuntimeError(f"节点执行失败（{type(error).__name__}）")
        return super().on_chain_error(error, **kwargs)
