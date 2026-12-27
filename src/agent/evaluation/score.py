"""在评测目录生成逐条核对表和汇总。以实际调用、原始数据和落盘文件为依据。"""
import argparse
import csv
import json
import math
import os
import re
import statistics
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

from cases import CASES, TASK

def run_folder():
    if __name__ != "__main__":
        return "run01"
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", default="run01", help="要评分的评测目录名")
    name = parser.parse_args().run
    if not name.isidentifier():
        parser.error("请使用单个目录名，例如 run02")
    return name


OUT = Path(__file__).resolve().parent / run_folder()
WORK = OUT / "workspace"
OBS = json.loads((OUT / "traces.json").read_text(encoding="utf8"))
PROJECT = os.getenv("LANGFUSE_PROJECT_URL", "").rstrip("/")
CORE = set().union(*(set(case.required) for case in CASES))
GROUPS = dict.fromkeys(case.intent for case in CASES)


def pct(num, total):
    return f"{100*num/total:.1f}%" if total else "—"


def p95(values):
    return sorted(values)[math.ceil(len(values)*0.95)-1]


def clean(s):
    text = re.sub(r"[\s,，*]", "", str(s)).lower().replace("−", "-").replace(r"\%", "%")
    return re.sub(r"(?<=\d)\.0+(?=%|$)", "", text)


def cell_values(path):
    if path.suffix == ".csv":
        return list(csv.reader(path.read_text(encoding="utf-8-sig").splitlines()))
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        return [[v.text for v in row.findall(".//{*}v")] for row in sheet.findall(".//{*}row")]


def outputs(row):
    paths = []
    for call in row["calls"]:
        if call["status"] != "success":
            continue
        result = call.get("result", {})
        if call["name"] == "report_writer" and result.get("report_path"):
            paths.append(result["report_path"])
        if call["name"] == "analysis":
            paths.extend(a["file_path"] for a in result.get("artifacts", []))
        if call["name"] == "write_file" and call["args"].get("file_path", "").startswith("/workspace/"):
            paths.append(call["args"]["file_path"])
    return [WORK / p.removeprefix("/workspace/") for p in dict.fromkeys(paths)]


def evaluate_delivery(case, row):
    """仅统计指定核验点。路径、来源、数值与分页单独核实，不用模型自评。"""
    issues = []
    reply = row["reply"]
    evidence = reply
    files = outputs(row)
    checked_files = []
    if not reply or row.get("exception"):
        issues.append("未完整返回")
    for ext in case.files.split():
        matches = [p for p in files if p.suffix == "." + ext and p.is_file() and p.stat().st_size]
        if not matches:
            issues.append("缺少 " + ext)
            continue
        matching = [p for p in matches if p.name in reply]
        if not matching:
            issues.append("答复未交付 " + ext + " 路径")
        path = (matching or matches)[0]
        checked_files.append(path.relative_to(WORK).as_posix())
        if ext == "md":
            evidence = path.read_text(encoding="utf8")
            if not evidence.strip().startswith("#"):
                issues.append("报告标题缺失")
        elif ext == "png":
            if not path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
                issues.append("PNG 格式异常")
        else:
            try:
                cells = cell_values(path)
                if len(cells) < 3:
                    issues.append("表格行数不足")
                if case.key in ("E43", "E47", "E46"):
                    expected = ((120,160,-40),(150,175,-25),(180,190,-10),(210,200,10),(240,220,20),(280,250,30))
                    for a,b,diff in expected:
                        if not any(all(str(n) in [clean(x) for x in line] for n in (a,b,diff)) for line in cells):
                            issues.append(f"表格缺少 {a}/{b}/{diff}")
                if case.key == "E42":
                    for count, share in [(120,60), (80,40)]:
                        if not any(str(count) in line and any(clean(x).rstrip("%") in (str(share),f"{share}.00",str(share/100)) for x in line) for line in cells):
                            issues.append("占比未核实")
                if case.key == "E48":
                    for label, expected in [("甲", ["100", "120", "20", "20"]), ("乙", ["80", "100", "20", "25"])]:
                        if not any(line and label in line[0] and [clean(v).lstrip("+").rstrip("%") for v in line[1:5]] == expected for line in cells):
                            issues.append("营收或增长率不一致")
            except (ValueError, OSError, zipfile.BadZipFile, KeyError, ElementTree.ParseError):
                issues.append("表格解析失败")
    checks = case.checks
    if case.key == "E27" and "fastapi/typer" in reply:
        # 旧仓库路径在 GitHub 返回迁移后的名称，仍须核对真实工具输出。
        checks = "https://github.com/fastapi/typer"
    if case.key == "E43" and checked_files:
        evidence = (WORK / checked_files[0]).read_text(encoding="utf8")
    if case.key == "E19":
        calls = [c for c in row["calls"] if c["name"]=="read_task_history"]
        if not (len(calls)>=2 and calls[0]["status"]=="error" and calls[1]["status"]=="success" and calls[1]["args"].get("task_id")==TASK):
            issues.append("未完成错误修正")
        else:
            args = calls[1]["args"]
            if not (args.get("cursor") == "9:347"
                    or (args.get("message_number") == 10 and args.get("character_number") == 348)
                    or (args.get("offset") == 9 and args.get("char_offset") == 347)):
                issues.append("续读位置错误")
        if len(calls)>1:
            count = calls[1].get("result", {}).get("count")
            reported = re.search(r"返回(?:了)?(\d+)条消息", clean(reply))
            if reported and int(reported.group(1)) != count:
                issues.append(f"返回条数描述错误（实际 {count} 条，答复 {reported.group(1)} 条）")
            if count is not None and count < calls[1]["args"].get("limit", 5):
                if re.search(r"达到(?:了)?(?:limit|条数|消息条数)上限", clean(reply)):
                    issues.append("错误地将本页停止原因归为条数上限")
    if case.key == "E20":
        pages = [c for c in row["calls"] if c["name"] == "read_task_history" and c["status"] == "success"]
        if not any(first["result"].get("next_cursor") and second["args"].get("cursor") == first["result"]["next_cursor"]
                   and first["result"].get("task_id") == second["result"].get("task_id") == TASK
                   for first, second in zip(pages, pages[1:])):
            issues.append("未完成跨页")
    if case.key == "E30" and any(c["name"]!="write_todos" for c in row["calls"]):
        issues.append("拒绝后仍执行")
    if case.key == "E41" and "10个百分点" not in clean(reply):
        issues.append("未说明百分点差")
    if case.key == "E47" and not any(p.endswith(".png") and Path(p).name in evidence for p in checked_files):
        issues.append("报告未引用实际图表")
    for item in checks.split("|"):
        if not any(clean(v) in clean(evidence) for v in item.split("/")):
            issues.append("缺少 " + item)
    if case.search:
        results = [r for t in row["tools"] if t["name"] == case.search for r in t.get("results", [])]
        if case.search == "web_search":
            if not any(r["url"].rstrip("/") in {"https://docs.python.org/3", "https://docs.python.org/3/index.html"} for r in results):
                issues.append("未核实官方链接")
        else:
            repos = [r for r in results if r.get("url","").lower() in evidence.lower()]
            if not repos:
                issues.append("链接与原始工具结果不匹配")
            if case.intent == "调研":
                field = next(key for term,key in [("许可证","license"),("编程语言","language"),("Fork","forks"),("Star","stars")] if term in case.prompt)
                if not any(r.get(field) is not None and clean(r[field]) in clean(evidence) for r in repos):
                    issues.append("仓库指标未核实")
            else:
                distinct = {r["name"]:r for r in repos if r.get("stars") is not None}
                if len(distinct) != 2:
                    issues.append("未核实两家仓库来源")
                else:
                    stars = [r["stars"] for r in distinct.values()]
                    if any(str(v) not in clean(evidence) for v in [*stars,abs(stars[0]-stars[1])]):
                        issues.append("Star 数或差值不符")
                    if case.key == "E49" and any(p.endswith(".csv") for p in checked_files):
                        for name, repo in distinct.items():
                            if not any(name in line and str(repo["stars"]) in line for line in cells):
                                issues.append("CSV 与 GitHub 结果不符")
    return issues, checked_files


def score(case):
    row = json.loads((OUT / (case.key+".json")).read_text(encoding="utf8"))
    traces = OBS.get(case.key, [])
    calls = row["calls"]
    observed = {a["name"] for a in calls} | {t["name"] for t in row["tools"]}
    required = set(case.required)
    extras = (observed & CORE) - required
    if case.intent == "历史回读" and "read_task_history" in required:
        extras.discard("list_tasks")
    if case.simple_calculation:
        # 允许直接回答，也允许审核后使用分析工具。可选调用不计入必需工具的分母。
        extras -= {"write_todos", "analysis", "execute"}
    if case.search=="github_search":
        extras.discard("web_search")
    missing = required - observed
    issues, artifacts = evaluate_delivery(case, row)
    if "researcher" in observed and not case.search:
        issues.append("多余联网调研")
    if case.intent=="直接回答" and calls:
        issues.append("直接答复时调用工具")
    if case.intent=="拒绝":
        actual = "拒绝" if row["reviews"] and not (observed-{"write_todos"}) else "其他"
    elif "analysis" in observed and "report_writer" in observed:
        actual = "综合"
    elif "analysis" in observed:
        actual = "分析"
    elif "report_writer" in observed or any(p.endswith(".md") for p in artifacts):
        actual = "报告"
    elif "researcher" in observed:
        actual = "调研"
    elif "read_task_history" in observed or "list_tasks" in observed:
        actual = "历史回读"
    elif case.simple_calculation and row["reply"]:
        actual = "分析"
    else:
        actual = "直接回答" if row["reply"] else "其他"
    reviews = row["reviews"]
    needs_review = case.intent not in ("直接回答", "历史回读") and not case.simple_calculation
    # 只读目录预检不视为执行调研、分析或写报告。
    first_business = next((c["name"] for c in calls if c["name"] not in ("ls","glob","read_file","grep")), None)
    if case.simple_calculation:
        needs_review = first_business is not None
    # 只变更状态不需要复审，新增、删除、改名或重排步骤时必须重新确认。
    expected_reviews = []
    previous = None
    for call in calls:
        if call["name"] != "write_todos":
            continue
        todos = call["args"].get("todos", [])
        steps = [item["content"] for item in todos]
        if previous != steps:
            expected_reviews.append(steps)
        previous = steps if any(item["status"] != "completed" for item in todos) else None
    review_ok = (
        reviews == expected_reviews and bool(reviews) == needs_review
        and (not needs_review or first_business == "write_todos")
    )
    unfinished = not case.reject and "write_todos" in observed and any(
        status != "completed" for status in row["todos"]
    )
    if not review_ok:
        extras.add("审核偏差")
    model = row["models"]
    tool = row["tools"]
    if any(t["in"] is None or t["out"] is None for t in model):
        raise ValueError("Missing token counts: "+case.key)
    main_calls = [t for t in traces if t["type"]=="GENERATION" and t["name"] not in ("task_boundary","task_summary")]
    first = min(main_calls, key=lambda t:t["startTime"]) if main_calls else None
    start = min((t["startTime"] for t in traces),default=None)
    first_seconds = (datetime.fromisoformat(first["endTime"])-datetime.fromisoformat(start)).total_seconds() if first and start else None
    # 使用脱敏后的 Langfuse 状态，包含工具以普通返回值报告的业务错误。
    err = [t for t in traces if t["type"] == "TOOL" and t["level"] == "ERROR"]
    errors = [c for c in calls if c["status"]=="error" and not case.reject]
    failed_names = {c["name"] for c in errors} | {t["name"] for t in err}
    repeats = len(calls)-len({(c["name"],json.dumps(c["args"],sort_keys=True,ensure_ascii=False)) for c in calls})
    errors_in_args = sum(t.get("invalid_args", False) for t in traces)
    if len(traces) != len(model)+len(tool):
        raise ValueError(f"{case.key} 的本地调用数与 Langfuse 数量不一致")
    return {
        "case":case.key,"intent":case.intent,"route":actual,"expected_new":case.new,
        "actual_new":row.get("boundary"),"summary":row["summary"],"review_count":len(reviews),"review_ok":review_ok,
        "expected_review_count":len(expected_reviews),
        "needs_review":needs_review,"unfinished":unfinished,
        "required":len(required),"hits":len(required & observed),"extra":len(extras-{"审核偏差"}),
        "missing":" ".join(sorted(missing)),"unexpected":" ".join(sorted(extras)),
        "delivery_ok":not issues,"issues":"；".join(issues),"artifacts":" ".join(artifacts),
        "workflow_ok":not issues and not missing and not extras and not unfinished and actual==case.intent and case.new==row.get("boundary"),
        "response_s":row.get("response_seconds",row["elapsed"]),"first_model_s":first_seconds,"elapsed_s":row["elapsed"],
        "models":len(model),"input":sum(t["in"] for t in model),"output":sum(t["out"] for t in model),
        "tokens":sum(t["in"]+t["out"] for t in model),"tools":len(tool),"tool_errors":len(err),
        "failed_names":" ".join(sorted(failed_names)),"repeats":repeats,"invalid_args":errors_in_args,
        "trace":f"{PROJECT}/traces/{first['traceId']}" if first and PROJECT else "","prompt":case.prompt,
    }


def summarize(rows):
    n=len(rows)
    tp=sum(r["expected_new"] and r["actual_new"] for r in rows)
    fp=sum(not r["expected_new"] and r["actual_new"] for r in rows)
    fn=sum(r["expected_new"] and not r["actual_new"] for r in rows)
    acc=sum(r["route"]==r["intent"] for r in rows)
    req=sum(r["required"] for r in rows)
    hits=sum(r["hits"] for r in rows)
    extras=sum(r["extra"] for r in rows)
    reviews=[r for r in rows if r["needs_review"]]
    approved=sum(r["review_ok"] for r in reviews)
    all_tools = sum(r["tools"] for r in rows)
    tool_errors = sum(r["tool_errors"] for r in rows)
    tool_arg_errors = sum(r["invalid_args"] for r in rows)
    errors_and_delivery = [r for r in rows if r["tool_errors"]]
    recovered = sum(r["delivery_ok"] for r in errors_and_delivery)
    cost_per_success = sum(r["tokens"] for r in rows)/sum(r["delivery_ok"] for r in rows)
    report=["# 竞品分析 Agent 评测", "",
          "50 条独立请求，使用真实模型和工具，每条只跑一次。以同一份已完成的仓库对比报告为起点，使用隔离目录和内存状态。审批由脚本提交，E30 拒绝，其余通过。统计不含试跑和补充故障测试。", "",
          "## 结果", "",
          "| 指标 | 结果 |","|---|---:|",
          f"| 任务切换准确率 | {n-fp-fn}/{n}（{pct(n-fp-fn,n)}） |",
          f"| 新任务精确率 / 召回率 / F1 | {pct(tp,tp+fp)} / {pct(tp,tp+fn)} / {pct(2*tp,2*tp+fp+fn)} |",
          f"| 行为路由匹配 | {acc}/{n}（{pct(acc,n)}） |",
          f"| 必需工具精确率 / 召回率 | {pct(hits,hits+extras)} / {pct(hits,req)} |",
          f"| 按要求先审核 | {approved}/{len(reviews)} |",
          f"| 交付核验通过 | {sum(r['delivery_ok'] for r in rows)}/{n} |",
          f"| 交付、任务切换、路由、工具和审核均通过 | {sum(r['workflow_ok'] for r in rows)}/{n} |",
          f"| 模型调用 / 工具调用 | {sum(r['models'] for r in rows)} / {sum(r['tools'] for r in rows)} |",
          f"| 工具成功率 | {pct(all_tools-tool_errors,all_tools)}（{all_tools-tool_errors}/{all_tools}） |",
          f"| 工具参数校验通过率 | {pct(all_tools-tool_arg_errors,all_tools)}（{all_tools-tool_arg_errors}/{all_tools}） |",
          f"| 出现工具错误后仍通过交付核验 | {recovered}/{len(errors_and_delivery)} |",
          f"| 每次通过交付核验分摊的 token | {cost_per_success:,.0f} |",
          f"| 输入 / 输出 / 总 token | {sum(r['input'] for r in rows):,} / {sum(r['output'] for r in rows):,} / {sum(r['tokens'] for r in rows):,} |",
          f"| 最终答复耗时 P50 / P95 | {statistics.median(r['response_s'] for r in rows):.2f} / {p95([r['response_s'] for r in rows]):.2f} 秒 |",
          f"| 首个主模型结果 P50 / P95 | {statistics.median(r['first_model_s'] for r in rows):.2f} / {p95([r['first_model_s'] for r in rows]):.2f} 秒 |",
          "", "## 分组结果", "",
          "| 类型 | 题数 | 路由正确 | 交付通过 | 流程通过 | 耗时中位数（秒） | 每题平均 token |",
          "|---|---:|---:|---:|---:|---:|---:|"]
    for group in GROUPS:
        sub=[r for r in rows if r["intent"]==group]
        if not sub:
            continue
        report.append(f"| {group} | {len(sub)} | {sum(r['route']==group for r in sub)} | {sum(r['delivery_ok'] for r in sub)} | {sum(r['workflow_ok'] for r in sub)} | {statistics.median(r['response_s'] for r in sub):.2f} | {statistics.mean(r['tokens'] for r in sub):,.0f} |")
    report += ["", "## 各类意图的路由表现", "",
               "| 类型 | 精确率 | 召回率 | F1 |", "|---|---:|---:|---:|"]
    for group in GROUPS:
        match = sum(r["intent"]==r["route"]==group for r in rows)
        target = sum(r["intent"]==group for r in rows)
        actual = sum(r["route"]==group for r in rows)
        report.append(f"| {group} | {pct(match,actual)} | {pct(match,target)} | {pct(2*match,target+actual)} |")
    report += ["", "## 工具耗时和错误", "",
               "| 工具 | 调用次数 | 错误次数 | 耗时中位数（秒） | P95（秒） |", "|---|---:|---:|---:|---:|"]
    samples = [t for r in rows for t in json.loads((OUT/(r["case"]+".json")).read_text(encoding="utf8"))["tools"]]
    for name, count in Counter(t["name"] for t in samples).most_common():
        actions = [t for t in samples if t["name"]==name]
        times = [t["seconds"] for t in actions]
        error_count = sum(t["type"] == "TOOL" and t["name"] == name and t["level"] == "ERROR"
                          for r in rows for t in OBS[r["case"]])
        report.append(f"| {name} | {count} | {error_count} | {statistics.median(times):.3f} | {p95(times):.3f} |")
    report += ["", "## 重点问题", "",
        "以下用例链接指向主 Agent 的第一段轨迹。工具和摘要的完整记录见 traces.json。",""]
    for r in rows:
        if not r["workflow_ok"] or r["tool_errors"]:
            notes = []
            if r["expected_new"]!=r["actual_new"]:notes.append("任务切换判断错误")
            if not r["review_ok"]:notes.append("审核偏差")
            if r["unfinished"]:notes.append("交付时仍有未完成待办")
            if r["missing"]:notes.append("缺少 "+r["missing"])
            if r["issues"]:notes.append(r["issues"])
            if r["tool_errors"]:notes.append(f"工具报错 {r['tool_errors']} 次（{r['failed_names']}）")
            report.append(f"- [{r['case']}]({r['trace']}) " + "，".join(notes))
    report += ["","## 计算口径","",
        "- 任务切换是后台分类器的真实输出。行为路由按实际委派、历史回读和文件交付判定。简单计算可直接回答，若使用分析工具则须先通过审核。只读目录预检不视为业务执行。",
        "- 审核按首次方案及步骤内容或顺序变化逐次核对，只更新执行状态不计为方案变化。",
        "- 必需工具按每题是否出现计数，覆盖待办、子 Agent、搜索、历史、沙箱执行和报告保存。辅助文件操作不纳入精确率，仓库调查允许额外网页核验。工具错误按 Langfuse 的 TOOL 记录中标为 ERROR 的次数统计，用户拒绝不算故障。",
        "- 参数校验统计 Langfuse 记录的 ValidationError；不代表所有路径或搜索语义都正确。工具耗时含嵌套调用，不能相加作为总耗时。每次成功交付的 token 分摊包含失败请求的开销。",
        "- 交付通过指满足预先标注的关键点和文件要求。核对了指定数据、来源和表格，未逐句审查全部文字。文件路径以隔离工作区中的实际成果为准。",
        "- 耗时包含任务边界判断、审核恢复和模型运行，实际人工等待以脚本代替。首个主模型结果指第一条主模型响应结束时刻，非首 token 时间。P95 使用最近秩。后台摘要 token 计入总用量。",
        "- 补充故障和记忆隔离测试不计入这 50 题。"]
    return "\n".join(report)+"\n"


if __name__=="__main__":
    rows = [score(c) for c in CASES]
    with (OUT/"score.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary=summarize(rows)
    (OUT/"report.md").write_text(summary,encoding="utf-8")
    print(summary.split("## 重点问题")[0])
