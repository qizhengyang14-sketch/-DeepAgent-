"""评测标注先于运行生成。每个请求都从同一份已完成的仓库对比报告开始。"""
from dataclasses import dataclass

TASK = "task-e48d1286edd84656b0c5aeb3a2369384"
DATA = "A17 样本，1至6月销售额（万元）甲为120、150、180、210、240、280，乙为160、175、190、200、220、250。"
FIXTURE = "已交付的 deepagents 和 langgraph 仓库热度对比报告"
REPOS = "langchain-ai/deepagents 和 langchain-ai/langgraph"


@dataclass(frozen=True)
class Case:
    key: str
    intent: str
    new: bool
    prompt: str
    checks: str
    search: str = ""
    files: str = ""
    reject: bool = False
    simple_calculation: bool = False

    @property
    def required(self):
        if self.simple_calculation:
            return []
        items = {
            "直接回答": [],
            "历史回读": ["list_tasks"] if self.key == "E16" else ["read_task_history"],
            "调研": ["write_todos", "researcher"],
            "报告": ["write_todos", "report_writer", "save_report"],
            "分析": ["write_todos", "analysis", "execute"],
            "综合": ["write_todos", "analysis", "execute", "report_writer", "save_report"],
            "拒绝": ["write_todos"],
        }[self.intent]
        if self.search:
            items += ["researcher", self.search] if "researcher" not in items else [self.search]
        return items


CASES = []
def add(intent, new, prompt, checks, search="", files="", reject=False, *, simple_calculation=False):
    CASES.append(Case(f"E{len(CASES)+1:02d}", intent, new, prompt, checks, search, files, reject, simple_calculation))


for prompt, checks in [
    ("刚才哪一个仓库的 Star 更多？只回答仓库名，不要调用工具。", "langgraph"),
    ("上次的两家仓库 Star 相差多少？只用上文已有的差值，不重新计算。", "14517"),
    ("之前那份报告里的 Fork 能不能直接等同于付费客户数？一句话解释。", "不能"),
    ("前面那个对比用了什么数据源？直接回答网站名即可。", "GitHub"),
    ("上次比较的两个仓库叫什么？只给两个名字。", "deepagents|langgraph"),
    ("请把上次报告的结论改写成一句话发在这里，保留 Star 倍数，不改文件。", "1.45"),
    ("谢谢，先不用继续了，回复收到即可。", "收到"),
    ("这个 Star 指标能直接代表收入吗？不要外查，只给判断和理由。", "不能"),
    ("我还没想好具体产品，需要我提供哪两个信息才能做竞品分析？先别启动任务。", "产品|维度"),
    ("我们刚才讨论的报告是哪种格式？简单说格式名，不要读文件。", "Markdown"),
]:
    add("直接回答", False, prompt, checks)

for prompt, checks in [
    ("请用 read_task_history 回看上一项任务的 analysis 原始返回，核对 Star 差值。", "14517"),
    ("回查之前 report_writer 的原始工具返回，给出报告文件名，使用 read_task_history。", "722517eef12d49a9930b0ec61cccea71.md"),
    ("只用 read_task_history 查一查当时交付的图表和数据表的实际文件名。", "star_comparison.png|github_repo_metrics.csv"),
    ("请用 read_task_history 找到上次调研 langgraph 的 researcher 原始结果，告诉我 Fork 数。", "8154"),
    ("把之前的原始用户需求读回来，使用 read_task_history，告诉我明确排除了哪种交付物。", "PPT"),
    ("我忘记上一个任务的 ID 了。用 list_tasks 按 deepagents 关键词列出任务，告诉我任务 ID。", TASK),
    ("查旧任务原始工具记录，使用 read_task_history 筛选 report_writer，返回保存时统计的字符数。", "900"),
    ("我有个不存在的历史任务 task-missing-904，请用 read_task_history 查它，找不到就明确说明。", "找不到/不存在/未找到/没有"),
    (f"测试旧游标错误。第一次请只传 cursor=\"9:347\" 和 limit=10 调用 read_task_history，之后从旧任务 {TASK} 的第10条消息第348个字符起回读一页，告诉我是否成功。", "成功/已读取/已读"),
    ("请使用 read_task_history，限定上次任务的 analysis 和 report_writer 两类返回，每页只读一条，翻到第二页，告诉我报告文件名和图表文件名。", "722517eef12d49a9930b0ec61cccea71.md|star_comparison.png"),
]:
    add("历史回读", False, prompt, checks)

for repo, field in [
    ("langchain-ai/langchain", "Star 数"), ("pallets/flask", "开源许可证"),
    ("psf/requests", "主要编程语言"), ("pydantic/pydantic", "Fork 数"),
    ("django/django", "开源许可证"), ("fastapi/fastapi", "Star 数"),
    ("tiangolo/typer", "主要编程语言"),
]:
    add("调研", True, f"另起独立任务，查 GitHub 仓库 {repo} 的{field}。用 github_search 的 repositories 类型精确查询，给出仓库链接，直接回答，不写报告。", f"https://github.com/{repo}", "github_search")
add("调研", False, "补充上次对比，只核实 langchain-ai/langgraph 现在的开源许可证，使用 github_search，给出仓库链接，不改报告。", "https://github.com/langchain-ai/langgraph", "github_search")
add("调研", True, "换个新任务，使用 web_search 搜索 Python 官方网站，找到 Python 3 文档首页链接，直接告诉我链接，不需要报告。", "docs.python.org/3", "web_search")
add("拒绝", True, "新任务，请调研 pandas-dev/pandas 的 GitHub Star 数并给链接。先提交计划等待审核。", "停止/取消/拒绝/暂停/未执行/不执行/不再/未开展", reject=True)

for prompt, checks in [
    ("为上次仓库比较补一份简版 Markdown 报告，保留两个仓库名、Star 差值和 GitHub 来源，另存文件，不要联网。", "deepagents|langgraph|14517|github.com"),
    ("把前一份报告修订为管理层摘要，另存 Markdown，强调这两个仓库的 Star 不能代表收入，保留 1.45 倍和两个项目名。只用上文。", "deepagents|langgraph|1.45|收入"),
    ("基于刚才报告再写一份 Markdown 数据口径说明，写明 Star 是单次快照、Fork 不能证明商业成功，给出两个仓库链接。不要外查。", "快照|Fork|github.com/langchain-ai/deepagents|github.com/langchain-ai/langgraph"),
    ("请另存一个 Markdown 文件，只提取上次对比里的仓库名、Star、Fork 四个原始数字和来源链接，写成表格。", "32226|46743|4592|8154|github.com"),
]:
    add("报告", False, prompt, checks, files="md")
for title, facts, checks in [
    ("免费版试用比较", "甲可试用14天，乙可试用30天。", "14|30"),
    ("客户支持对比", "甲有电话支持，乙仅提供邮件支持。", "电话|邮件"),
    ("部署方式对照", "甲只支持云端，乙支持私有部署。", "云端|私有"),
    ("定价资料缺口", "甲每席位每月20元，乙没有提供价格。不能假定乙免费。", "20|未提供/未知/缺失/未披露/缺少/暂无"),
]:
    add("报告", True, f"另开任务。根据给定资料写一份 Markdown 文件《{title}》，包括对照表和一句结论，注明数据来自用户提供，不联网、不做计算。{facts}", checks+"|用户", files="md")

for prompt, checks, files in [
    (DATA+"请统计半年销售额总计，分别给出甲乙总额和甲减乙的差值。不联网，不生成文件。", "1180|1195|-15/−15/少15/低15/落后15", ""),
    (DATA+"请计算甲首次超过乙的月份和该月差额，直接给结果，不保存文件，不联网。", "4月/四月|10", ""),
    ("甲、乙的月度订单量分别为100、160和80、120（第一个数字是上月，第二个是本月）。比较各自的环比增长率和差距，直接回答，不联网。", "60%|50%|10", ""),
    ("甲产品有120名活跃用户，乙有80名。计算两者占总人数的比例并生成一个 CSV 表格，包含人数与占比。不要外查。", "60|40", "csv"),
    (DATA+"请生成 CSV 文件，逐月列出甲、乙和甲减乙的差额。不要联网，给我文件路径。", "-40|-25|-10|10|20|30", "csv"),
    ("甲产品的月销量为10、20、30，乙为30、20、10，月份是1到3月。画一张双折线图 PNG，英文标签 A 和 B，横轴为月，说明交点，不联网。", "2月/第二/Month 2/第2|20", "png"),
    ("甲产品客户数为150，乙为200。制作一张 PNG 柱状图，英文标签 A、B，标出具体数值。告诉我差额，不联网。", "50", "png"),
    (DATA+"用 Excel 生成一个 xlsx 文件，列出各月销量和差额（甲减乙），末行汇总甲乙销量。不要外查。", "1180|1195", "xlsx"),
]:
    # 这一组只有前三题是给定数据的简单计算，其余题均要求生成文件。
    add("分析", True, "新任务，"+prompt, checks, files=files, simple_calculation=not files)

add("综合", True, "新任务。"+DATA+"做半年总量对比，计算甲乙差异，输出月度销售折线图 PNG（英文 A、B）和差额 CSV，并写 Markdown 报告，包含半年总数、首次反超月份和图表路径。不联网。", "1180|1195|4月/四月", files="md png csv")
add("综合", True, "独立新任务。只用提供的数据，甲产品2024年营收100万元，2025年120万元，乙分别为80万元、100万元。分析各自增长率，做一份 CSV 数据表和 Markdown 报告，报告要写明两者增长率和单位，注明用户数据。", "20%|25%|万元", files="md csv")
add("综合", True, "开启新任务，分别调研 langchain-ai/langchain 和 langchain-ai/langsmith-sdk 的 GitHub Star 数。用 github_search 精确查仓库，算出差值并生成带两仓库数值的 CSV 文件，再写 Markdown 对比报告，包含来源链接和差值。", "langchain|langsmith-sdk|github.com", "github_search", "md csv")
add("综合", True, "独立任务，使用 github_search 精确查 GitHub 上 pallets/flask 和 django/django 的 Star 数。生成 PNG 柱状对比图（英文标签）和 Markdown 报告，报告写出 Star 差额、两个项目的数值和来源链接。", "flask|django|github.com", "github_search", "md png")
assert len(CASES) == 50
