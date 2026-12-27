"""PostgreSQL 保存运行输入和状态，Redis 只负责通知 Worker。"""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.agent.backends.postgres import postgres_conninfo


class RunConflict(Exception):
    """同一会话已有未结束的运行，或审核与当前运行不匹配。"""


@dataclass(frozen=True)
class Dispatch:
    """一次入队。审核恢复沿用 run_id，使用新的事件流。"""

    run_id: str
    thread_id: str
    dispatch_id: str

    @property
    def identity(self) -> dict[str, str]:
        return {"thread_id": self.thread_id, "run_id": self.run_id}


def failure_message(code: str | None) -> str:
    return {
        "model_balance": "模型服务余额不足（HTTP 402），请补充额度后在原会话继续。",
        "review_mismatch": "审批已失效，请重新提交需求生成计划。",
        "thread_lock_failed": "会话锁获取失败，请稍后重试。",
        "recursion_limit": "任务达到执行步数上限，请缩小需求范围后重试。",
    }.get(code, "任务执行失败，请重新提交需求。")


class RunStore:
    def __init__(self, connection: AsyncConnection):
        self.connection = connection

    async def setup(self):
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                run_id UUID PRIMARY KEY,
                thread_id UUID NOT NULL,
                status TEXT NOT NULL CHECK (status IN (
                    'queued', 'running', 'waiting_review', 'completed', 'failed', 'stopped'
                )),
                interrupt_id TEXT,
                error_code TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                started_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                finished_at TIMESTAMPTZ,
                owner_pid INTEGER NOT NULL DEFAULT pg_backend_pid()
            )
        """)
        await self.connection.execute("""
            ALTER TABLE runs
            ADD COLUMN IF NOT EXISTS priority BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS stop_requested BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS analysis_tasks JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN IF NOT EXISTS result JSONB,
            ADD COLUMN IF NOT EXISTS task_input JSONB,
            ADD COLUMN IF NOT EXISTS dispatch_id UUID
        """)
        # 旧库的状态约束需要升级。多个 Worker 同时启动时只迁移一次。
        async with self.connection.transaction():
            await self.connection.execute("SELECT pg_advisory_xact_lock(hashtext('deepagent.runs.status'))")
            await self.connection.execute("""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conrelid = 'runs'::regclass AND conname = 'runs_status_check'
                          AND pg_get_constraintdef(oid) NOT LIKE '%stopped%'
                    ) THEN
                        ALTER TABLE runs DROP CONSTRAINT runs_status_check;
                        ALTER TABLE runs ADD CONSTRAINT runs_status_check CHECK (
                            status IN ('queued', 'running', 'waiting_review', 'completed', 'failed', 'stopped')
                        );
                    END IF;
                END $$;
            """)
            # 排队消息允许多条，执行和审批仍互斥。先建立新约束再移除旧索引。
            await self.connection.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS runs_one_executing_per_thread
                ON runs (thread_id) WHERE status IN ('running', 'waiting_review')
            """)
            await self.connection.execute("DROP INDEX IF EXISTS runs_one_active_per_thread")
        await self.recover_abandoned()

    async def recover_abandoned(self):
        """只回收失去数据库连接的执行，保留可补领的 queued 任务和待审核任务。"""
        await self.connection.execute("""
            UPDATE runs SET status = CASE WHEN stop_requested THEN 'stopped' ELSE 'failed' END,
                error_code = CASE WHEN stop_requested THEN NULL ELSE 'server_stopped' END,
                updated_at = now(), finished_at = now()
            WHERE (status = 'running' OR (status = 'queued' AND task_input IS NULL))
              AND NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = runs.owner_pid)
        """)

    async def create(self, thread_id: str, message: str, *, enqueue: bool = False) -> Dispatch:
        job = Dispatch(uuid4().hex, thread_id, uuid4().hex)
        payload = {"type": "message", "message": message, "message_id": uuid4().hex}
        cursor = await self.connection.execute("""
            INSERT INTO runs (run_id, thread_id, dispatch_id, status, task_input)
            SELECT %s, %s, %s, 'queued', %s || jsonb_build_object('after_stop', COALESCE((
                SELECT status IN ('stopped', 'failed') FROM runs WHERE thread_id = %s
                ORDER BY created_at DESC, run_id DESC LIMIT 1
            ), FALSE))
            WHERE %s OR NOT EXISTS (
                SELECT 1 FROM runs WHERE thread_id = %s AND status IN ('queued','running','waiting_review')
            )
        """, (job.run_id, thread_id, job.dispatch_id, Jsonb(payload), thread_id, enqueue, thread_id))
        if not cursor.rowcount:
            raise RunConflict("该会话已有未结束的任务。")
        return job

    async def interrupt(self, thread_id: str, message: str) -> Dispatch:
        """停止本会话旧执行并写入新请求。运行中的 Worker 清理完毕后才释放执行权。"""
        job = Dispatch(uuid4().hex, thread_id, uuid4().hex)
        payload = {"type": "message", "message": message, "message_id": uuid4().hex}
        cursor = await self.connection.execute("""
            WITH interrupted AS (
                UPDATE runs SET stop_requested = TRUE,
                    status = CASE WHEN status = 'running' THEN 'running' ELSE 'stopped' END,
                    interrupt_id = NULL, updated_at = now(),
                    finished_at = CASE WHEN status = 'running' THEN NULL ELSE now() END
                WHERE thread_id = %s AND status IN ('queued','running','waiting_review')
                RETURNING created_at, task_input
            )
            INSERT INTO runs (run_id, thread_id, dispatch_id, status, task_input)
            SELECT %s, %s, %s, 'queued', %s || jsonb_build_object(
                'after_stop', EXISTS (SELECT 1 FROM interrupted) OR COALESCE((
                    SELECT status IN ('stopped', 'failed') FROM runs WHERE thread_id = %s
                    ORDER BY created_at DESC, run_id DESC LIMIT 1
                ), FALSE),
                'previous_inputs', COALESCE((
                    SELECT jsonb_agg(item ORDER BY created_at, position)
                    FROM interrupted
                    CROSS JOIN LATERAL jsonb_array_elements(
                        COALESCE(task_input->'previous_inputs', '[]'::jsonb) ||
                        jsonb_build_array(jsonb_build_object(
                            'message', task_input->>'message', 'message_id', task_input->>'message_id'
                        ))
                    ) WITH ORDINALITY AS inputs(item, position)
                ), '[]'::jsonb)
            )
            WHERE EXISTS (SELECT 1 FROM runs WHERE thread_id = %s)
        """, (thread_id, job.run_id, thread_id, job.dispatch_id, Jsonb(payload), thread_id, thread_id))
        if not cursor.rowcount:
            raise RunConflict("会话不存在或已删除，请新建会话。")
        return job

    async def promote(self, thread_id: str, run_id: str) -> Dispatch:
        """将指定的排队消息提升为下一次执行，保留原 run_id 和其他排队消息。"""
        cursor = await self.connection.execute("""
            WITH selected AS (
                SELECT run_id FROM runs
                WHERE thread_id = %s AND run_id = %s AND status = 'queued'
                  AND NOT priority AND task_input->>'type' = 'message'
                FOR UPDATE
            ), head AS (
                SELECT r.run_id FROM runs r
                WHERE r.thread_id = %s AND r.status IN ('running','waiting_review','queued')
                  AND EXISTS (SELECT 1 FROM selected)
                ORDER BY (r.status = 'queued'), r.priority DESC, r.created_at, r.run_id
                LIMIT 1 FOR UPDATE
            ), interrupted AS (
                UPDATE runs SET stop_requested = TRUE,
                    status = CASE WHEN status = 'running' THEN 'running' ELSE 'stopped' END,
                    interrupt_id = NULL, updated_at = now(),
                    finished_at = CASE WHEN status = 'running' THEN NULL ELSE now() END
                WHERE run_id = (SELECT run_id FROM head)
                  AND run_id <> (SELECT run_id FROM selected)
                RETURNING task_input
            )
            UPDATE runs SET priority = TRUE, updated_at = now(),
                task_input = task_input || jsonb_build_object(
                    'after_stop', EXISTS (SELECT 1 FROM interrupted)
                        OR COALESCE((task_input->>'after_stop')::boolean, FALSE),
                    'previous_inputs', COALESCE((
                        SELECT COALESCE(task_input->'previous_inputs', '[]'::jsonb) ||
                            jsonb_build_array(jsonb_build_object(
                                'message', task_input->>'message', 'message_id', task_input->>'message_id'
                            )) FROM interrupted
                    ), '[]'::jsonb)
                )
            WHERE run_id = (SELECT run_id FROM selected)
            RETURNING dispatch_id
        """, (thread_id, run_id, thread_id))
        row = await cursor.fetchone()
        if not row:
            raise RunConflict("这条消息已开始执行、已撤回或已被提升。")
        return Dispatch(run_id, thread_id, row["dispatch_id"].hex)

    async def resume(
        self, thread_id: str, interrupt_id: str, expected_run_id: str | None, decision: dict,
    ) -> Dispatch:
        dispatch_id = uuid4().hex
        # after_stop 只用于新消息接管旧执行，审批恢复必须保留本轮中断点。
        payload = {"type": "review", "interrupt_id": interrupt_id, "decision": decision, "after_stop": False}
        cursor = await self.connection.execute("""
            UPDATE runs SET status = 'queued', interrupt_id = NULL, result = NULL,
                task_input = COALESCE(task_input, '{}'::jsonb) || %s,
                dispatch_id = %s, updated_at = now(), owner_pid = pg_backend_pid()
            WHERE thread_id = %s AND interrupt_id = %s AND status = 'waiting_review'
              AND (%s::uuid IS NULL OR run_id = %s::uuid)
            RETURNING run_id
        """, (Jsonb(payload), dispatch_id, thread_id, interrupt_id, expected_run_id, expected_run_id))
        row = await cursor.fetchone()
        if not row:
            raise RunConflict("审核与当前任务不匹配。")
        return Dispatch(row["run_id"].hex, thread_id, dispatch_id)

    async def claim(self, run_id: str | None) -> tuple[Dispatch, dict] | None:
        """同一个 ID 即使重复投递，也只有一个 Worker 能从 queued 改为 running。"""
        # 只认领各会话最早的一条。审批恢复沿用原 created_at，优先于后续消息。
        cursor = await self.connection.execute("""
            WITH ready AS (
                SELECT r.run_id FROM runs r
                WHERE r.status = 'queued' AND r.task_input IS NOT NULL
                  AND (%s::uuid IS NULL OR r.run_id = %s::uuid)
                  AND NOT EXISTS (
                      SELECT 1 FROM runs other WHERE other.thread_id = r.thread_id
                        AND (other.status IN ('running', 'waiting_review')
                          OR (other.status = 'queued'
                              AND (NOT other.priority, other.created_at, other.run_id) < (NOT r.priority, r.created_at, r.run_id)))
                  )
                ORDER BY r.priority DESC, r.created_at, r.run_id LIMIT 1 FOR UPDATE OF r SKIP LOCKED
            )
            UPDATE runs SET status = 'running', started_at = COALESCE(started_at, now()),
                updated_at = now(), owner_pid = pg_backend_pid()
            WHERE run_id = (SELECT run_id FROM ready) AND status = 'queued'
            RETURNING run_id, thread_id, dispatch_id, task_input
        """, (run_id, run_id))
        row = await cursor.fetchone()
        if not row:
            return None
        job = Dispatch(row["run_id"].hex, row["thread_id"].hex, row["dispatch_id"].hex)
        return job, row["task_input"]

    async def next_queued(self, thread_id: str) -> Dispatch | None:
        cursor = await self.connection.execute("""
            SELECT run_id, dispatch_id FROM runs WHERE thread_id = %s AND status = 'queued'
              AND NOT EXISTS (
                  SELECT 1 FROM runs WHERE thread_id = %s AND status IN ('running','waiting_review')
              )
            ORDER BY priority DESC, created_at, run_id LIMIT 1
        """, (thread_id, thread_id))
        row = await cursor.fetchone()
        return Dispatch(row["run_id"].hex, thread_id, row["dispatch_id"].hex) if row else None

    async def record_analysis(self, job: Dispatch, task_id: str, run_id: str):
        """持久化子任务关联，主任务结束、审批恢复及页面刷新后仍能查询。"""
        await self.connection.execute("""
            UPDATE runs SET analysis_tasks = analysis_tasks || %s
            WHERE run_id = %s AND dispatch_id = %s
        """, (Jsonb({task_id: run_id}), job.run_id, job.dispatch_id))

    async def request_stop(self, thread_id: str, run_id: str) -> tuple[Dispatch, str]:
        """未执行的任务立即停止，执行中的任务由持有会话锁的 Worker 确认停止。"""
        cursor = await self.connection.execute("""
            WITH target AS (
            UPDATE runs SET stop_requested = TRUE,
                status = CASE WHEN status = 'running' THEN 'running' ELSE 'stopped' END,
                finished_at = CASE WHEN status = 'running' THEN NULL ELSE COALESCE(finished_at, now()) END,
                interrupt_id = NULL, updated_at = now()
            WHERE thread_id = %s AND run_id = %s
              AND status IN ('queued', 'running', 'waiting_review', 'stopped')
            RETURNING dispatch_id, status, created_at, thread_id, run_id, priority
            ), cancelled AS (
                UPDATE runs r SET stop_requested = TRUE, status = 'stopped',
                    finished_at = now(), updated_at = now()
                FROM target t
                WHERE r.thread_id = t.thread_id AND r.status = 'queued'
                  AND (NOT r.priority, r.created_at, r.run_id) > (NOT t.priority, t.created_at, t.run_id)
                  AND NOT EXISTS (
                      SELECT 1 FROM runs previous WHERE previous.thread_id = t.thread_id
                        AND previous.status IN ('running','queued','waiting_review')
                        AND (NOT previous.priority, previous.created_at, previous.run_id) < (NOT t.priority, t.created_at, t.run_id)
                  )
            )
            SELECT dispatch_id, status FROM target
        """, (thread_id, run_id))
        row = await cursor.fetchone()
        if not row:
            raise RunConflict("任务已结束或与当前会话不匹配。")
        job = Dispatch(run_id, thread_id, row["dispatch_id"].hex)
        return job, "stopping" if row["status"] == "running" else "stopped"

    async def stop_requested(self, job: Dispatch) -> bool:
        cursor = await self.connection.execute("""
            SELECT stop_requested FROM runs WHERE run_id = %s AND dispatch_id = %s
        """, (job.run_id, job.dispatch_id))
        row = await cursor.fetchone()
        return row is None or row["stop_requested"]

    async def finish(self, job: Dispatch, interrupt_id: str | None, result: dict | None = None) -> str:
        status = "waiting_review" if interrupt_id else "completed"
        cursor = await self.connection.execute("""
            UPDATE runs SET status = CASE WHEN stop_requested THEN 'stopped' ELSE %s END,
                interrupt_id = CASE WHEN stop_requested THEN NULL ELSE %s END,
                result = CASE WHEN stop_requested THEN NULL ELSE %s END, updated_at = now(),
                finished_at = CASE WHEN stop_requested OR %s = 'completed' THEN now() ELSE NULL END
            WHERE run_id = %s AND dispatch_id = %s AND status = 'running'
            RETURNING status
        """, (status, interrupt_id, Jsonb(result), status, job.run_id, job.dispatch_id))
        row = await cursor.fetchone()
        if not row:
            raise RunConflict("任务状态已改变。")
        return row["status"]

    async def fail(self, job: Dispatch, code: str):
        await self.connection.execute("""
            UPDATE runs SET status = CASE WHEN stop_requested THEN 'stopped' ELSE 'failed' END,
                error_code = CASE WHEN stop_requested THEN NULL ELSE %s END,
                updated_at = now(), finished_at = now()
            WHERE run_id = %s AND dispatch_id = %s AND status = 'running'
        """, (code, job.run_id, job.dispatch_id))

    async def get(self, run_id: str) -> dict | None:
        cursor = await self.connection.execute("""
            SELECT run_id, thread_id, status, interrupt_id, error_code,
                created_at, started_at, updated_at, finished_at,
                (status = 'running' AND NOT EXISTS (
                    SELECT 1 FROM pg_stat_activity WHERE pid = runs.owner_pid
                )) AS abandoned
            FROM runs WHERE run_id = %s
        """, (run_id,))
        row = await cursor.fetchone()
        if row and row.pop("abandoned"):
            await self.recover_abandoned()
            return await self.get(run_id)
        if row is not None:
            row["run_id"] = row["run_id"].hex
            row["thread_id"] = row["thread_id"].hex
        return row


@asynccontextmanager
async def run_store():
    """业务状态使用独立连接，避免与 checkpoint 的事务相互影响。"""
    async with await AsyncConnection.connect(postgres_conninfo(), autocommit=True, row_factory=dict_row) as db:
        store = RunStore(db)
        await store.setup()
        yield store
