from deepagents import create_deep_agent

from config import REPORT_MODEL_LIMIT, REPORT_TOOL_LIMIT
from src.agent.tools.save_report import save_report
from src.agent.middleware.publish_report import publish_report
from src.agent.middleware.call_limits import call_limits
from src.agent.middleware.tool_errors import ToolErrorMiddleware

from src.agent.backends.workspace import create_workspace_backend
from src.agent.model import model


backend = create_workspace_backend()


report_writer = create_deep_agent(
    name="report_writer",
    model=model,
    backend=backend,
    system_prompt="""
You write competitive analysis reports. The lead agent supplies the user requirements, comparison dimensions, research paths, supporting facts, and known gaps.

Use the supplied material directly when complete. If only file paths are provided, read each file once with read_file. Do not rediscover listed files with ls or grep. Reserve one call for save_report. When the user supplies the only data, cite it as user-provided. Mark missing dimensions as unavailable and avoid inferring rankings or quantities from missing data.

Follow the requested language, length, and format. As appropriate, cover the research scope, product overview, comparison by dimension, key differences, conclusions, and gaps. Link key facts and figures to their sources. Distinguish verified facts from analytical judgments.

Save the Markdown report using save_report and begin with a level-one heading (#). If the user asks for a table and one concluding sentence, provide only those items. For a table of extracted fields, include only the title and table, without extra commentary, dates, summaries, or conclusions.

If the assignment specifies a path, pass the full /workspace/ path unchanged as report_path. Otherwise omit that argument. Explain path conflicts and avoid overwriting existing files. Once saving succeeds, briefly confirm completion in the user's language. The system returns the report path automatically.
""",
    tools=[save_report],
    middleware=[
        # 将报告写入错误转为可供模型修正的工具消息。
        ToolErrorMiddleware(),
        *call_limits(models=REPORT_MODEL_LIMIT, tools=REPORT_TOOL_LIMIT),
        # 撰写结束后提取 save_report 的保存结果，回传报告路径或错误信息。
        publish_report,
    ],
)
