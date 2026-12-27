"""本地 LangGraph Agent Server 的分析资源生命周期。"""
from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.agent.backends.sandbox_pool import SandboxPool
from src.agent.subagent import analysis

analysis_graph = analysis.analysis


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with SandboxPool() as pool:
        analysis.pool = pool
        try:
            yield
        finally:
            analysis.pool = None


app = FastAPI(lifespan=lifespan)
