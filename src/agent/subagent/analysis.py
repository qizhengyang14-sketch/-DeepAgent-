import json

from deepagents import create_deep_agent
from langchain_core.runnables import RunnableConfig
from langgraph.graph import START, END, MessagesState, StateGraph
from langchain_core.messages import AIMessage
from langgraph.errors import GraphRecursionError

from config import ANALYSIS_MODEL_LIMIT, ANALYSIS_TOOL_LIMIT
from src.agent.backends.sandbox_pool import SandboxPool, cold_sandbox
from src.agent.middleware.analysis_workspace import (
    AnalysisWorkspaceMiddleware, parse_analysis_files,
)
from src.agent.middleware.call_limits import call_limits
from src.agent.middleware.tool_errors import ToolErrorMiddleware
from src.agent.model import model


async def run_analysis(state: dict, config: RunnableConfig, *, pool: SandboxPool | None = None) -> dict:
    """为每次分析任务创建独立沙箱，并异步执行子智能体。"""
    try:
        declaration = parse_analysis_files(state["messages"][-1].text)
    except ValueError as error:
        result = {"status": "error", "summary": "分析文件声明有误", "artifacts": [], "errors": [str(error)]}
        return {"messages": [AIMessage(content=json.dumps(result, ensure_ascii=False))]}
    lease = pool.acquire() if pool is not None else cold_sandbox()
    async with lease as item:
        backend = item.backend
        workspace_middleware = AnalysisWorkspaceMiddleware(
            backend, declaration, skills_preloaded=item.skill_version is not None,
        )
        analysis_agent = create_deep_agent(
            name="analysis",
            model=model,
            backend=backend,
            skills=["/skills/"],
            middleware=[
                # 处理沙箱工具的连接和超时错误。
                ToolErrorMiddleware(),
                *call_limits(models=ANALYSIS_MODEL_LIMIT, tools=ANALYSIS_TOOL_LIMIT),
                # 分析前上传 Skills 和任务输入，分析后下载沙箱成果并回传清单。
                workspace_middleware,
            ],
            system_prompt="""
You are a competitive data analyst. Use the facts, sources, and requirements supplied by the lead agent. Analyze data already included in the request directly. Use read_file or Python to inspect uploaded workspace files. If an input is missing, continue with available data when possible and identify the gap.

Write temporary Python scripts in /tmp/ using the file tools. Run them with execute in the sandbox. Install missing dependencies there if necessary. Check dates, units, and measurement definitions before comparing metrics. Explain missing data and any limits on comparability.

The first line of the assignment lists existing input_files and required expected_outputs. Write each deliverable to its exact requested path. For older assignments without a file declaration, use these directories:
- /workspace/analysis/ for data and findings.
- /workspace/charts/ for charts and images.
- /workspace/tables/ for Excel and CSV files.
- /workspace/presentations/ for PowerPoint files.

Generate all requested files together in one script before refining individual charts. Validate dimensions, labels, and file integrity in the script. The system checks and downloads the outputs automatically. Avoid additional previews and repeated zoom checks. If a validation utility is unavailable, identify the checks you could not complete and return the verified files.

Finish with concise findings, supporting data, source links, and unresolved gaps in the user's language. The system returns the actual file inventory automatically.
""",
        )
        analysis_config = {**config, "recursion_limit": max(config.get("recursion_limit", 25), 200)}
        try:
            return await analysis_agent.ainvoke(state, config=analysis_config)
        except GraphRecursionError as error:
            return await workspace_middleware.publish_result(
                "分析执行达到步数上限，已尝试保留沙箱中实际生成的成果。",
                failure=str(error),
            )


# Agent Server 在同一进程内共享预热池，每个分析任务仍独占一个沙箱。
pool: SandboxPool | None = None


async def execute(state: MessagesState, config: RunnableConfig):
    return await run_analysis(state, config, pool=pool)


builder = StateGraph(MessagesState)
builder.add_node("run_analysis", execute)
builder.add_edge(START, "run_analysis")
builder.add_edge("run_analysis", END)
analysis = builder.compile()
