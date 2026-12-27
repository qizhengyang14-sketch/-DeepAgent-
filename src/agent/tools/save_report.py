import asyncio
import json
from pathlib import Path
from typing import Annotated

from langchain_core.tools import tool
from pydantic import Field, StringConstraints

from src.agent.backends.workspace import WORKSPACE_DIR, artifact_path, create_workspace_backend, is_report_path

backend = create_workspace_backend()


def _create_report(path: Path, content: str) -> None:
    """用户指定的路径使用独占创建，避免并发保存覆盖已有报告。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="") as file:
        file.write(content)


@tool
async def save_report(
    markdown: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^# ")],
    report_path: Annotated[str | None, Field(
        description="可选的完整虚拟文件路径，如 /workspace/reports/对比.md。省略时自动命名。"
    )] = None,
) -> str:
    """保存以一级标题开头的 Markdown 交付物，返回虚拟路径和本机路径。"""
    content = markdown + "\n"
    if report_path is None:
        report_path = artifact_path("reports", "md")
        saved = await backend.awrite(report_path, content)
        if saved.error:
            return json.dumps({"status": "error", "error": saved.error}, ensure_ascii=False)
        local_path = WORKSPACE_DIR / saved.path.removeprefix("/workspace/")
    else:
        if not report_path.startswith("/workspace/") or not is_report_path(report_path):
            return json.dumps({"status": "error", "error": "报告路径无效。"}, ensure_ascii=False)
        relative = report_path.removeprefix("/workspace/")
        if any(c in relative for c in '\\:*?"<>|\x00') or relative.endswith("/"):
            return json.dumps({"status": "error", "error": "报告路径无效。"}, ensure_ascii=False)
        local_path = WORKSPACE_DIR / relative
        try:
            if not local_path.resolve().is_relative_to(WORKSPACE_DIR.resolve()):
                return json.dumps({"status": "error", "error": "报告路径无效。"}, ensure_ascii=False)
            await asyncio.to_thread(_create_report, local_path, content)
        except FileExistsError:
            return json.dumps({"status": "error", "error": "报告文件已存在。"}, ensure_ascii=False)
        except (OSError, RuntimeError):
            return json.dumps({"status": "error", "error": "报告写入失败。"}, ensure_ascii=False)
    result = {
        "status": "success",
        "title": markdown.splitlines()[0].removeprefix("# "),
        "report_path": report_path,
        "local_path": local_path.as_posix(),
        "characters": len(markdown),
    }
    return json.dumps(result, ensure_ascii=False)
