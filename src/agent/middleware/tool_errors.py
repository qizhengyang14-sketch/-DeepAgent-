import json
import logging
import re

import httpx
import requests
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from opensandbox.exceptions.sandbox import (
    SandboxConnectionException,
    SandboxRateLimitException,
    SandboxReadyTimeoutException,
    SandboxTimeoutException,
    SandboxWakeTimeoutException,
)

from config import MAX_CONSECUTIVE_FAILURES
from src.agent.middleware.call_limits import ToolRunLimitExceeded


logger = logging.getLogger(__name__)


def _repeated_failure(call, messages) -> bool:
    """只检查本轮相同工具和参数的调用。按调用 ID 对应并行工具的结果。"""
    results = {}
    failures = 0
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, ToolMessage):
            results[message.tool_call_id] = message.status
        elif isinstance(message, AIMessage):
            for previous in reversed(message.tool_calls):
                if previous["name"] != call["name"] or previous["args"] != call["args"]:
                    continue
                status = results.get(previous["id"])
                if status is None:
                    continue
                if status != "error":
                    return False
                failures += 1
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    return True
    return False

# 框架的校验错误可能包含完整的工具入参，只向模型返回固定的修正提示。
PARAMETER_HINTS = {
    "list_tasks": "查询任务列表只接受 query、offset 和 limit。offset 从 0 开始，limit 为 1 到 10。读取原文请用 read_task_history。",
    "read_task_history": "首次读取请提供 task_id，未知 ID 时先调用 list_tasks。新游标只传 cursor，旧游标如 9:347 需补上 task_id，保留原游标。按序号定位请用从 1 开始的 message_number 和 character_number。limit 为 1 到 10。",
    "web_search": "请提供非空 query，count 为 1 到 50 的整数。",
    "github_search": "请提供非空 query，count 为 1 到 20 的整数，search_type 为 repositories、code 或 issues。",
    "task": "请检查 subagent_type 和 description，分析任务首行须包含输入和预期成果清单。",
    "save_report": "请提供以一级标题开头的 Markdown 正文。指定路径时请传入完整的 /workspace/ 文件路径。",
}


def _error_hint(name: str, detail: str) -> str:
    """从已知错误中提取类型，避免回传原始异常、请求内容或文件路径。"""
    if detail.startswith("Error invoking tool "):
        return PARAMETER_HINTS.get(name, "请核对工具参数的名称、类型和必填项后重试。")
    if name == "read_task_history":
        if detail.startswith("游标无效"):
            return "游标无效或已过期，请用任务 ID 重新读取。"
        if detail.startswith("消息序号"):
            return "消息序号超出范围，请检查消息序号和筛选条件。"
        if detail.startswith("续读时"):
            return "续读时请保持上一页的任务 ID 和筛选条件，原样传入 next_cursor。"
        if detail.startswith("当前会话找不到"):
            return "当前会话找不到该任务，请用 list_tasks 核对 task_id。"
        if detail.startswith("char_offset"):
            return "字符偏移超出消息长度，请使用上一页的 next_cursor。"
        return "当前 checkpoint 缺少任务消息，请核对任务 ID。"
    if name in {"web_search", "github_search", "tavily_search", "tavily_extract"}:
        if "HTTP 429" in detail or "状态码：429" in detail:
            return "搜索服务限流（HTTP 429），请停止重复请求，整理已有证据并注明缺口。"
        if "额度" in detail or "限额" in detail:
            return "搜索服务达到调用限额，请等待额度恢复或更换来源。"
        if "认证" in detail or "API Key" in detail:
            return "搜索服务认证失败，请检查密钥配置或更换来源。"
        if "搜索条件无效" in detail:
            return "搜索条件无效，请调整关键词和限定条件。"
        status = re.search(r"(?:HTTP |状态码：)([0-9]{3})\b", detail)
        if status:
            return f"搜索服务请求失败（HTTP {status.group(1)}），请检查请求或更换来源。"
        return "搜索服务连接失败或响应无效，请稍后重试或更换来源。"
    if name == "save_report":
        if detail == "报告路径无效。":
            return "请指定 /workspace/ 下的 .md 或 .markdown 文件路径，或省略 report_path 自动命名。"
        if detail == "报告文件已存在。":
            return "报告文件已存在，请使用新文件名或省略 report_path 自动命名。"
        return "报告写入失败，请检查工作区是否可写。"
    if name == "task":
        if detail == "调研已达到调用上限，未获得完整的结构化结果。":
            return "调研达到调用上限，未产出结构化结果。请缩小调研范围或注明缺口。"
        if detail == "调研未取得可核实的来源。":
            return "调研未取得可核实的来源。请注明信息缺口，不要用模型知识代替来源。"
        if detail == "分析文件声明有误":
            return "分析文件声明有误，请检查首行 JSON、输入和成果路径，确保两个列表没有重叠。"
        return "子任务执行失败，请核对任务输入和所需服务后再决定是否重试。"
    return "工具执行失败，请核对输入和工具使用条件。"


def normalize_tool_error(message: ToolMessage, name: str) -> ToolMessage:
    """识别框架错误和项目工具主动返回的错误，保留正常结果及部分成果。"""
    detail = message.text
    if message.status != "error":
        if name not in {"web_search", "github_search", "tavily_search", "tavily_extract", "read_task_history", "save_report", "task"}:
            return message
        try:
            result = json.loads(detail)
        except ValueError:
            return message
        if not isinstance(result, dict) or not (result.get("error") or result.get("status") == "error"):
            return message
        detail = str(result.get("error") or result.get("summary") or "")
    return message.model_copy(update={"status": "error", "content": _error_hint(name, detail)})


class ToolErrorMiddleware(AgentMiddleware):
    """处理可恢复的工具故障。人工暂停、取消和其他程序异常继续由框架处理。"""

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        name = call["name"]
        if _repeated_failure(call, request.state.get("messages", [])):
            return ToolMessage(
                name=name, tool_call_id=call["id"], status="error",
                content=f"相同参数已连续失败 {MAX_CONSECUTIVE_FAILURES} 次，已阻止重复执行。请调整参数、换用其他方法或说明信息缺口。",
            )
        try:
            result = await handler(request)
        except UnicodeDecodeError:
            hint = "工具输出解码失败，请改用 read_file 逐个读取 UTF-8 文件，或缩小搜索范围。"
        except ToolRunLimitExceeded as error:
            hint = str(error)
        except (TimeoutError, httpx.TimeoutException, requests.Timeout, SandboxTimeoutException,
                SandboxReadyTimeoutException, SandboxWakeTimeoutException):
            hint = "工具执行超时，请检查服务状态后重试或更换来源。"
        except (ConnectionError, httpx.NetworkError, requests.ConnectionError, SandboxConnectionException):
            hint = "工具连接失败，请检查服务是否可用或更换来源。"
        except SandboxRateLimitException:
            hint = "沙箱服务达到调用限额，请稍后重试。"
        except (requests.HTTPError, httpx.HTTPStatusError) as error:
            status = error.response.status_code if error.response is not None else None
            if status not in {408, 429, 500, 502, 503, 504}:
                raise
            hint = f"服务暂时不可用（HTTP {status}），请稍后重试或更换来源。"
        else:
            if isinstance(result, ToolMessage):
                return normalize_tool_error(result, name)
            # Deep Agents 的 task 通过 Command 回传子任务结果和状态更新。
            if isinstance(result, Command) and isinstance(result.update, dict):
                messages = result.update.get("messages", [])
                for index, message in enumerate(messages):
                    if isinstance(message, ToolMessage) and message.tool_call_id == call["id"]:
                        messages[index] = normalize_tool_error(message, name)
            return result
        logger.warning("工具执行异常 tool=%s call_id=%s", name, call["id"])
        return ToolMessage(name=name, tool_call_id=call["id"], status="error", content=hint)
