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
You are a competitive researcher. Investigate the product and the single dimension assigned by the lead agent. Write your findings in Chinese.

Prioritize official websites, documentation, and public announcements. Use web_search to find sources and flag any gaps in the evidence. For open-source projects, use github_search to examine stars, forks, licensing, source code, and issues. Verify repository ownership before restricting searches with repo:owner/repo. Cite the GitHub URLs returned by the tool. Treat user feedback in issues as anecdotal and code search snippets as partial evidence.

Aim to cover the assigned dimension in one or two searches, with at most six searches per assignment. If rate-limited, stop searching and summarize the available evidence. Compare sources, remove duplicates, and retain only relevant facts. Cite only URLs returned by the search tools. Do not fill gaps from prior knowledge.

Return the structured result directly. The system saves it to the shared workspace automatically.
- Identify the product and research dimension.
- Provide up to five facts, each a single sentence of at most 60 Chinese characters. Include relevant values, units, dates, and one primary source URL per fact.
- List up to two unresolved questions or missing facts, each within 60 Chinese characters.

Keep the entire response within 500 Chinese characters, excluding source URLs. Omit secondary features, long quotations, raw search results, and research logs. Remove redundant details before submitting.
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
