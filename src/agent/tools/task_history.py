import json
from typing import Annotated, NotRequired, TypedDict
from uuid import uuid4

from langchain.tools import ToolRuntime, tool
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import InjectedToolArg
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class TaskHistoryRecord(TypedDict):
    start_id: str
    end_id: str
    request: str
    reports: list[str]
    artifact_paths: list[str]
    # 归属判断完成后，按原始顺序记录属于本任务的消息，允许跨越其他任务。
    message_ids: NotRequired[list[str]]
    summary: NotRequired[str]


class HistoryToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # LangChain 在校验前注入运行时，模型只看见业务参数。
    runtime: Annotated[object, InjectedToolArg] = Field(default=None, exclude=True)


class ListTasksInput(HistoryToolInput):
    query: str | None = Field(default=None, description="按原始请求或产物路径搜索，省略时列出所有已登记任务")
    offset: int = Field(default=0, ge=0, strict=True, description="列表翻页时传上一页的 next_offset")
    limit: int = Field(default=5, ge=1, le=10, strict=True, description="每页最多返回的任务数")


@tool(args_schema=ListTasksInput)
def list_tasks(runtime: ToolRuntime, query: str | None = None, offset: int = 0, limit: int = 5) -> dict:
    """查询当前会话已登记的调研任务，返回任务 ID、请求摘录和产物路径。列表翻页保留 query，使用 next_offset。"""
    keyword = (query or "").strip().casefold()
    history: dict[str, TaskHistoryRecord] = runtime.state.get("task_history") or {}
    tasks = [
        (key, record) for key, record in reversed(history.items())
        if not keyword or keyword in record["request"].casefold()
        or any(keyword in path.casefold() for path in record["artifact_paths"])
    ]
    page = tasks[offset:offset + limit]
    return {
        "tasks": [
            {"task_id": key, "request": record["request"][:400], "artifact_paths": record["artifact_paths"]}
            for key, record in page
        ],
        "next_offset": offset + len(page) if offset + len(page) < len(tasks) else None,
    }


class TaskHistoryInput(HistoryToolInput):
    """首次按任务 ID 读取原文，续读只传上一页的 next_cursor。"""

    task_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = Field(
        default=None, description="首次读取必填，来自任务摘要或 list_tasks。新游标续读时省略"
    )
    offset: int = Field(default=0, ge=0, strict=True, description="旧版原文偏移从 0 开始，按序号定位请用 message_number")
    limit: int = Field(default=5, ge=1, le=10, strict=True, description="首选每页条数，新游标自动沿用上一页的值")
    char_offset: int = Field(default=0, ge=0, strict=True, description="旧版字符偏移，从 0 开始。按第几个字符定位请用 character_number")
    message_number: int | None = Field(default=None, ge=1, strict=True, description="从第几条消息起读，从 1 开始")
    character_number: int | None = Field(default=None, ge=1, strict=True, description="从首条消息的第几个字符起读，从 1 开始")
    subagents: list[str] | None = Field(default=None, description="首次读取时筛选子 Agent，新游标自动沿用")
    query: str | None = Field(default=None, description="筛选指定任务的消息正文和工具调用，新游标自动沿用")
    cursor: str | None = Field(
        default=None, pattern=r"^(?:history-[0-9a-f]{32}|[0-9]{1,12}:[0-9]{1,12})$",
        description="续读时只传原样复制的 next_cursor。旧格式如 9:347 还需提供 task_id",
    )

    @model_validator(mode="after")
    def check_scope(self):
        numbered = self.message_number is not None or self.character_number is not None
        if numbered and (self.cursor or self.offset or self.char_offset):
            raise ValueError("按序号定位时只用 message_number 和 character_number。")
        if self.cursor and (self.offset or self.char_offset):
            raise ValueError("使用 cursor 时无需再传偏移量。")
        if self.task_id is None and self.cursor is None:
            raise ValueError("首次读取请传 task_id，续读请传 cursor。查找任务请调用 list_tasks。")
        if self.task_id is None and self.cursor and ":" in self.cursor:
            raise ValueError("旧式游标需要 task_id。")
        return self


def _previous_page(cursor: str, state) -> dict | None:
    """从当前会话的工具消息恢复上一页，避免重复查询时丢失筛选条件。"""
    for message in reversed(state.get("messages", [])):
        if not isinstance(message, ToolMessage) or message.name != "read_task_history":
            continue
        try:
            page = json.loads(message.text)
        except ValueError:
            continue
        if isinstance(page, dict) and page.get("next_cursor") == cursor and page.get("task_id"):
            return page
    return None


def message_index(messages, message_id: str) -> int | None:
    return next((index for index, message in enumerate(messages) if message.id == message_id), None)


def task_messages(messages, record: TaskHistoryRecord):
    """按任务归属取原文。旧 checkpoint 只有起止 ID，沿用连续区间。"""
    ids = record.get("message_ids")
    if ids is not None:
        wanted = set(ids)
        selected = [message for message in messages if message.id in wanted]
        if [message.id for message in selected] != ids:
            return None
        return selected
    start = message_index(messages, record["start_id"])
    end = message_index(messages, record["end_id"])
    if start is None or end is None or end < start:
        return None
    return messages[start:end + 1]


def task_delegations(messages) -> dict[str, str]:
    """通过调用 ID 关联 task 的委派对象和工具返回。"""
    return {
        call["id"]: call["args"].get("subagent_type")
        for message in messages if isinstance(message, AIMessage)
        for call in message.tool_calls if call["name"] == "task" and call.get("id")
    }


def _message_text(message) -> str:
    if isinstance(message, AIMessage) and message.tool_calls:
        return message.text + "\n工具调用：" + json.dumps(message.tool_calls, ensure_ascii=False)
    return message.text


@tool(args_schema=TaskHistoryInput)
def read_task_history(
    runtime: ToolRuntime,
    task_id: str | None = None,
    offset: int = 0,
    limit: int = 5,
    char_offset: int = 0,
    subagents: list[str] | None = None,
    query: str | None = None,
    cursor: str | None = None,
    message_number: int | None = None,
    character_number: int | None = None,
) -> dict:
    """读取指定任务原始消息。首次回读用 task_id，未知 ID 时先调用 list_tasks。
    实际条数看 message_count，分页停止原因看 stop_reason，limit 只是每页条数上限。

    原文翻页的完整参数示例为 {"cursor": "history-上一页返回的完整标识"}。
    复制 next_cursor 的原值即可，省略 task_id、limit、subagents、query 和全部位置参数。
    """
    if task_id is None and cursor is None:
        return {"error": "首次读取请传 task_id，续读请传 cursor。查找任务请调用 list_tasks。"}
    if cursor is not None:
        previous = _previous_page(cursor, runtime.state)
        if previous and task_id is not None and previous["task_id"] != task_id:
            return {"error": "续读时请保持上一页的任务 ID 和筛选条件，原样传入 next_cursor。"}
        if ":" in cursor:
            # 历史 checkpoint 中的旧游标只有数值偏移。
            offset, char_offset = map(int, cursor.split(":"))
        elif previous:
            if (subagents is not None and subagents != previous["subagents"]) or (
                query is not None and query != previous["query"]
            ):
                return {"error": "续读时请保持上一页的任务 ID 和筛选条件，原样传入 next_cursor。"}
            task_id = previous["task_id"]
            offset, char_offset = previous["next_offset"], previous["next_char_offset"]
            subagents, query = previous["subagents"], previous["query"]
            limit = previous["limit"]
        else:
            return {"error": "游标无效或已过期，请用任务 ID 重新读取。"}
    elif message_number is not None or character_number is not None:
        offset = (message_number or 1) - 1
        char_offset = (character_number or 1) - 1
    keyword = (query or "").strip().casefold()
    history: dict[str, TaskHistoryRecord] = runtime.state.get("task_history") or {}
    record = history.get(task_id)
    if record is None:
        return {"error": "当前会话找不到该任务，请用 list_tasks 核对任务 ID。"}

    messages = task_messages(runtime.state["messages"], record)
    if not messages:
        return {"error": "当前 checkpoint 中找不到该任务的完整消息范围。"}

    delegations = task_delegations(messages) if subagents else {}
    if subagents:
        messages = [
            message for message in messages if isinstance(message, ToolMessage)
            and delegations.get(message.tool_call_id) in subagents
        ]
    if keyword:
        messages = [message for message in messages if keyword in _message_text(message).casefold()]

    if message_number is not None and offset >= len(messages):
        return {"error": "消息序号超出范围，请检查消息序号和筛选条件。"}
    page = []
    next_offset = offset
    next_char_offset = 0
    remaining = 6000
    for index in range(offset, min(offset + limit, len(messages))):
        if remaining == 0:
            break
        message = messages[index]
        text = _message_text(message)
        position = char_offset if index == offset else 0
        if position > len(text) or (character_number is not None and position == len(text)):
            return {"error": "char_offset 超出消息长度，请使用上一页返回的偏移。"}
        chunk = text[position:position + remaining]
        entry = {"message_id": message.id, "role": message.type, "text": chunk}
        if isinstance(message, ToolMessage):
            entry["tool_call_id"] = message.tool_call_id
            entry["name"] = message.name
            if subagents:
                entry["subagent"] = delegations[message.tool_call_id]
        page.append(entry)
        remaining -= len(chunk)
        if position + len(chunk) < len(text):
            next_offset = index
            next_char_offset = position + len(chunk)
            break
        next_offset = index + 1

    has_more = next_offset < len(messages)
    if not has_more:
        stop_reason = "已读完匹配的消息"
    elif remaining == 0:
        stop_reason = "达到本页 6000 字符上限"
    else:
        stop_reason = "达到本页消息条数上限"
    return {
        "task_id": task_id,
        "messages": page,
        "message_count": len(page),
        "stop_reason": stop_reason,
        "first_message_number": offset + 1 if page else None,
        "first_character_number": char_offset + 1 if page else None,
        "subagents": subagents,
        "query": query,
        "limit": limit,
        "artifact_paths": record["artifact_paths"],
        "next_cursor": f"history-{uuid4().hex}" if has_more else None,
        "next_offset": next_offset if has_more else None,
        "next_char_offset": next_char_offset,
    }
