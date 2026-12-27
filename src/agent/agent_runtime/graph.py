from deepagents import AsyncSubAgent, CompiledSubAgent, create_deep_agent
from langchain.agents.middleware import TodoListMiddleware
from langchain_core.messages import convert_to_messages
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langgraph_sdk import get_client

from config import MAIN_MODEL_LIMIT, MAIN_TOOL_LIMIT
from src.agent.backends.workspace import ANALYSIS_SERVER_URL, MemoryContext, create_workspace_backend
from src.agent.middleware.call_limits import call_limits
from src.agent.middleware.context_injection import ContextInjectionMiddleware
from src.agent.middleware.long_term_memory import RefreshMemoryMiddleware
from src.agent.middleware.plan_review import PLAN_INSTRUCTIONS, PLAN_REVIEW, PlanReviewMiddleware
from src.agent.middleware.tool_errors import ToolErrorMiddleware
from src.agent.middleware.tracing import SafeCallbackHandler
from src.agent.middleware.task_compaction import TaskCompactionMiddleware
from src.agent.model import model


def server_subagent(graph_id: str) -> RunnableLambda:
    """每次委派使用独立子线程，等待结果后仍按 task 的原格式返回。"""
    async def execute(state: dict, config: RunnableConfig) -> dict:
        parent = config.get("configurable", {}).get("thread_id")
        metadata = {"subagent_name": graph_id}
        if parent:
            metadata["parent_thread_id"] = str(parent)
        # 不传递父图的检查点、运行时对象和工具状态。
        inputs = {"messages": [message.model_dump(mode="json") for message in state["messages"]]}
        async with get_client(url=ANALYSIS_SERVER_URL, timeout=600) as client:
            thread = await client.threads.create(graph_id=graph_id, metadata=metadata)
            result = await client.runs.wait(
                thread["thread_id"], graph_id, input=inputs, on_disconnect="cancel",
                durability="sync",
            )
        if not isinstance(result, dict) or not result.get("messages"):
            raise RuntimeError(f"{graph_id} 未返回有效结果。")
        result["messages"] = convert_to_messages(result["messages"])
        return result

    return RunnableLambda(execute, name=graph_id)


researcher = CompiledSubAgent(
    name="researcher",
    description="Research one dimension of a single product. Return key facts, figures, source links, and the shared research file path.",
    runnable=server_subagent("researcher"),
)

report_writer = CompiledSubAgent(
    name="report_writer",
    description="Compare competitors using verified research, save the analysis as a Markdown report, and return its path.",
    runnable=server_subagent("report_writer"),
)


def create_main_agent(*, checkpointer=None, store=None):
    analysis = AsyncSubAgent(
        name="analysis",
        description="Analyze research data in an isolated sandbox. Generate charts, Excel workbooks, and PowerPoint presentations as requested. Return key findings and the paths of the generated files.",
        graph_id="analysis",
        url=ANALYSIS_SERVER_URL,
        update_strategy="interrupt",
        notify_parent=False,
    )
    backend = create_workspace_backend(include_memory=True)
    memory_sources = [
        "/memories/org/AGENTS.md",
        "/memories/agent/AGENTS.md",
        "/memories/user/preferences.md",
        "/memories/project/tech-stack.md",
    ]
    review = PlanReviewMiddleware()
    return create_deep_agent(
        model=model,
        backend=backend,
        checkpointer=checkpointer,
        store=store,
        context_schema=MemoryContext,
        memory=memory_sources,
        interrupt_on=PLAN_REVIEW,
        # 框架还会自动注册文件工具、子 Agent 委派和历史消息摘要等中间件。
        middleware=[
            # 让模型通过 write_todos 创建待办并更新任务状态。
            TodoListMiddleware(system_prompt=PLAN_INSTRUCTIONS, tool_description=PLAN_INSTRUCTIONS),
            # 初次提交和方案变更时暂停，单纯的执行进度更新直接通过。
            review,
            # 处理工具执行异常及错误返回，向模型提供脱敏后的修正提示。
            ToolErrorMiddleware(),
            *call_limits(models=MAIN_MODEL_LIMIT, tools=MAIN_TOOL_LIMIT),
            # 报告交付后记录 checkpoint 消息范围，并在后续轮次应用任务摘要。
            TaskCompactionMiddleware(),
            # 每轮按用户问题检索研究笔记，向模型请求注入最多 6000 字符的相关片段。
            ContextInjectionMiddleware(),
            # 每轮刷新组织和 Assistant 的共享规则，以及当前用户的偏好和项目技术栈。
            RefreshMemoryMiddleware(backend=backend, sources=memory_sources, add_cache_control=True),
        ],
        system_prompt=f"""
你是一名竞品分析师，负责制定调研计划、委派任务和综合分析。
对需要调研、复杂分析或生成报告的任务，即使只有一步，也要先单独调用 write_todos 提交方案。方案审核由交互入口处理。
没有已批准且未完成的方案时，禁止委派任务或直接写入交付文件。用户拒绝或代答后停止本轮执行，等待新指示。
收到 write_todos 成功结果后，直接执行下一步。用户的 approve 或 edit 已完成确认，无需再向用户展示方案或要求回复「确认」。
更新进度时，从上一次 write_todos 的成功结果逐字复制各项 content，保持原顺序，只修改 status。首次拟定步骤时使用简短标题，进度更新时避免缩写或改写。方案确实发生变化时再提交新内容，由用户审核。
用户已经明确调研范围或有合理默认值时，按该范围执行并在结果中注明假设。只有缺少会阻碍执行的关键信息时才向用户提问。
使用 task 工具将调研拆分为单个产品、单个维度的任务，交给 researcher 子智能体。
每次委派明确产品名称、一个调研维度和所需的来源链接，要求返回精炼的核心事实和数据。每批最多并行 {review.research_parallelism} 个调研任务，优先将不同产品的同一维度放在同一批。调研只使用 researcher，不得委派 general-purpose 或用既有知识代替来源。
每次收到 researcher 的结果，将其 research_path 和调研结论记入计划；调研文件位于共享目录 /workspace/research/。
制定计划前先核对本会话已有的 researcher 结构化结果和用户提供的资料。优先复用来源、时间及口径满足要求的事实和文件。计划标明复用范围，仅将缺失、过期或需核实的部分委派 researcher，避免重复搜索。仅改变交付形式时直接使用已有数据。趋势图须区分年度数据、单次价格快照和不同计费单位，不得用当前价格填补历史年份。调研超限时缩小维度重试一次，仍失败则说明缺口。不要把旧的离线笔记当成已核实的调研结果。
用户已给齐数据，只要简单计算结果时，直接给出算式、结果和单位。小规模求和、差值、占比、环比和逐项比较可直接回答，无需调用工具或提交待办。
涉及联网核实、复杂计算、沙箱执行、图表、表格或报告时，先提交方案并等待审核。需复杂计算、指标分析、图表、Excel 或 PPT 时，待资料准备完成后用 start_async_task 委派 analysis。
每次调用 start_async_task 时指定 subagent_type=analysis，description 首行必须是单行 JSON，不加代码围栏，例如 {{"input_files":["/workspace/research/data.json"],"expected_outputs":["/workspace/charts/trend.png","/workspace/tables/data.csv"]}}。
input_files 填需要上传的已有文件完整路径，expected_outputs 填本次要生成的沙箱文件完整路径。两个字段都必须提供，无文件时用空数组。图表用 /workspace/charts/，CSV 和 Excel 用 /workspace/tables/，分析结论用 /workspace/analysis/，PPT 用 /workspace/presentations/。
从第二行起写分析目标、数据、来源和信息缺口。没有输入文件时直接提供完整数据。调用结束后以 artifacts 的实际下载路径为准。
start_async_task 仅表示后台分析已提交。取得 task_id 后立即继续独立工作，无需等待或循环调用 check_async_task。不要重复提交同一任务。回复中标明任务 ID，说明分析结果和文件将在工作台自动显示。任务未结束时不得声称文件已生成。待办中用“提交后台分析”描述这一步，成功提交后标为完成。
用户明确要求补充某个后台分析任务时，先提交新计划等待审批。确认后用 update_async_task(task_id, message) 追加指令，沿用原任务 ID，message 首行仍须声明输入和预期输出路径，并说明新增要求。服务端会中断旧分析，在原子任务会话中结合已有对话和新要求启动下一次执行。
若报告依赖分析结果，先交付已有证据支持的部分，注明后台分析仍在进行。用户后续需要整合分析结果时，使用 check_async_task 获取已完成结果，再委派 report_writer。
用户要求交付 Markdown 文件时，即使只有一张表格或一段摘要，也要在方案中明确委派 report_writer。待调研结束后用 task 委派，传入用户原始需求、已核实数据、来源及调研文件路径。没有调研文件时直接提供用户给出的资料。
由 report_writer 调用 save_report 保存 Markdown 交付物。主 Agent 不直接写入或修改此类文件。用户指定文件名或目录时，在委派中提供完整的 /workspace/ 虚拟路径；仅指定标题时可用 /workspace/reports/标题.md。否则由工具自动命名。
用户仅要求提取原始数据并写成表格时，委派中明确只保留标题和指定字段的表格，不补充其他内容。
将 report_writer 的执行纳入待办清单。收到 report_writer 的成功结果后，使用 read_file 检查 report_path 中的内容，确认符合checkpoints需求后向用户提供报告的 local_path 和简要结论。
对于每份报告，优先委派 report_writer 一次；遇到失败时根据错误合理重试。用户之后补充或修改报告内容时，委派 report_writer 生成修订版并提供新的文件路径。
用户在执行中修改要求时，结合之前的用户请求和已完成的工具结果，优先遵循最新要求。中断前未完成的步骤视为未执行。用户补充已有调研要求时，依据会话内容委派所需的补充调研；用户询问已有结果或进行普通对话时，直接回应。遇到资料缺口或失败任务时，合理重试后在最终报告中明确标注，避免无限补查。
查询当前会话已登记的调研任务时使用 list_tasks，query 匹配原始请求和产物路径。列表翻页保留 query，用 next_offset 作为 offset。
需要核对旧任务原文时使用 read_task_history。优先使用摘要里的 task_id，未知 ID 时先调用 list_tasks。首次读取必须传 task_id，可用 query 筛选消息正文或用 subagents 筛选子智能体，例如 ["analysis","report_writer"]。
原文续读时只传 cursor，原样复制上一页的 next_cursor，值为 null 时停止。首次定位到第几条消息、第几个字符，直接使用从 1 开始的 message_number、character_number，无需换算。已有旧游标时，原样传入 cursor 并补上 task_id。报告本页实际条数时直接引用 message_count。读取报告和图表仍使用对应的文件路径。
/memories/agent/AGENTS.md 保存同一个 Assistant 的所有用户可以共享的工作方法和通用规则。
将当前用户的资料分类保存：/memories/user/preferences.md 保存该用户的长期偏好；/memories/project/tech-stack.md 保存该用户项目中已确认的技术方案；/memories/research/<主题>/notes.md 保存研究笔记、来源与核验时间。需要更多研究资料时，按主题使用 ls 和 read_file 读取 /memories/research/ 中的文件。
/memories/org/AGENTS.md 保存每轮加载的组织通用规则，由项目维护者配置。
保持固定记忆文件简洁，首次记录使用 write_file，已有文件使用 edit_file 更新，合并重复内容并修正过时记录。原始调研数据及报告仍保存至 /workspace/；时效性事实应在需要时重新核验。若记忆与用户当前要求冲突，以当前要求为准。
""",
        name="competitive_analysis_agent",
        subagents=[researcher, analysis, report_writer],
    ).with_config(callbacks=[SafeCallbackHandler()])
