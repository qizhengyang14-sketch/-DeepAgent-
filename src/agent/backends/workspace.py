from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import uuid4

from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend, StoreBackend
from deepagents.backends.protocol import BackendProtocol
from deepagents.backends.utils import validate_path
from langgraph.runtime import Runtime
from pydantic import BaseModel, ConfigDict

ANALYSIS_SERVER_URL = "http://127.0.0.1:2024"
PROJECT_ROOT = Path(__file__).resolve().parents[3]
WORKSPACE_DIR = PROJECT_ROOT / "src" / "download"
SKILLS_DIR = PROJECT_ROOT / "src" / "skills"
RESEARCH_MEMORY_PATH = "/memories/research/"


def is_report_path(path: str) -> bool:
    """识别工作区内的 Markdown 交付物，研究笔记保留独立路由。"""
    if not isinstance(path, str):
        return False
    try:
        normalized = PurePosixPath(validate_path(path, allowed_prefixes=["/workspace/"]))
    except ValueError:
        return False
    return (
        normalized.suffix.lower() in {".md", ".markdown"}
        and normalized.parts[2].casefold() != "research"
        and not PureWindowsPath(normalized.name).is_reserved()
    )


class MemoryContext(BaseModel):
    model_config = ConfigDict(frozen=True)
    user_id: str = "local-user"
    org_id: str = "default-org"


def assistant_namespace(rt: Runtime[MemoryContext] | None) -> tuple[str, ...]:
    server_info = getattr(rt, "server_info", None)
    if server_info:
        return (server_info.assistant_id,)
    return ("local-agent",)


def user_namespace(rt: Runtime[MemoryContext] | None) -> tuple[str, ...]:
    server_info = getattr(rt, "server_info", None)
    if server_info and server_info.user:
        return (server_info.user.identity,)
    context = getattr(rt, "context", None)
    return (getattr(context, "user_id", MemoryContext().user_id),)


def org_namespace(rt: Runtime[MemoryContext] | None) -> tuple[str, ...]:
    context = getattr(rt, "context", None)
    return (getattr(context, "org_id", MemoryContext().org_id),)


def create_workspace_backend(*, include_memory: bool = False) -> CompositeBackend:
    """提供会话临时文件、共享工作目录和主 Agent 的跨会话记忆。"""
    routes: dict[str, BackendProtocol] = {
        "/workspace/": FilesystemBackend(root_dir=WORKSPACE_DIR, virtual_mode=True),
    }
    if include_memory:
        routes.update({
            # 用户偏好、项目资料和研究笔记共用用户空间，保留各自的相对目录。
            "/memories/": StoreBackend(namespace=user_namespace),
            "/memories/agent/": StoreBackend(namespace=assistant_namespace),
            "/memories/org/": StoreBackend(namespace=org_namespace),
        })
    return CompositeBackend(default=StateBackend(), routes=routes)


def artifact_path(directory: str, extension: str) -> str:
    """为每份成果生成独立路径，避免并行子任务互相覆盖。"""
    return f"/workspace/{directory}/{uuid4().hex}.{extension}"
