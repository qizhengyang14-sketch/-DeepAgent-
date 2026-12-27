import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg import Connection
from psycopg.rows import dict_row
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.conninfo import make_conninfo


def postgres_conninfo() -> str:
    load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    return make_conninfo(
        host=os.environ["POSTGRES_HOST"],
        port=os.environ["POSTGRES_PORT"],
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=5,
    )


@asynccontextmanager
async def postgres_memory():
    """在主 Agent 会话期间持有 PostgreSQL 短期记忆和长期存储连接。"""
    conninfo = postgres_conninfo()

    async with (
        AsyncPostgresSaver.from_conn_string(conninfo) as checkpointer,
        AsyncPostgresStore.from_conn_string(conninfo) as store,
    ):
        await checkpointer.setup()
        await store.setup()
        yield checkpointer, store


class AnalysisSaver(PostgresSaver):
    """在 Windows Proactor 循环中通过线程执行同步 PostgreSQL 操作。"""

    async def aget_tuple(self, config):
        return await asyncio.to_thread(self.get_tuple, config)

    async def alist(self, config, *, filter=None, before=None, limit=None):
        def read():
            return list(self.list(config, filter=filter, before=before, limit=limit))

        for item in await asyncio.to_thread(read):
            yield item

    async def aput(self, config, checkpoint, metadata, new_versions):
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id):
        await asyncio.to_thread(self.delete_thread, thread_id)

    async def aget_delta_channel_history(self, *, config, channels):
        return await asyncio.to_thread(self.get_delta_channel_history, config=config, channels=channels)


def open_analysis_saver():
    conninfo = postgres_conninfo()
    with Connection.connect(conninfo, autocommit=True) as db:
        db.execute("CREATE SCHEMA IF NOT EXISTS analysis_checkpoints")
    scoped = make_conninfo(conninfo, options="-c search_path=analysis_checkpoints")
    connection = Connection.connect(scoped, autocommit=True, prepare_threshold=0, row_factory=dict_row)
    try:
        saver = AnalysisSaver(connection)
        saver.setup()
        return saver
    except BaseException:
        connection.close()
        raise


@asynccontextmanager
async def analysis_checkpointer():
    saver = await asyncio.to_thread(open_analysis_saver)
    try:
        yield saver
    finally:
        await asyncio.to_thread(saver.conn.close)
