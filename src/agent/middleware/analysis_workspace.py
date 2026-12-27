import json
import re
import shlex
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import uuid4

from deepagents.middleware._utils import append_to_system_message
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_opensandbox import OpenSandboxBackend
from pydantic import BaseModel, ValidationError, model_validator

from config import ANALYSIS_MODEL_LIMIT, ANALYSIS_TOOL_LIMIT
from src.agent.backends.workspace import SKILLS_DIR, WORKSPACE_DIR


OUTPUT_DIRS = ("analysis", "charts", "tables", "presentations", "output")
OUTPUT_TYPES = {
    ".png": "charts", ".jpg": "charts", ".jpeg": "charts", ".svg": "charts", ".webp": "charts",
    ".csv": "tables", ".xlsx": "tables", ".xls": "tables",
    ".pptx": "presentations",
}


class AnalysisFiles(BaseModel):
    """分析委派首行的文件声明。两个列表都允许为空。"""

    input_files: list[str]
    expected_outputs: list[str]

    @model_validator(mode="after")
    def check_paths(self):
        for path in [*self.input_files, *self.expected_outputs]:
            parts = PurePosixPath(path).parts
            if (parts[:2] != ("/", "workspace") or len(parts) < 3 or ".." in parts
                    or "\\" in path or ":" in path or path != str(PurePosixPath(path))):
                raise ValueError("文件路径必须是 /workspace/ 下的完整路径。")
        for path in self.expected_outputs:
            parts = PurePosixPath(path).parts
            if len(parts) < 4 or parts[2] not in OUTPUT_DIRS:
                raise ValueError("预期成果必须位于指定的成果目录中。")
        if set(self.input_files) & set(self.expected_outputs):
            raise ValueError("输入文件和预期成果必须使用不同路径。")
        return self


def parse_analysis_files(description: str) -> AnalysisFiles | None:
    """旧版纯文本委派返回 None。声明有误时拒绝执行，避免误传文件。"""
    if not description.strip():
        raise ValueError("请提供分析任务说明。")
    first_line = description.lstrip().partition("\n")[0]
    if not first_line.startswith("{") or not any(
        field in first_line for field in ("input_files", "expected_outputs")
    ):
        return None
    try:
        return AnalysisFiles.model_validate_json(first_line)
    except ValidationError as error:
        detail = error.errors(include_input=False)[0]
        if detail["type"] == "value_error":
            raise ValueError(str(detail["ctx"]["error"])) from error
        raise ValueError("首行须为包含 input_files 和 expected_outputs 两个字符串数组的单行 JSON。") from error


def skill_paths():
    """预热和实际上传共用同一份文件清单。"""
    for directory in sorted(SKILLS_DIR.iterdir()):
        if directory.is_dir() and (directory / "SKILL.md").is_file():
            for file in sorted(directory.rglob("*")):
                if file.is_file():
                    if not file.resolve().is_relative_to(SKILLS_DIR.resolve()):
                        raise ValueError(f"Skill 文件超出本地 skills 目录：{file}")
                    yield file


def skills_version() -> tuple:
    """本地 Skills 增删或改动后，旧预热容器不能继续使用。"""
    return tuple((path, path.stat().st_mtime_ns) for path in skill_paths())


class AnalysisWorkspaceMiddleware(AgentMiddleware):
    """开工前上传 Skills 和输入文件，结束时下载成果并返回文件清单。"""

    def __init__(
        self, backend: OpenSandboxBackend, declaration: AnalysisFiles | None = None, *, skills_preloaded: bool = False,
    ):
        self.skills_preloaded = skills_preloaded
        self.backend = backend
        self.declaration = declaration
        self.task_id = uuid4().hex
        self.errors: list[str] = []
        self.input_hashes: dict[str, bytes] = {}
        self.artifacts: list[dict] = []
        self.downloaded_paths: set[str] = set()
        self.expected_outputs: set[str] = set()
        self.preview_read = False
        self.verified_files = None
        self.chart_task = False
        self.task_description = ""

    async def upload_skills(self):
        """在沙箱中保留本地 Skill 的目录结构，并上传完整文件。"""
        files = []
        directories = {"/skills"}
        skill_dirs = set()
        for local_file in skill_paths():
            relative_path = local_file.relative_to(SKILLS_DIR)
            skill_dirs.add(relative_path.parts[0])
            sandbox_path = PurePosixPath("/skills") / relative_path.as_posix()
            directories.add(str(sandbox_path.parent))
            files.append((str(sandbox_path), local_file.read_bytes()))

        result = await self.backend.aexecute(
            "mkdir -p " + " ".join(shlex.quote(path) for path in sorted(directories))
        )
        if result.exit_code != 0:
            raise RuntimeError(f"创建沙箱 Skills 目录失败：{result.output}")

        if files:
            responses = await self.backend.aupload_files(files)
            errors = [f"{response.path}: {response.error}" for response in responses if response.error]
            if len(responses) != len(files):
                errors.append("Skill 上传结果数量与文件数量不一致。")
            if errors:
                raise RuntimeError("Skill 上传失败：" + "\n".join(errors))

        print(f"[Skills] 已上传 {len(skill_dirs)} 个 Skill，共 {len(files)} 个文件。", flush=True)

    def _legacy_inputs(self, description: str, workspace) -> set[str]:
        """兼容旧版纯文本委派，根据本地文件是否存在识别输入。"""
        requested = set(re.findall(r"/workspace/(?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]{1,12}\b", description))
        for local_file in workspace.rglob("*"):
            sandbox_path = f"/workspace/{local_file.relative_to(workspace).as_posix()}"
            if local_file.is_file() and sandbox_path in description:
                requested.add(sandbox_path)
        for path in sorted(requested):
            parts = PurePosixPath(path).parts
            local_file = workspace / path.removeprefix("/workspace/")
            if len(parts) >= 4 and parts[2] in OUTPUT_DIRS and ".." not in parts and not local_file.is_file():
                self.expected_outputs.add(path)
        return requested - self.expected_outputs

    async def abefore_agent(self, state, runtime):
        """按声明上传输入，预期成果只创建父目录，交付时再验收。"""
        description = "\n".join(message.text for message in state["messages"] if isinstance(message, HumanMessage))
        self.task_description = description
        if self.declaration is None:
            self.declaration = parse_analysis_files(description)
        workspace = WORKSPACE_DIR.resolve()
        if self.declaration is not None:
            requested = set(self.declaration.input_files)
            self.expected_outputs = set(self.declaration.expected_outputs)
        else:
            requested = self._legacy_inputs(description, workspace)
        self.chart_task = any(path.lower().endswith(".png") for path in self.expected_outputs)
        if not self.skills_preloaded:
            await self.upload_skills()
        directories = {f"/workspace/{name}" for name in ("research", "reports", *OUTPUT_DIRS)}
        directories.update(str(PurePosixPath(path).parent) for path in self.expected_outputs)

        files = []
        for sandbox_path in sorted(requested):
            local_file = (workspace / sandbox_path.removeprefix("/workspace/")).resolve()
            if not local_file.is_relative_to(workspace) or not local_file.is_file():
                self.errors.append(f"输入文件不存在或不可访问：{sandbox_path}")
                continue
            try:
                files.append((sandbox_path, local_file.read_bytes()))
                directories.add(str(PurePosixPath(sandbox_path).parent))
            except OSError as error:
                self.errors.append(f"读取输入文件 {sandbox_path} 失败：{error}")

        result = await self.backend.aexecute(
            "mkdir -p " + " ".join(shlex.quote(path) for path in sorted(directories))
        )
        if result.exit_code != 0:
            raise RuntimeError(f"创建沙箱工作目录失败：{result.output}")

        uploaded = []
        if files:
            input_hashes = {path: sha256(content).digest() for path, content in files}
            responses = await self.backend.aupload_files(files)
            if len(responses) != len(files):
                self.errors.append("输入文件上传结果数量与文件数量不一致。")
            for response in responses:
                if response.error:
                    self.errors.append(f"上传 {response.path} 失败：{response.error}")
                else:
                    uploaded.append(response.path)
                    self.input_hashes[response.path] = input_hashes[response.path]
        if files or self.errors:
            print(f"[Workspace] 已上传 {len(uploaded)} 个输入文件。", flush=True)
            details = {"uploaded_workspace_files": uploaded, "upload_errors": self.errors}
            # 小型 JSON 调研材料直接随任务提供，省去逐个读取和目录探查。
            if self.chart_task and sum(len(content) for _, content in files) <= 24000:
                data = {}
                for path, content in files:
                    if path in uploaded and path.lower().endswith(".json"):
                        try:
                            data[path] = json.loads(content)
                        except ValueError:
                            continue
                if data:
                    details["input_data"] = data
                    details["instruction"] = "以下资料已读取，直接用一个 Python 脚本生成所有文件，无需再次读取这些 JSON。"
            return {"messages": [HumanMessage(content=json.dumps(details, ensure_ascii=False))]}

    async def awrap_tool_call(self, request, handler):
        """只读一次预览图，优先完成其他交付物。"""
        call = request.tool_call
        path = call["args"].get("file_path", "")
        if call["name"] != "read_file" or not str(path).lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            return await handler(request)
        if self.declaration and path in self.declaration.input_files:
            return await handler(request)
        if self.preview_read:
            return ToolMessage(
                name=call["name"], tool_call_id=call["id"], status="error",
                content="已检查过预览图，请完成剩余文件并直接总结，不要再生成或读取预览。",
            )
        # 并行调用在第一次 await 前占用预览名额；读取失败时允许重试。
        self.preview_read = True
        try:
            result = await handler(request)
        except Exception:
            self.preview_read = False
            raise
        if isinstance(result, ToolMessage) and result.status == "error":
            self.preview_read = False
        return result

    @staticmethod
    def _valid_file(file) -> bool:
        if file.error or not file.content:
            return False
        return not file.path.lower().endswith(".png") or (
            file.content.startswith(b"\x89PNG\r\n\x1a\n")
            and file.content.endswith(b"IEND\xaeB\x60\x82")
        )

    async def _missing_outputs(self) -> set[str] | None:
        """按声明检查文件，PNG 同时检查签名和完整的结束块。"""
        if not self.declaration or not self.expected_outputs:
            return None
        paths = sorted(self.expected_outputs)
        try:
            files = await self.backend.adownload_files(paths)
        except Exception:
            return None
        missing = set(paths) - {file.path for file in files if self._valid_file(file)}
        if not missing:
            # 后续只做文本总结，直接复用已验收的文件。
            self.verified_files = files
        return missing

    async def awrap_model_call(self, request, handler):
        """在接近上限时先补齐成果，再用纯文本请求总结。"""
        state = request.state
        count = state.get("run_model_call_count", 0)
        remaining = min(ANALYSIS_MODEL_LIMIT - count, ANALYSIS_TOOL_LIMIT - state.get("tool_call_count", 0))
        last = state["messages"][-1]
        rendered = self.chart_task and isinstance(last, ToolMessage) and last.name == "execute"
        if not rendered and remaining > 9:
            return await handler(request)
        missing = await self._missing_outputs()
        if remaining <= 1 or (missing == set() and (self.chart_task or self.preview_read)):
            # 不携带工具调用历史和图片，防止模型继续输出伪工具指令。
            evidence = [m.text[:1800] for m in state["messages"]
                        if isinstance(m, ToolMessage) and m.name in ("read_file", "execute")
                        and m.status != "error" and isinstance(m.content, str)]
            task = self.task_description[:10000]
            inputs = [m.text for m in state["messages"] if isinstance(m, HumanMessage)
                      and m.text.startswith('{"uploaded_workspace_files"')]
            summary_input = json.dumps({
                "任务": task, "输入资料": inputs[-1:], "可用证据": evidence[-12:],
                "缺少的文件": sorted(missing) if missing is not None else "待程序核验",
            }, ensure_ascii=False)
            request = request.override(
                messages=[HumanMessage(content=summary_input)], tools=[], tool_choice=None,
                system_message=SystemMessage(content=(
                    "只输出中文分析结论，说明依据和数据缺口。禁止工具调用、代码和指令标记。"
                    "仅以给定资料为依据，不要猜测或声明未确认的交付物已完成。"
                )),
            )
        elif missing and (remaining <= 9 or len(missing) < len(self.expected_outputs)):
            hint = (
                f"还可调用模型 {ANALYSIS_MODEL_LIMIT - count} 次，最后一次用于总结。"
                f"尚未生成：{', '.join(sorted(missing))}。立即优先生成所有缺失文件，"
                "不要再调整已有图表或读取预览。尽量一次执行完成，并核对文件列表。"
            )
            request = request.override(system_message=append_to_system_message(request.system_message, hint))
        return await handler(request)

    async def download_artifacts(self):
        """下载实际生成的成果；任务提前结束时也可以调用。"""
        if self.declaration is not None:
            # 已知完整路径时直接下载，避免扫描及同名文件误匹配。
            paths = sorted(self.expected_outputs - self.downloaded_paths)
        else:
            paths = await self._legacy_outputs()
        if not paths:
            return
        try:
            responses = self.verified_files or await self.backend.adownload_files(paths)
        except Exception as error:
            self.errors.append(f"下载沙箱成果失败：{error}")
            return
        if len(responses) != len(paths):
            self.errors.append("沙箱成果下载结果数量与文件数量不一致。")

        for response in responses:
            if response.error or not response.content:
                self.errors.append(f"下载 {response.path} 失败：{response.error or '未返回文件内容'}")
                continue
            if not self._valid_file(response):
                self.errors.append(f"图片不完整：{response.path}")
                continue
            self._save_artifact(response)

    async def _legacy_outputs(self) -> list[str]:
        """无文件声明时扫描约定的成果目录。"""
        try:
            matches = await self.backend.aglob("**/*", path="/workspace")
        except Exception as error:
            self.errors.append(f"扫描沙箱成果失败：{error}")
            return []
        if matches.error or matches.truncated:
            self.errors.append(f"扫描沙箱成果失败：{matches.error or '结果被截断'}")
            return []

        paths = []
        for item in matches.matches or []:
            path = PurePosixPath(item["path"])
            if item.get("is_dir") or str(path) in self.downloaded_paths:
                continue
            if len(path.parts) >= 4 and path.parts[:2] == ("/", "workspace") and path.parts[2] in OUTPUT_DIRS:
                paths.append(str(path))
        return paths

    def _save_artifact(self, response):
        # 跳过未修改的输入文件。
        if self.input_hashes.get(response.path) == sha256(response.content).digest():
            return
        if not response.content:
            self.errors.append(f"下载 {response.path} 失败：文件为空")
            return

        sandbox_path = PurePosixPath(response.path)
        directory = sandbox_path.parts[2]
        relative_path = sandbox_path.relative_to(f"/workspace/{directory}")
        if directory == "output":
            directory = OUTPUT_TYPES.get(sandbox_path.suffix.lower(), "analysis")
        output_root = WORKSPACE_DIR / directory / self.task_id
        try:
            local_file = (output_root / str(relative_path)).resolve()
            if not local_file.is_relative_to(output_root.resolve()):
                raise ValueError("成果路径超出目标目录")
            local_file.parent.mkdir(parents=True, exist_ok=True)
            if local_file.is_file() and local_file.read_bytes() == response.content:
                self.downloaded_paths.add(response.path)
                return
            with local_file.open("xb") as file:
                file.write(response.content)
        except (ValueError, OSError) as error:
            self.errors.append(f"保存 {response.path} 失败：{error}")
            return

        self.artifacts.append({
            "type": directory,
            "file_path": f"/workspace/{local_file.relative_to(WORKSPACE_DIR.resolve()).as_posix()}",
            "local_path": local_file.as_posix(),
            "size_bytes": len(response.content),
        })
        self.downloaded_paths.add(response.path)

    async def publish_result(self, summary: str, *, failure: str | None = None):
        """先保存沙箱成果，再根据运行及文件交接结果生成回传清单。"""
        await self.download_artifacts()
        errors = [*self.errors]
        for path in sorted(self.expected_outputs - self.downloaded_paths):
            if self.declaration is None and path.startswith("/workspace/output/"):
                directory = OUTPUT_TYPES.get(PurePosixPath(path).suffix.lower(), "analysis")
                if path.replace("/workspace/output/", f"/workspace/{directory}/", 1) in self.downloaded_paths:
                    continue
            if not any(path in error for error in errors):
                errors.append(f"未找到或未能保存任务中指定的文件：{path}")
        if failure:
            errors.append(failure)
        if errors:
            status = "partial" if self.artifacts else "error"
        else:
            status = "success"
        result = {
            "status": status,
            "summary": summary,
            "artifacts": self.artifacts,
            "errors": errors,
        }
        return {"messages": [AIMessage(content=json.dumps(result, ensure_ascii=False))]}

    async def aafter_agent(self, state, runtime):
        """正常结束时下载文件，并回传结构化成果清单。"""
        summary = next((message.text for message in reversed(state["messages"])
                        if isinstance(message, AIMessage) and message.text), "")
        if state.get("jump_to") == "end":
            return await self.publish_result("分析提前结束，已尝试保留现有成果。", failure=summary)
        if not summary.strip() or "DSML" in summary or "<tool_call" in summary:
            return await self.publish_result(
                "已保存可用成果，未取得有效分析结论。", failure="模型未返回有效的文字总结。",
            )
        return await self.publish_result(summary)
