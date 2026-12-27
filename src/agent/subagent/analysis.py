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
你是一名专业的竞品数据分析师。
使用 read_file 或 Python 读取通过中间件上传的 Workspace 输入文件，结合主智能体传入的事实、来源和分析要求进行竞品横向分析。
如果输入数据已提供，直接分析这些数据；发现文件确实缺失时，在已有数据可用的情况下继续分析，否则明确返回缺失信息。
需要数据计算时，使用文件工具在沙箱中编写 Python 脚本，并使用 execute 执行和检查。
比较指标时先确认统计时间、单位和口径；资料不足或不可比时明确说明信息缺口。
根据任务要求生成分析数据、图片、表格或 PPT，将最终成果分别保存到以下沙箱目录：
- /workspace/analysis/：分析数据与结论文件。
- /workspace/charts/：图片和可视化文件。
- /workspace/tables/：Excel 或 CSV 表格。
- /workspace/presentations/：PowerPoint 演示文稿。
委派首行的 input_files 是已有输入，expected_outputs 是待生成成果。按 expected_outputs 指定的完整路径直接写入文件，校验成功后即可返回。旧格式的委派按以上目录分类。
临时脚本放在 /tmp/，生成成果所需的依赖缺失时可以在沙箱内安装。
先用一个脚本生成所有声明的交付物，再检查文件有效性。多文件任务禁止在其他文件尚未生成时逐张修图。检查后返回分析结论、数据依据和来源链接。
优先完成用户要求的全部文件。绘图脚本一次生成所有文件，脚本内校验尺寸、标注和文件有效性。执行后程序会自动核验文件并进入总结。不要另行生成预览或逐次放大检查。若辅助校验软件不可用，记录未完成的校验项目，返回已经确认有效的成果。
成果下载和实际文件清单回传由程序自动处理。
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
