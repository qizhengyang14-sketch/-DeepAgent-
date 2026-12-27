from deepagents import create_deep_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import ToolMessage

from config import ENABLE_TAVILY, RESEARCH_MODEL_LIMIT, RESEARCH_TOOL_LIMIT, RESEARCH_SEARCH_LIMIT, RESEARCH_SUMMARY_AFTER
from src.agent.backends.workspace import create_workspace_backend
from src.agent.model import model
from src.agent.tools.github_search import github_search
from src.agent.tools.search import web_search
from src.agent.tools.tavily_search import tavily_extract, tavily_search

from src.agent.middleware.publish_research_result import ResearchResult, publish_research_result
from src.agent.middleware.call_limits import call_limits
from src.agent.middleware.tool_errors import ToolErrorMiddleware


class ResearchBudgetMiddleware(AgentMiddleware):
    """为结构化交付预留模型调用次数，遇到限流时结束检索。"""

    async def awrap_model_call(self, request, handler):
        state = request.state
        limited = any(
            isinstance(message, ToolMessage)
            and message.name in {"web_search", "github_search", "tavily_search", "tavily_extract"}
            and message.status == "error"
            and "HTTP 429" in message.text
            for message in state["messages"]
        )
        if (limited or state.get("tool_call_count", 0) >= RESEARCH_SEARCH_LIMIT
                or state.get("run_model_call_count", 0) >= RESEARCH_SUMMARY_AFTER):
            # ToolStrategy 会自动绑定 ResearchResult，移除普通工具后只能提交结构化结果。
            request = request.override(tools=[])
        return await handler(request)


backend = create_workspace_backend()


researcher = create_deep_agent(
    name="researcher",
    model=model,
    backend=backend,
    system_prompt="""
你是一名专业的竞品调研员。
根据主智能体分配的产品和调研维度，使用网页搜索工具收集资料。
优先使用产品官网、官方文档和公开发布的信息。
使用 web_search 查找官网、官方文档和公开资讯。核验关键结论时，优先引用官方来源，证据不足时标注信息缺口。
调研开源项目时，优先使用 github_search 查询官方仓库的 Star、Fork、License、源码和 Issues。
先确认仓库归属，再使用 repo:owner/repo 限定检索范围，引用实际返回的 GitHub 链接。
Issues 中的用户反馈应注明为个案；代码搜索返回的是匹配片段，无法确认的细节列为信息缺口。

每次调研最多使用六次搜索，优先用一至两次查询覆盖当前维度。遇到限流时立即整理已有证据。
只引用搜索工具实际返回的链接。无法核实的内容写入信息缺口，不得依据既有知识补写。
在子智能体内部筛选、去重和交叉核验搜索结果，只保留与当前调研任务直接相关的信息。
最终返回给主智能体的内容必须符合以下格式：
- 产品及调研任务。
- 核心结论：最多 5 条，每条只有一句话（不超过 60 个中文字符），保留关键数值、单位和时间（如适用），并附一个主要来源链接。
- 信息缺口：明确说明未查到或无法核实的数据。

严格按照结构化输出格式返回，信息缺口最多两条，每条不超过 60 个中文字符。
结构化调研资料的共享文件由程序自动保存，请直接完成结构化输出。
禁止展开子段落、列举次要功能、引用网页全文、返回完整搜索结果或调研过程日志。
正文不得超过 500 个中文字符（来源链接不计入字数）；输出前检查并删除冗余信息。
""",
    tools=[web_search, github_search, *([tavily_search, tavily_extract] if ENABLE_TAVILY else [])],
    middleware=[
        # 将搜索故障转换为脱敏的工具错误，便于更换来源。
        ToolErrorMiddleware(),
        *call_limits(models=RESEARCH_MODEL_LIMIT, tools=RESEARCH_TOOL_LIMIT),
        ResearchBudgetMiddleware(),
        # 调研结束后将结构化结果保存为 JSON，并把核心结论和文件路径交给主 Agent。
        publish_research_result,
    ],
    response_format=ToolStrategy(ResearchResult),
)
