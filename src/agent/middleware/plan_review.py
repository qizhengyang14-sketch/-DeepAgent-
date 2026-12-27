from typing import Annotated, NotRequired

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.todo import WriteTodosInput
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.config import get_config
from langgraph.types import Command

from config import RESEARCH_PARALLELISM
from src.agent.middleware.task_compaction import TASK_COMPACTION_CONFIG
from pydantic import ValidationError

from src.agent.backends.workspace import is_report_path


PLAN_INSTRUCTIONS = """用户已给齐数据且只需简单计算时，直接给出算式、结果和单位，无需待办、审核或工具。
例如小规模数据的求和、差值、占比、环比、大小比较和首次反超月份。只读历史、回答已有信息和闲聊也无需计划。
调研、复杂分析、画图、制作表格或报告，以及任何需要委派、执行代码或写入成果文件的任务，都必须先单独调用 write_todos。
先提交方案，等审核成功后再执行，即使只有一步。
首次提交用简短的步骤标题，首项标为 in_progress。每次更新传入完整列表，完成一项就更新状态，
保留原有标题和顺序。只有实际变更方案才修改标题或顺序。每次只调用一次 write_todos。
完成最后一项后，在下一条消息中交付实质结果。"""


class PlanReviewState(AgentState):
    plan_approved: NotRequired[Annotated[bool, PrivateStateAttr]]
    review_declined: NotRequired[Annotated[bool, PrivateStateAttr]]


def _active_plan(state) -> bool:
    """空清单和已结束的清单都不能授权后续任务。"""
    return bool(state.get("plan_approved")) and any(
        item["status"] != "completed" for item in state.get("todos") or []
    )


def _requires_plan(call) -> bool:
    """委派、执行和文件交付必须有已批准的方案。长期记忆单独按原路由处理。"""
    if call["name"] in {"task", "start_async_task", "update_async_task", "execute", "save_report"}:
        return True
    if call["name"] in {"write_file", "edit_file", "delete"}:
        path = call["args"].get("file_path")
        return not isinstance(path, str) or not path.startswith("/memories/")
    return False


def needs_review(request) -> bool:
    """首次提交和内容、顺序变更需要确认。单纯更新状态直接通过。"""
    if request.state.get("review_declined"):
        return False
    # 交给 TodoListMiddleware 拒绝同批多份清单，避免命令行收到多个审核请求。
    messages = request.state.get("messages") or []
    if messages and isinstance(messages[-1], AIMessage):
        if sum(call["name"] == "write_todos" for call in messages[-1].tool_calls) > 1:
            return False
    return _plan_changed(request.state, request.tool_call)


def _plan_changed(state, call) -> bool:
    try:
        proposed = WriteTodosInput.model_validate(call["args"]).todos
    except ValidationError:
        # 无效参数交由工具校验，避免将无法显示的方案交给用户。
        return False
    if not _active_plan(state):
        return True
    previous = state.get("todos") or []
    return [item["content"] for item in previous] != [item["content"] for item in proposed]


def describe_review(call, state, runtime) -> str:
    """给官方审核请求补充原方案和同批工具信息。"""
    lines = []
    if state.get("plan_approved"):
        lines.append("原方案")
        lines.extend(f"  {i}. {item['content']}" for i, item in enumerate(state.get("todos") or [], 1))
    other = [item["name"] for item in state["messages"][-1].tool_calls if item["name"] != "write_todos"]
    if other:
        lines.append("同批工具将跳过，确认方案后由模型重新提交：" + "、".join(other))
    return "\n".join(lines)


PLAN_REVIEW = {
    "write_todos": {
        "allowed_decisions": ["approve", "edit", "reject", "respond"],
        "when": needs_review,
        "description": describe_review,
    }
}


class PlanReviewMiddleware(AgentMiddleware):
    """保留未完成方案的审核状态，并阻止被拒绝或修改的方案带出旧工具调用。"""

    state_schema = PlanReviewState

    def __init__(self):
        super().__init__()
        self.research_parallelism = RESEARCH_PARALLELISM
        if self.research_parallelism < 1:
            raise ValueError("RESEARCH_PARALLELISM 必须是正整数。")

    async def abefore_agent(self, state, runtime):
        controls = get_config().get("configurable", {}).get(TASK_COMPACTION_CONFIG, {})
        if controls.get("after_stop"):
            return {"todos": [], "plan_approved": False, "review_declined": False}
        # 未完成的方案可跨轮继续。拒绝或代答只阻止当前轮，下一轮允许重新提交。
        return {"plan_approved": _active_plan(state), "review_declined": False}

    async def awrap_tool_call(self, request, handler):
        result = await handler(request)
        if request.tool_call["name"] != "write_todos" or not isinstance(result, Command):
            return result
        if not isinstance(result.update, dict) or "todos" not in result.update:
            return result

        result.update["plan_approved"] = any(item["status"] != "completed" for item in result.update["todos"])
        if needs_review(request):
            # 用户的决定通过 Command(resume=...) 传入。将确认结果也明确告知模型。
            for index, message in enumerate(result.update["messages"]):
                if isinstance(message, ToolMessage) and message.tool_call_id == request.tool_call["id"]:
                    result.update["messages"][index] = message.model_copy(update={
                        "content": f"用户已确认当前方案。请直接执行下一步，无需再次询问确认。\n{message.text}"
                    })
        return result

    async def aafter_model(self, state, runtime):
        """在工具节点前补齐被拦截的调用，避免并行调用使用旧方案或绕过审核。"""
        messages = state["messages"]
        index = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], AIMessage)), None)
        if index is None:
            return None
        calls = messages[index].tool_calls
        answered = {msg.tool_call_id for msg in messages[index + 1:] if isinstance(msg, ToolMessage)}
        plans = [call for call in calls if call["name"] == "write_todos"]
        # 官方 HITL 对 reject / respond 返回工具消息，edit 则记录替换参数。
        declined = state.get("review_declined") or any(call["id"] in answered for call in plans)
        edited = state.get("hitl_edited_tool_calls") or {}
        changing = any(call["id"] in edited or _plan_changed(state, call) for call in plans)
        updates = {}
        if declined:
            updates.update(plan_approved=False, review_declined=True)
        skipped = []
        research_count = 0
        for call in calls:
            if call["id"] in answered:
                continue
            if declined and (call["name"] == "write_todos" or _requires_plan(call)):
                reason = "本轮方案未获批准。停止执行，不要再次提交，等待用户的新指示。"
            elif changing and call["name"] != "write_todos":
                reason = "本批包含新方案或变更。请等待 write_todos 生效，再按确认的方案重新调用。"
            elif _requires_plan(call) and not _active_plan(state):
                reason = "执行前必须先单独调用 write_todos 提交待办方案，等待用户确认后再执行。"
            elif call["name"] == "task" and call["args"].get("subagent_type") == "general-purpose":
                reason = "请使用专用子智能体。联网调研必须交给 researcher，缺少证据时标明缺口。"
            elif call["name"] == "task" and call["args"].get("subagent_type") == "researcher":
                research_count += 1
                if research_count <= self.research_parallelism:
                    continue
                reason = f"每批最多并行 {self.research_parallelism} 个调研任务，请在收到本批结果后再提交剩余任务。"
            elif call["name"] in {"write_file", "edit_file"} and is_report_path(call["args"].get("file_path")):
                reason = "请通过 task 委派 report_writer，由它调用 save_report 保存 Markdown 交付物。若方案未包含委派，请先变更方案。"
            else:
                continue
            skipped.append(ToolMessage(name=call["name"], tool_call_id=call["id"], status="error", content=reason))
        if skipped:
            updates["messages"] = skipped
        return updates or None
