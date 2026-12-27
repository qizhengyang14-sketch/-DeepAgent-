"""本地 FastAPI 应用。"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from config import FRONTEND_PORT, HOST
from src.agent.backends.redis_queue import run_queue
from src.agent.backends.runs import run_store
from src.agent.backends.workspace import WORKSPACE_DIR

from .analysis import router as analysis_router
from .chat import router as chat_router
from .threads import router as threads_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Web 进程只管理业务数据库连接和 Redis，不加载模型或 Agent。"""
    async with run_store() as runs, run_queue() as queue:
        app.state.runs = runs
        app.state.queue = queue
        yield


app = FastAPI(title="竞品分析 Agent", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[f"http://{HOST}:{FRONTEND_PORT}", f"http://localhost:{FRONTEND_PORT}"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "X-Confirm-Thread"],
)
app.include_router(threads_router)
app.include_router(chat_router)
app.include_router(analysis_router)


@app.get("/artifact")
async def download_artifact(path: str):
    root = WORKSPACE_DIR.resolve()
    file = (root / path).resolve()
    if not file.is_relative_to(root) or file.suffix.lower() not in {
        ".md", ".csv", ".png", ".xlsx", ".pptx", ".pdf"
    } or not file.is_file():
        raise HTTPException(404, "找不到交付文件")
    return FileResponse(file, filename=file.name)


@app.get("/health")
async def health():
    return {"status": "ok"}
