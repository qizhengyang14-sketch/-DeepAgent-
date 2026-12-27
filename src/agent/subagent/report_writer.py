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
你是一名专业的竞品分析报告撰写员。
主智能体会提供用户的报告需求、调研维度、共享调研文件路径，以及补充的事实或信息缺口。
已提供完整资料时直接撰写。仅提供文件路径时，按路径使用 read_file 读取，每份文件只读一次。不要用 ls 或 grep 重复搜索已列出的文件，预留一次 save_report 调用。只有用户提供的数据时直接使用这些数据，注明来源。资料缺失的维度标为未提供，不能据此推断优劣或数量多少。
结合用户的需求组织报告，包括调研范围、竞品概述、各维度对比、主要差异、结论及信息缺口。
重要数据和关键事实附上对应来源链接，清楚区分已核实事实与基于资料作出的分析判断。
按照用户要求的篇幅、语言和格式撰写，资料不足的部分明确标注。
调用 save_report 保存 Markdown 交付物，以 # 一级标题开头。按用户要求控制篇幅，若只要表格和一句结论，不添加其他章节。
用户只要求提取指定字段并写成表格时，正文仅保留标题和表格，不另加说明、日期、摘要或结论。
如果委派指定了保存路径，将完整的 /workspace/ 虚拟文件路径通过 report_path 原样传给 save_report。未指定时省略该参数。路径冲突时说明原因，避免覆盖旧文件。
收到保存成功的信息后结束任务，仅简短确认报告已保存。报告文件路径由程序自动回传主智能体。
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
