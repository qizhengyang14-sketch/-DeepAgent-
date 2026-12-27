"""每个 Worker 独立管理尚未使用的沙箱，任务结束后销毁并补充。"""

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import monotonic

from langchain_opensandbox import OpenSandboxBackend
from opensandbox import SandboxSync
from opensandbox.exceptions.sandbox import SandboxApiException

from config import SANDBOX_POOL_SIZE, SANDBOX_MAX_IDLE_SECONDS, SANDBOX_COMMAND_TIMEOUT_SECONDS
from src.agent.backends.sandbox import create_sandbox
from src.agent.middleware.analysis_workspace import AnalysisWorkspaceMiddleware, skills_version


logger = logging.getLogger(__name__)


@dataclass
class PreparedSandbox:
    sandbox: SandboxSync
    backend: OpenSandboxBackend
    created_at: float
    skill_version: tuple | None = None


async def _create() -> PreparedSandbox:
    creation = asyncio.create_task(asyncio.to_thread(create_sandbox))
    try:
        sandbox = await asyncio.shield(creation)
    except asyncio.CancelledError:
        # 取消等待不会停止创建容器的线程，必须回收后来创建成功的实例。
        sandbox = await creation
        await asyncio.to_thread(sandbox.destroy)
        raise
    return PreparedSandbox(sandbox, OpenSandboxBackend(sandbox=sandbox, timeout=SANDBOX_COMMAND_TIMEOUT_SECONDS), monotonic())


async def _destroy(item: PreparedSandbox):
    try:
        await asyncio.to_thread(item.sandbox.destroy)
    except SandboxApiException as error:
        if error.status_code != 404:
            raise


@asynccontextmanager
async def cold_sandbox():
    """保留原有按需启动方式，供关闭预热及对照测试使用。"""
    item = await _create()
    try:
        yield item
    finally:
        await _destroy(item)


class SandboxPool:
    def __init__(self, size: int | None = None):
        self.size = SANDBOX_POOL_SIZE if size is None else size
        if self.size < 0:
            raise ValueError("SANDBOX_POOL_SIZE 不能小于 0。")
        self._idle: asyncio.Queue[asyncio.Task] = asyncio.Queue()
        self._closed = False

    async def __aenter__(self):
        try:
            for _ in range(self.size):
                self._replenish()
        except BaseException:
            # 进入失败时，外层退出栈还没有注册本池的清理回调。
            await self._close()
            raise
        return self

    async def __aexit__(self, *exc):
        await self._close()

    async def _close(self):
        self._closed = True
        # 等待正在创建的沙箱返回 ID，再销毁，避免线程仍在创建容器时丢失引用。
        while not self._idle.empty():
            task = self._idle.get_nowait()
            try:
                item = await task
                if item is not None:
                    await _destroy(item)
            except Exception:
                logger.exception("空闲沙箱清理失败，继续清理其他容器。")

    def _replenish(self):
        if not self._closed:
            self._idle.put_nowait(asyncio.create_task(self._prewarm()))

    async def _prewarm(self) -> PreparedSandbox | None:
        item = None
        try:
            item = await _create()
            if not self._closed:
                version = skills_version()
                await AnalysisWorkspaceMiddleware(item.backend).upload_skills()
                item.skill_version = version
                logger.info("沙箱预热完成 id=%s", item.backend.id)
            return item
        except Exception:
            logger.warning("沙箱预热失败，领取时改为按需创建。", exc_info=True)
            if item is not None:
                await _destroy(item)
            return None

    @asynccontextmanager
    async def acquire(self):
        """每个槽位只会被一个协程领取，使用过的容器不再入池。"""
        if self._closed:
            raise RuntimeError("沙箱池已关闭。")
        if self.size == 0:
            async with cold_sandbox() as item:
                yield item
            return

        slot = await self._idle.get()
        try:
            item = await asyncio.shield(slot)
        except asyncio.CancelledError:
            self._idle.put_nowait(slot)
            raise
        except Exception:
            self._replenish()
            raise
        try:
            if item is not None and (
                monotonic() - item.created_at >= SANDBOX_MAX_IDLE_SECONDS
                or item.skill_version != skills_version()
                or not await asyncio.to_thread(item.sandbox.is_healthy)
            ):
                stale, item = item, None
                await _destroy(stale)
            if item is None:
                item = await _create()
            yield item
        finally:
            try:
                if item is not None:
                    await _destroy(item)
            finally:
                self._replenish()
