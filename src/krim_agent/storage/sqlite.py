"""独立 SQLite：显式写端锁、有限事务、纯只读打开、提交回程只核实。"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar, cast

from pydantic import JsonValue
from sqlalchemy import UniqueConstraint, delete, event, func, insert, select, update
from sqlalchemy.engine import URL, RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from krim_agent.config import Settings
from krim_agent.contracts import (
    TERMINAL,
    RunEvent,
    RunRequest,
    RunStatus,
    RunView,
    ServiceError,
    check_json,
    encoded,
    fingerprint,
)
from krim_agent.evaluation.types import DatasetRevision, EvalRequest, FreezeRequest
from krim_agent.runtime.contracts import RunEventPage, RunSnapshot, settled

from . import sessions as session_sql
from . import work as work_sql
from .account_models import ACCOUNT_TABLE_NAMES, ACCOUNT_TABLES
from .channel_models import CHANNEL_TABLE_NAMES, CHANNEL_TABLES
from .collaboration_execution_models import (
    CONTINUATION_TABLE_NAMES,
    EXECUTION_TABLE_NAMES,
    EXECUTION_TABLES,
    migrate_collaboration_execution,
)
from .collaboration_models import COLLABORATION_TABLE_NAMES, COLLABORATION_TABLES
from .collaboration_resource_host_models import (
    RESOURCE_HOST_TABLE_NAMES,
    RESOURCE_HOST_TABLES,
    migrate_resource_host,
)
from .collaboration_resource_models import (
    COLLABORATION_RESOURCE_TABLE_NAMES,
    COLLABORATION_RESOURCE_TABLES,
)
from .context_models import CONTEXT_TABLE_NAMES, CONTEXT_TABLES
from .dependency_models import DEPENDENCY_TABLE_NAMES, DEPENDENCY_TABLES
from .development_models import DEVELOPMENT_TABLE_NAMES, DEVELOPMENT_TABLES
from .execution_environment_models import (
    EXECUTION_ENVIRONMENT_TABLE_NAMES,
    EXECUTION_ENVIRONMENT_TABLES,
)
from .execution_policy_models import EXECUTION_POLICY_TABLE_NAMES, EXECUTION_POLICY_TABLES
from .extension_models import (
    EXTENSION_TABLE_NAMES,
    EXTENSION_TABLES,
    migrate_memory_scopes,
)
from .goal_models import GOAL_TABLE_NAMES, GOAL_TABLES
from .interaction_models import (
    CHILD_INTERACTION_TABLE_NAMES,
    INTERACTION_TABLE_NAMES,
    INTERACTION_TABLES,
)
from .mcp_models import MCP_TABLE_NAMES, MCP_TABLES
from .model_gateway_models import MODEL_GATEWAY_TABLE_NAMES, MODEL_GATEWAY_TABLES
from .models import (
    dataset_revisions,
    eval_items,
    evaluations,
    metadata,
    park_checkpoints,
    run_events,
    runs,
    session_controls,
    sessions,
    turns,
)
from .peer_workspace_models import PEER_WORKSPACE_TABLE_NAMES, PEER_WORKSPACE_TABLES
from .planning_models import PLANNING_TABLE_NAMES, PLANNING_TABLES
from .preview_models import PREVIEW_TABLE_NAMES, PREVIEW_TABLES
from .project_membership_models import PROJECT_MEMBERSHIP_TABLE_NAMES, PROJECT_MEMBERSHIP_TABLES
from .sandbox_models import SANDBOX_TABLE_NAMES, SANDBOX_TABLES
from .session_lifecycle_models import (
    SESSION_LIFECYCLE_TABLE_NAMES,
    SESSION_LIFECYCLE_TABLES,
)
from .session_origins import ORIGIN_TABLE_NAMES, ORIGIN_TABLES, migrate_origins
from .sidebar_models import SIDEBAR_TABLE_NAMES, SIDEBAR_TABLES
from .subagent_budget_models import BUDGET_TABLE_NAMES, BUDGET_TABLES
from .subagent_models import SUBAGENT_TABLE_NAMES, SUBAGENT_TABLES
from .subagent_team_models import TEAM_TABLE_NAMES, TEAM_TABLES

APPLICATION_ID = 0x4B4C4331
# 16：开发预览绑定与浏览器凭据；15：开发环境、统一操作回执与进程；14：会话归档；
# 13：长任务；12：账号MCP；17：会话侧栏呈现
# 18：会话计划、用户提问、压缩请求与项目记忆作用域。
# 19: project capability ceilings and independent session execution policies.
# 20: 子代理树/成员/驻留/任务/消息/结果/通知、child_run ownership 映射、
#     Team 任务板与持久请求预算。
# 21: 侧栏布局按实际项目归组，保留独立显示别名（无列变更）。
# 22: account model gateways, immutable credential revisions and mutation receipts.
# 23: peer conversations, shared resources and durable channel inbox/outbox.
# 24: host-verified process stop receipts for resource reconciliation.
# 25: peer execution threads, authority segments, deliveries and publication proofs.
# 26: 项目级默认执行环境偏好（脚本沙箱/开发工作区）；只存偏好，不创建环境。
# 27: peer 副本选择、准备回执、不可变产物与显式处置动作。
# 28: child Run 独立规划模式；29：协作会话来源与群聊项目变更回执。
# 30: 受限失败通知协议；旧程序不得把通知投递当作原任务重新执行。
# 31: 项目依赖准备与受控下载配置表。
# 32: 核心热表二级索引补齐（无表/列结构变化）。
SCHEMA_VERSION = 32

_HOT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS ix_runs_status ON runs (status)",
    "CREATE INDEX IF NOT EXISTS ix_runs_created_at_id ON runs (created_at, id)",
    "CREATE INDEX IF NOT EXISTS ix_sessions_owner_status ON sessions (owner_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_sessions_workspace_owner_created "
    "ON sessions (workspace_id, owner_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_turns_session_status ON turns (session_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_turns_workspace_owner ON turns (workspace_id, owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_session_controls_session_kind_status "
    "ON session_controls (session_id, kind, status)",
    "CREATE INDEX IF NOT EXISTS ix_access_keys_principal_status "
    "ON access_keys (principal_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_account_events_target_at ON account_events (target, at)",
    "CREATE INDEX IF NOT EXISTS ix_observation_outbox_workspace_phase "
    "ON observation_outbox (workspace_id, phase)",
    "CREATE INDEX IF NOT EXISTS ix_observation_outbox_run_id ON observation_outbox (run_id)",
)
GENERAL_TABLE_NAMES = (
    PLANNING_TABLE_NAMES | INTERACTION_TABLE_NAMES | CONTEXT_TABLE_NAMES | GOAL_TABLE_NAMES
)
MEMORY_SCOPE_COLUMNS = {
    "workspace_id", "project_id", "source_kind", "memory_kind", "authorization_turn_id",
}
T = TypeVar("T")


def _log_write_failure(error: BaseException, *, stage: str | None = None) -> None:
    """Report bounded code locations, never exception text, SQL, or parameter values."""
    frames: list[tuple[str, str, int]] = []
    kinds: list[str] = []
    sqlite_codes: list[tuple[int, str]] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(kinds) < 4:
        seen.add(id(current))
        kinds.append(type(current).__name__)
        code = getattr(current, "sqlite_errorcode", None)
        name = getattr(current, "sqlite_errorname", None)
        if (type(code) is int and isinstance(name, str)
                and re.fullmatch(r"SQLITE_[A-Z_]{1,48}", name)):
            sqlite_codes.append((code, name))
        frames.extend([
            (Path(frame.f_code.co_filename).name, frame.f_code.co_name, line)
            for frame, line in traceback.walk_tb(current.__traceback__)
            if "krim_agent" in Path(frame.f_code.co_filename).parts
        ][-12:])
        current = current.__cause__ or current.__context__
    logging.getLogger(__name__).error(
        "Storage write failed: stage=%s sqlite_codes=%s exception_types=%s frames=%s",
        stage, sqlite_codes, kinds, frames,
    )


class SQLiteStore:
    def __init__(
        self,
        engine: AsyncEngine,
        fd: int,
        readonly: bool,
        max_events: int | None,
        *,
        path: Path | None = None,
    ) -> None:
        self.engine, self.fd, self.readonly = engine, fd, readonly
        self.path = path
        self.max_events = max_events
        self.lock = asyncio.Lock()
        self.healthy = True
        self.closed = False
        self.schema_version = SCHEMA_VERSION
        self._run_waiters: dict[str, set[asyncio.Event]] = {}
        self.turn_environment_check: (
            Callable[[AsyncConnection, str], Awaitable[None]] | None
        ) = None
        self.turn_role_prompt: (
            Callable[[AsyncConnection, str], Awaitable[str | None]] | None
        ) = None

    def subscribe_run(self, run_id: str) -> asyncio.Event:
        waiter = asyncio.Event()
        self._run_waiters.setdefault(run_id, set()).add(waiter)
        return waiter

    def unsubscribe_run(self, run_id: str, waiter: asyncio.Event) -> None:
        waiters = self._run_waiters.get(run_id)
        if waiters is not None:
            waiters.discard(waiter)
            if not waiters:
                self._run_waiters.pop(run_id, None)

    def notify_run(self, run_id: str) -> None:
        waiters = self._run_waiters.get(run_id)
        if waiters:
            for waiter in list(waiters):
                waiter.set()

    def _notify_all_runs(self) -> None:
        for waiters in list(self._run_waiters.values()):
            for waiter in list(waiters):
                waiter.set()

    @staticmethod
    async def _validate_schema(
        conn: AsyncConnection, names: set[str], *, version: int = SCHEMA_VERSION,
    ) -> None:
        from .observation_outbox import TABLES

        for name in names:
            table = metadata.tables[name] if name in metadata.tables else TABLES[name]
            info = (await conn.exec_driver_sql(f'PRAGMA table_info("{name}")')).all()
            expected = [
                (c.name, str(c.type).upper(), not c.nullable, c.primary_key) for c in table.columns
                if not (version < 18 and name == "memories" and c.name in MEMORY_SCOPE_COLUMNS)
            ]
            actual = [(row[1], str(row[2]).upper(), bool(row[3]), bool(row[5])) for row in info]
            if actual != expected:
                raise ServiceError("database_invalid")
            uniques = set()
            for row in (await conn.exec_driver_sql(f'PRAGMA index_list("{name}")')).all():
                if row[2]:
                    cols = (
                        await conn.exec_driver_sql(
                            'PRAGMA index_info("' + str(row[1]).replace('"', '""') + '")'
                        )
                    ).all()
                    uniques.add(tuple(c[2] for c in cols))
            required = {
                tuple(c.name for c in constraint.columns)
                for constraint in table.constraints
                if isinstance(constraint, UniqueConstraint)
            }
            primary = tuple(c.name for c in table.primary_key.columns)
            required.add(primary)
            # A single INTEGER PRIMARY KEY aliases SQLite's rowid, so it has
            # no separate entry in index_list. table_info above already proves
            # its type and primary-key position; recognize that implicit key.
            if len(primary) == 1 and any(
                row[1] == primary[0] and str(row[2]).upper() == "INTEGER" and row[5] == 1
                for row in info
            ):
                uniques.add(primary)
            if uniques != required:
                raise ServiceError("database_invalid")
            foreign = {
                (row[3], row[2], row[4])
                for row in (await conn.exec_driver_sql(f'PRAGMA foreign_key_list("{name}")')).all()
            }
            wanted = {
                (fk.parent.name, fk.column.table.name, fk.column.name) for fk in table.foreign_keys
            }
            if foreign != wanted:
                raise ServiceError("database_invalid")

    @staticmethod
    async def _upgrade(conn: AsyncConnection) -> None:
        from krim_agent.media.artifacts import MEDIA_TABLES

        await conn.run_sync(
            lambda sync: metadata.create_all(
                sync,
                tables=[
                    dataset_revisions,
                    evaluations,
                    eval_items,
                    sessions,
                    turns,
                    session_controls,
                    *[
                        metadata.tables[name]
                        for name in (
                            "work_sessions",
                            "work_turns",
                            "compactions",
                            "tool_effects",
                            "artifact_revisions",
                            "park_checkpoints",
                        )
                    ],
                    *ACCOUNT_TABLES,
                    *SANDBOX_TABLES,
                    *EXTENSION_TABLES,
                    *MCP_TABLES,
                    *SESSION_LIFECYCLE_TABLES,
                    *DEVELOPMENT_TABLES,
                    *DEPENDENCY_TABLES,
                    *PREVIEW_TABLES,
                    *SIDEBAR_TABLES,
                    *PLANNING_TABLES,
                    *INTERACTION_TABLES,
                    *CONTEXT_TABLES,
                    *GOAL_TABLES,
                    *MEDIA_TABLES,
                    *PROJECT_MEMBERSHIP_TABLES,
                    *EXECUTION_POLICY_TABLES,
                    *SUBAGENT_TABLES,
                    *TEAM_TABLES,
                    *BUDGET_TABLES,
                    *MODEL_GATEWAY_TABLES,
                    *COLLABORATION_TABLES,
                    *COLLABORATION_RESOURCE_TABLES,
                    *CHANNEL_TABLES,
                    *RESOURCE_HOST_TABLES,
                    *EXECUTION_TABLES,
                    *EXECUTION_ENVIRONMENT_TABLES,
                    *PEER_WORKSPACE_TABLES,
                    *ORIGIN_TABLES,
                ],
            )
        )
        from .observation_outbox import create_schema

        await create_schema(conn)
        await migrate_resource_host(conn)
        await migrate_collaboration_execution(conn)
        await migrate_origins(conn)
        await migrate_memory_scopes(conn)
        from krim_agent.project_access.policy import migrate_project_access

        from .execution_policy import migrate as migrate_execution_policy

        await migrate_project_access(conn)
        await migrate_execution_policy(conn)
        from .session_sidebar import migrate_project_groups

        await migrate_project_groups(conn)
        for ddl in _HOT_INDEX_DDL:
            await conn.exec_driver_sql(ddl)
        await conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")

    @staticmethod
    def _open_file(path: Path, readonly: bool) -> tuple[Path, int, bool]:
        # 可信本地启动元数据和非阻塞锁在首个 await 前取得，避免线程取消遗留 FD。
        path = path.absolute()
        for parent in reversed(path.parents):
            if parent.is_symlink():
                raise ServiceError("database_invalid")
            if not parent.exists():
                if readonly:
                    raise ServiceError("database_invalid")
                parent.mkdir(mode=0o700)
        flags = (
            (os.O_RDONLY if readonly else os.O_RDWR | os.O_CREAT)
            | os.O_NOFOLLOW
            | os.O_NONBLOCK
            | os.O_CLOEXEC
        )
        try:
            fd = os.open(path, flags, 0o600)
        except OSError:
            raise ServiceError("database_invalid") from None
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ServiceError("database_invalid")
        try:
            if not readonly:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise ServiceError("database_busy") from None
        fresh = os.fstat(fd).st_size == 0
        return path, fd, fresh

    @classmethod
    async def open(
        cls, path: Path, *, readonly: bool = False, max_events: int | None = None
    ) -> SQLiteStore:
        from krim_agent.media.artifacts import MEDIA_TABLE_NAMES

        from .observation_outbox import TABLES, create_schema

        path, fd, fresh = cls._open_file(path, readonly)
        url = URL.create(
            "sqlite+aiosqlite",
            database="file:" + str(path),
            query={"mode": "ro" if readonly else "rw", "uri": "true"},
        )
        engine = create_async_engine(url, hide_parameters=True, connect_args={"timeout": 5})

        @event.listens_for(engine.sync_engine, "connect")
        def configure(connection: Any, _record: Any) -> None:
            connection.isolation_level = None
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

        @event.listens_for(engine.sync_engine, "begin")
        def begin(connection: Any) -> None:
            immediate = connection.get_execution_options().get("krim_immediate", False)
            connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

        store = cls(engine, fd, readonly, max_events, path=path)
        try:
            async with engine.begin() as conn:
                application = (await conn.exec_driver_sql("PRAGMA application_id")).scalar_one()
                version = (await conn.exec_driver_sql("PRAGMA user_version")).scalar_one()
                tables = set(
                    (
                        await conn.exec_driver_sql(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    ).scalars()
                )
                if fresh and not readonly and application == 0 and version == 0 and not tables:
                    await conn.run_sync(metadata.create_all)
                    await create_schema(conn)
                    await conn.exec_driver_sql(f"PRAGMA application_id={APPLICATION_ID}")
                    await conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")
                else:
                    current_tables = set(metadata.tables) | set(TABLES)
                    schema32 = current_tables
                    schema31 = schema32
                    schema30 = schema31 - DEPENDENCY_TABLE_NAMES
                    schema29 = schema30
                    schema28 = schema29 - ORIGIN_TABLE_NAMES
                    schema27 = schema28 - CHILD_INTERACTION_TABLE_NAMES - CONTINUATION_TABLE_NAMES
                    schema26 = schema27 - PEER_WORKSPACE_TABLE_NAMES
                    schema25 = schema26 - EXECUTION_ENVIRONMENT_TABLE_NAMES
                    schema24 = schema25 - EXECUTION_TABLE_NAMES
                    schema23 = schema24 - RESOURCE_HOST_TABLE_NAMES
                    schema22 = (
                        schema23 - COLLABORATION_TABLE_NAMES
                        - COLLABORATION_RESOURCE_TABLE_NAMES - CHANNEL_TABLE_NAMES
                    )
                    schema21 = schema22 - MODEL_GATEWAY_TABLE_NAMES
                    schema20 = schema21
                    schema19 = (
                        schema20
                        - SUBAGENT_TABLE_NAMES
                        - TEAM_TABLE_NAMES
                        - BUDGET_TABLE_NAMES
                    )
                    schema18 = (
                        schema19 - PROJECT_MEMBERSHIP_TABLE_NAMES - EXECUTION_POLICY_TABLE_NAMES
                    )
                    schema17 = schema18 - GENERAL_TABLE_NAMES - MEDIA_TABLE_NAMES
                    schema16 = schema17 - SIDEBAR_TABLE_NAMES
                    schema15 = schema16 - PREVIEW_TABLE_NAMES
                    schema14 = schema15 - DEVELOPMENT_TABLE_NAMES
                    schema13 = schema14 - SESSION_LIFECYCLE_TABLE_NAMES
                    schema12 = schema13 - {"sandbox_turn_contracts"}
                    schema11 = schema12 - MCP_TABLE_NAMES
                    schema10 = schema11 - EXTENSION_TABLE_NAMES
                    schema7 = schema10 - SANDBOX_TABLE_NAMES
                    legacy = schema7 - ACCOUNT_TABLE_NAMES - set(TABLES)

                    expected = {
                        1: {"runs", "run_events"},
                        2: {
                            "runs",
                            "run_events",
                            "dataset_revisions",
                            "evaluations",
                            "eval_items",
                        },
                        3: {
                            "runs",
                            "run_events",
                            "dataset_revisions",
                            "evaluations",
                            "eval_items",
                            "sessions",
                            "turns",
                            "session_controls",
                        },
                        4: legacy - {"park_checkpoints"},
                        5: (legacy | set(TABLES)) - {"park_checkpoints"},
                        6: legacy | set(TABLES),
                        7: schema7,
                        8: schema10 - {"sandbox_session_bindings", "sandbox_quota_state"},
                        9: schema10 - {"sandbox_quota_state"},
                        10: schema10,
                        11: schema11,
                        12: schema12,
                        13: schema13,
                        14: schema14,
                        15: schema15,
                        16: schema16,
                        17: schema17,
                        18: schema18,
                        19: schema19,
                        20: schema20,
                        21: schema21,
                        22: schema22,
                        23: schema23,
                        24: schema24,
                        25: schema25,
                        26: schema26,
                        27: schema27,
                        28: schema28,
                        29: schema29,
                        30: schema30,
                        31: schema31,
                        32: schema32,
                    }.get(version, set())
                    if (
                        application != APPLICATION_ID
                        or version not in
                        set(range(1, SCHEMA_VERSION + 1))
                        or tables != expected
                    ):
                        raise ServiceError("database_invalid")
                    await cls._validate_schema(conn, expected, version=version)
                    store.schema_version = version
                    if not readonly and version < SCHEMA_VERSION:
                        await cls._upgrade(conn)
                        store.schema_version = SCHEMA_VERSION
            if not readonly:
                def _enable_wal(sync_conn: Any) -> None:
                    cursor = sync_conn.connection.cursor()
                    try:
                        cursor.execute("PRAGMA journal_mode=WAL")
                        cursor.execute("PRAGMA synchronous=NORMAL")
                    finally:
                        cursor.close()

                async with engine.connect() as wal_conn:
                    await wal_conn.run_sync(_enable_wal)
            return store
        except BaseException:
            await engine.dispose()
            os.close(fd)
            raise ServiceError("database_invalid") from None

    @staticmethod
    def _view(row: RowMapping) -> RunView:
        return RunView.model_validate({key: row[key] for key in RunView.model_fields})

    async def read(self, operation: Callable[[AsyncConnection], Awaitable[T]]) -> T:
        """Execute a read-only SQLite query without contending on the global write lock.

        Under WAL mode multiple readers execute concurrently alongside a single
        writer serialized by ``self.lock``. Using ``engine.connect()`` guarantees
        implicit rollback on exit so read paths cannot persist mutations.
        """
        if self.closed:
            raise ServiceError("closed")

        async def owned() -> T:
            async with self.engine.connect() as conn:
                return await operation(conn)

        try:
            return await settled(owned())
        except ServiceError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception:
            raise ServiceError("storage_unavailable", 503) from None

    async def _write(self, operation: Callable[[AsyncConnection], Awaitable[T]]) -> T:
        if self.readonly or self.closed:
            raise ServiceError("readonly" if self.readonly else "closed")
        stage = "begin"
        try:
            async with self.lock, self.engine.begin() as conn:
                stage = "operation"
                result = await operation(conn)
                stage = "commit"
                return result
        except ServiceError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _log_write_failure(error, stage=stage)
            self.healthy = False
            raise ServiceError("storage_unavailable", 503) from None

    async def _row(self, conn: AsyncConnection, run_id: str) -> RowMapping:
        row = (await conn.execute(select(runs).where(runs.c.id == run_id))).mappings().first()
        if row is None:
            raise ServiceError("not_found", 404)
        return row

    async def _event(
        self,
        conn: AsyncConnection,
        run_id: str,
        kind: str,
        data: dict[str, JsonValue],
        event_id: str,
        *,
        terminal: bool = False,
    ) -> RunEvent:
        existing = (
            (
                await conn.execute(
                    select(run_events).where(
                        run_events.c.run_id == run_id, run_events.c.event_id == event_id
                    )
                )
            )
            .mappings()
            .first()
        )
        if existing is not None:
            found = RunEvent.model_validate(dict(existing))
            if found.kind != kind or encoded(found.data) != encoded(data):
                raise ServiceError("key_conflict")
            return found
        row = await self._row(conn, run_id)
        if row["status"] in TERMINAL:
            raise ServiceError("run_closed")
        seq = (
            await conn.execute(
                select(func.coalesce(func.max(run_events.c.seq), -1) + 1).where(
                    run_events.c.run_id == run_id
                )
            )
        ).scalar_one()
        if not terminal and self.max_events is not None and seq >= self.max_events - 1:
            raise ServiceError("event_limit")
        record = RunEvent(run_id=run_id, seq=seq, event_id=event_id, kind=kind, data=data)
        try:
            # Durable tool arguments/results are not a transport page. A file
            # mutation can exceed 64 KiB even when stdin/RPC chunks stay small.
            check_json(record.model_dump(mode="json"))
        except ValueError:
            raise ServiceError("output_limit") from None
        await conn.execute(insert(run_events).values(**record.model_dump()))
        return record

    async def _insert_run(
        self,
        conn: AsyncConnection,
        request: RunRequest,
        target: dict[str, JsonValue],
        run_id: str,
        digest: str,
    ) -> RunView:
        view = RunView(
            id=run_id,
            request_key=request.request_key,
            status="queued",
            trace_id=secrets.token_hex(16),
            root_span_id=secrets.token_hex(8),
            created_at=time.time(),
        )
        await conn.execute(
            insert(runs).values(
                **view.model_dump(),
                request_hash=digest,
                request=request.model_dump(mode="json"),
                target=target,
            )
        )
        await self._event(
            conn, run_id, "run_started", {"span_id": view.root_span_id}, "start:" + run_id
        )
        return view

    async def begin(
        self, request: RunRequest, target: dict[str, JsonValue]
    ) -> tuple[RunView, bool]:
        if not self.healthy:
            raise ServiceError("storage_unavailable", 503)
        run_id = str(uuid.uuid4())
        digest = fingerprint({"request": request.model_dump(mode="json"), "target": target})

        async def operation(conn: AsyncConnection) -> tuple[RunView, bool]:
            row = (
                (await conn.execute(select(runs).where(runs.c.request_key == request.request_key)))
                .mappings()
                .first()
            )
            if row is not None:
                if row["request_hash"] != digest:
                    raise ServiceError("key_conflict")
                return self._view(row), False
            return await self._insert_run(conn, request, target, run_id, digest), True

        prior_health = self.healthy
        try:
            return await settled(self._write(operation))
        except asyncio.CancelledError:
            raise
        except Exception as failure:
            if isinstance(failure, ServiceError) and failure.code != "storage_unavailable":
                raise
            # 只读核实原请求和本次预分配 ID；不重复事务或模型调用。
            found = await self.by_key(request.request_key)
            if found is not None:
                snap = await self.snapshot(found.id)
                actual = fingerprint(
                    {"request": snap.request.model_dump(mode="json"), "target": snap.target}
                )
                if actual == digest:
                    self.healthy = prior_health
                    return found, found.id == run_id
            self.healthy = False
            raise ServiceError("storage_unavailable", 503) from None

    async def append(
        self, run_id: str, kind: str, data: dict[str, JsonValue], *, event_id: str | None = None
    ) -> RunEvent:
        event_id = event_id or uuid.uuid4().hex
        # 先固定本次意图，禁止调用方在等待事务时改变参数。
        frozen = cast(dict[str, JsonValue], json.loads(encoded(data)))

        async def operation(conn: AsyncConnection) -> RunEvent:
            return await self._event(conn, run_id, kind, frozen, event_id)

        prior_health = self.healthy
        try:
            event_record = await settled(self._write(operation))
            self.notify_run(run_id)
            return event_record
        except asyncio.CancelledError:
            raise
        except Exception as failure:
            if isinstance(failure, ServiceError) and failure.code != "storage_unavailable":
                raise
            # COMMIT 回程丢失只核实原 event_id/原内容；不会再次调用 executor。
            try:
                snap = await self.snapshot(run_id)
                found = next((e for e in snap.events if e.event_id == event_id), None)
                if (
                    found is not None
                    and found.kind == kind
                    and encoded(found.data) == encoded(frozen)
                ):
                    self.healthy = prior_health
                    self.notify_run(run_id)
                    return found
            except Exception:
                pass
            self.healthy = False
            raise ServiceError("storage_unavailable", 503) from None

    async def finish(self, run_id: str, status: RunStatus, code: str | None = None) -> RunView:
        handles = []

        async def operation(conn: AsyncConnection) -> RunView:
            nonlocal status, code
            row = await self._row(conn, run_id)
            if row["status"] in TERMINAL:
                status, code = row["status"], row["code"]
                return self._view(row)
            from krim_agent.workspace import terminal

            helpers = terminal._TERMINAL_HELPERS

            async def attempt_body() -> RunView:
                from . import observation_outbox as hot_sql

                capture = (
                    await hot_sql.prepare_terminal(conn, run_id, status, code)
                    if self.schema_version in range(5, SCHEMA_VERSION + 1)
                    else None
                )
                terminal_data: dict[str, JsonValue] = {
                    "status": status,
                    "code": code,
                    **(
                        {"observation_capture": capture["disposition"]}
                        if capture is not None
                        else {}
                    ),
                }
                await self._event(
                    conn,
                    run_id,
                    "terminal",
                    terminal_data,
                    "terminal:" + run_id,
                    terminal=True,
                )
                await conn.execute(
                    update(runs)
                    .where(runs.c.id == run_id)
                    .values(status=status, code=code, finished_at=time.time())
                )
                if self.schema_version in range(3, SCHEMA_VERSION + 1):
                    await session_sql.finish_turn(conn, await self._snapshot(conn, run_id))
                if capture is not None:
                    await hot_sql.finalize_terminal(
                        conn, capture, await self._snapshot(conn, run_id)
                    )
                return self._view(await self._row(conn, run_id))

            handoff = terminal.private_handoff_for_same_owner_and_run(run_id)
            attempt = await helpers[0](conn, self, run_id, handoff)
            if attempt is None:
                return await attempt_body()
            handles.append((attempt, helpers[4]))
            await conn.exec_driver_sql("SAVEPOINT krim_d4_terminal")
            try:
                value = await attempt_body()
                if status == "completed":
                    helpers[1](attempt, selected_status=status, selected_code=code)
                else:
                    helpers[3](attempt, selected_status=status, selected_code=code)
            except terminal.VerificationCommitRejected as rejected:
                if status != "completed" or not rejected.issued_for(attempt):
                    raise
                await conn.exec_driver_sql("ROLLBACK TO krim_d4_terminal")
                status, code = rejected.negative_pair()
                helpers[2](attempt, rejected)
                value = await attempt_body()
                helpers[3](attempt, selected_status=status, selected_code=code)
            return value

        prior_health = self.healthy
        try:
            finished_view = await settled(self._write(operation))
            self.notify_run(run_id)
            return finished_view
        except asyncio.CancelledError:
            raise
        except Exception as failure:
            if isinstance(failure, ServiceError) and failure.code != "storage_unavailable":
                raise
            snap = await self.snapshot(run_id)
            expected = {"status": status, "code": code}
            confirmed = any(
                e.event_id == "terminal:" + run_id and e.kind == "terminal" and e.data == expected
                for e in snap.events
            )
            if self.schema_version in range(5, SCHEMA_VERSION + 1):
                from . import observation_outbox as hot_sql

                try:
                    confirmed = await self.work_read(
                        lambda conn: hot_sql.confirm_terminal(conn, snap, status, code)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    confirmed = False
            if confirmed and snap.run.status == status and snap.run.code == code:
                self.healthy = prior_health
                self.notify_run(run_id)
                return snap.run
            self.healthy = False
            raise ServiceError("storage_unavailable", 503) from None
        finally:
            for attempt, clear in handles:
                clear(attempt)

    async def set_running(self, run_id: str) -> None:
        """queued 或停靠（awaiting）中的运行标记为运行中（恢复续跑，ADR-0015）。"""

        async def operation(conn: AsyncConnection) -> None:
            row = await self._row(conn, run_id)
            if row["stop_requested"]:
                raise ServiceError("cancelled")
            if row["status"] not in ("queued", "awaiting"):
                raise ServiceError("run_closed")
            await conn.execute(update(runs).where(runs.c.id == run_id).values(status="running"))

        await settled(self._write(operation))
        self.notify_run(run_id)

    async def set_awaiting(self, run_id: str) -> bool:
        """Atomically park unless a stop request has already won the transition."""

        async def operation(conn: AsyncConnection) -> bool:
            row = await self._row(conn, run_id)
            if row["stop_requested"]:
                return False
            if row["status"] != "running":
                raise ServiceError("run_closed")
            await conn.execute(update(runs).where(runs.c.id == run_id).values(status="awaiting"))
            return True

        parked = await settled(self._write(operation))
        if parked:
            self.notify_run(run_id)
        return parked

    async def write_checkpoint(
        self, run_id: str, checkpoint: dict[str, object], fingerprint_value: str
    ) -> None:
        """写入停靠恢复点（幂等覆盖：同 run 只保留最新停靠点）。"""

        async def operation(conn: AsyncConnection) -> None:
            await self._row(conn, run_id)
            await conn.execute(delete(park_checkpoints).where(park_checkpoints.c.run_id == run_id))
            await conn.execute(
                insert(park_checkpoints).values(
                    run_id=run_id,
                    checkpoint=checkpoint,
                    fingerprint=fingerprint_value,
                    created_at=time.time(),
                )
            )

        await settled(self._write(operation))

    async def read_checkpoint(self, run_id: str) -> tuple[dict[str, object], str] | None:
        """读取停靠恢复点，返回（内容, 指纹）；没有返回 None。"""

        async def operation(conn: AsyncConnection) -> tuple[dict[str, object], str] | None:
            row = (
                (
                    await conn.execute(
                        select(park_checkpoints).where(park_checkpoints.c.run_id == run_id)
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            return (
                cast(dict[str, object], row["checkpoint"]),
                cast(str, row["fingerprint"]),
            )

        return await self.read(operation)

    async def request_stop(self, run_id: str) -> None:
        async def operation(conn: AsyncConnection) -> None:
            await self._row(conn, run_id)
            await conn.execute(
                update(runs)
                .where(runs.c.id == run_id, runs.c.status.not_in(TERMINAL))
                .values(stop_requested=True)
            )
            # Commit the waiting-input fence with the stop request. A late
            # answer must not leave a stopped child pending or resume its Run.
            if self.schema_version >= 18:
                from . import interaction as interaction_sql
                from .interaction_models import interaction_requests

                pending = (await conn.execute(select(interaction_requests).where(
                    interaction_requests.c.run_id == run_id,
                    interaction_requests.c.status == "pending",
                ))).mappings().all()
                for item in pending:
                    await interaction_sql.settle(
                        conn, dict(item), "cancelled", {"reason": "run_stopped"},
                    )

        await settled(self._write(operation))
        self.notify_run(run_id)

    async def _event_page(
        self, conn: AsyncConnection, run_id: str, from_seq: int, limit: int
    ) -> RunEventPage:
        row = (
            (
                await conn.execute(
                    select(*(runs.c[name] for name in RunView.model_fields)).where(
                        runs.c.id == run_id
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ServiceError("not_found", 404)
        run = self._view(row)
        if from_seq < 0 or not 1 <= limit <= 64:
            raise ServiceError("invalid_cursor", 416)
        event_count = (
            await conn.execute(
                select(func.count()).select_from(run_events).where(run_events.c.run_id == run_id)
            )
        ).scalar_one()
        if from_seq > event_count:
            raise ServiceError("invalid_cursor", 416)
        records = (
            (
                await conn.execute(
                    select(run_events)
                    .where(run_events.c.run_id == run_id, run_events.c.seq >= from_seq)
                    .order_by(run_events.c.seq)
                    .limit(limit)
                )
            )
            .mappings()
            .all()
        )
        return RunEventPage(
            events=tuple(RunEvent.model_validate(dict(record)) for record in records),
            event_count=event_count,
            status=run.status,
        )

    async def event_page(self, run_id: str, from_seq: int, limit: int) -> RunEventPage:
        return await self.read(lambda conn: self._event_page(conn, run_id, from_seq, limit))

    async def snapshot(self, run_id: str) -> RunSnapshot:
        return await self.read(lambda conn: self._snapshot(conn, run_id))

    async def snapshots_batch(
        self, run_ids: Sequence[str]
    ) -> tuple[dict[str, RunSnapshot], dict[str, ServiceError]]:
        """Batch-load multiple RunSnapshots in a single read connection.

        Eliminates N+1 queries on ``runs`` and ``run_events`` while isolating
        per-run ``ServiceError`` / corrupt data so one bad run does not abort a
        whole listing or analytics page. Storage-wide failures still propagate.
        """
        unique_ids = list(dict.fromkeys(run_ids))
        if not unique_ids:
            return {}, {}

        async def operation(
            conn: AsyncConnection,
        ) -> tuple[dict[str, RunSnapshot], dict[str, ServiceError]]:
            runs_by_id: dict[str, RowMapping] = {}
            events_by_run: dict[str, list[RowMapping]] = {}
            chunk_size = 400
            for offset in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[offset : offset + chunk_size]
                for row in (
                    await conn.execute(select(runs).where(runs.c.id.in_(chunk)))
                ).mappings():
                    runs_by_id[str(row["id"])] = row
                for ev in (
                    await conn.execute(
                        select(run_events)
                        .where(run_events.c.run_id.in_(chunk))
                        .order_by(run_events.c.run_id, run_events.c.seq)
                    )
                ).mappings():
                    events_by_run.setdefault(str(ev["run_id"]), []).append(ev)

            snapshots: dict[str, RunSnapshot] = {}
            errors: dict[str, ServiceError] = {}
            for run_id in unique_ids:
                found_row = runs_by_id.get(run_id)
                if found_row is None:
                    errors[run_id] = ServiceError("not_found", 404)
                    continue
                try:
                    target = cast(dict[str, JsonValue], found_row["target"])
                    snapshots[run_id] = RunSnapshot(
                        self._view(found_row),
                        RunRequest.model_validate(found_row["request"]),
                        target,
                        tuple(
                            RunEvent.model_validate(dict(e))
                            for e in events_by_run.get(run_id, ())
                        ),
                        await session_sql.source(
                            conn,
                            run_id,
                            found_row["request_key"],
                            self.schema_version,
                            target,
                        ),
                        (
                            await work_sql.load(conn, run_id)
                            if self.schema_version in range(4, SCHEMA_VERSION + 1)
                            else None
                        ),
                    )
                except ServiceError as error:
                    if error.code == "storage_unavailable" and not self.healthy:
                        raise
                    errors[run_id] = error
                except Exception:
                    if not self.healthy:
                        raise ServiceError("storage_unavailable", 503) from None
                    errors[run_id] = ServiceError("facts_corrupt")
            return snapshots, errors

        return await self.read(operation)

    async def _snapshot(self, conn: AsyncConnection, run_id: str) -> RunSnapshot:
        row = await self._row(conn, run_id)
        records = (
            (
                await conn.execute(
                    select(run_events)
                    .where(run_events.c.run_id == run_id)
                    .order_by(run_events.c.seq)
                )
            )
            .mappings()
            .all()
        )
        return RunSnapshot(
            self._view(row),
            RunRequest.model_validate(row["request"]),
            cast(dict[str, JsonValue], row["target"]),
            tuple(RunEvent.model_validate(dict(e)) for e in records),
            await session_sql.source(
                conn,
                run_id,
                row["request_key"],
                self.schema_version,
                cast(dict[str, JsonValue], row["target"]),
            ),
            (
                await work_sql.load(conn, run_id)
                if self.schema_version in range(4, SCHEMA_VERSION + 1)
                else None
            ),
        )

    async def by_key(self, key: str) -> RunView | None:
        async def operation(conn: AsyncConnection) -> RunView | None:
            row = (
                (await conn.execute(select(runs).where(runs.c.request_key == key)))
                .mappings()
                .first()
            )
            return self._view(row) if row is not None else None

        return await self.read(operation)

    def _require_v2(self) -> None:
        if self.schema_version not in range(2, SCHEMA_VERSION + 1):
            raise ServiceError("schema_upgrade_required")

    async def _eval_write(
        self,
        operation: Callable[[AsyncConnection], Awaitable[T]],
        confirm: Callable[[], Awaitable[T | None]],
    ) -> T:
        previous = self.healthy
        try:
            return await settled(self._write(operation))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if isinstance(error, ServiceError) and error.code != "storage_unavailable":
                raise
            try:
                found = await confirm()
                if found is not None:
                    self.healthy = previous
                    return found
            except Exception:
                pass
            _log_write_failure(error)
            self.healthy = False
            raise ServiceError("storage_unavailable", 503) from None

    async def _dataset(self, conn: AsyncConnection, name: str, version: str) -> DatasetRevision:
        self._require_v2()
        row = (
            (
                await conn.execute(
                    select(dataset_revisions).where(
                        dataset_revisions.c.name == name, dataset_revisions.c.version == version
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ServiceError("not_found", 404)
        try:
            result = DatasetRevision.model_validate(row["body"])
            if (result.name, result.version, result.fingerprint) != (
                name,
                version,
                row["fingerprint"],
            ):
                raise ValueError("修订身份损坏")
            return result
        except ValueError:
            raise ServiceError("facts_corrupt") from None

    async def dataset(self, name: str, version: str) -> DatasetRevision:
        return await self.read(lambda conn: self._dataset(conn, name, version))

    async def freeze_dataset(self, request: FreezeRequest) -> DatasetRevision:
        self._require_v2()
        if not self.healthy:
            raise ServiceError("storage_unavailable", 503)
        frozen = FreezeRequest.model_validate(json.loads(encoded(request.model_dump(mode="json"))))

        async def operation(conn: AsyncConnection) -> DatasetRevision:
            try:
                old = await self._dataset(conn, frozen.name, frozen.version)
            except ServiceError as error:
                if error.code != "not_found":
                    raise
            else:
                if fingerprint(old.selection().model_dump(mode="json")) != fingerprint(
                    frozen.model_dump(mode="json")
                ):
                    raise ServiceError("revision_conflict")
                return old
            from krim_agent.evaluation.trace_cases import freeze_revision
            from krim_agent.evaluation.types import RunSelection

            snapshots = {
                c.source_run_id: await self._snapshot(conn, c.source_run_id)
                for c in frozen.cases
                if isinstance(c, RunSelection)
            }
            revision = freeze_revision(frozen, snapshots)
            await conn.execute(
                insert(dataset_revisions).values(
                    name=revision.name,
                    version=revision.version,
                    fingerprint=revision.fingerprint,
                    body=revision.model_dump(mode="json"),
                    created_at=revision.created_at,
                )
            )
            return revision

        async def confirm() -> DatasetRevision | None:
            result = await self.dataset(frozen.name, frozen.version)
            return (
                result
                if fingerprint(result.selection().model_dump(mode="json"))
                == fingerprint(frozen.model_dump(mode="json"))
                else None
            )

        return await self._eval_write(operation, confirm)

    async def _eval_snapshot(self, conn: AsyncConnection, eval_id: str) -> dict[str, Any]:
        self._require_v2()
        row = (
            (await conn.execute(select(evaluations).where(evaluations.c.id == eval_id)))
            .mappings()
            .first()
        )
        if row is None:
            raise ServiceError("not_found", 404)
        items = (
            (
                await conn.execute(
                    select(eval_items)
                    .where(eval_items.c.eval_id == eval_id)
                    .order_by(eval_items.c.case_index, eval_items.c.repetition)
                )
            )
            .mappings()
            .all()
        )
        dataset = await self._dataset(conn, row["dataset_name"], row["dataset_version"])
        if dataset.fingerprint != row["dataset_fingerprint"] or len(items) != row["planned_count"]:
            raise ServiceError("facts_corrupt")
        return dict(row) | {
            "items": [dict(v) for v in items],
            "dataset": dataset.model_dump(mode="json"),
        }

    async def eval_snapshot(self, eval_id: str, revision: int | None = None) -> dict[str, Any]:
        async def operation(conn: AsyncConnection) -> dict[str, Any]:
            snapshot = await self._eval_snapshot(conn, eval_id)
            if revision is not None and revision != snapshot["revision"]:
                raise ServiceError("snapshot_changed")
            return snapshot

        return await self.read(operation)

    async def eval_by_key(self, key: str) -> dict[str, Any] | None:
        self._require_v2()

        async def operation(conn: AsyncConnection) -> dict[str, Any] | None:
            found = (
                await conn.execute(select(evaluations.c.id).where(evaluations.c.request_key == key))
            ).scalar_one_or_none()
            return await self._eval_snapshot(conn, found) if found is not None else None

        return await self.read(operation)

    async def begin_eval(
        self, request: EvalRequest, target: dict[str, JsonValue], execution: dict[str, JsonValue]
    ) -> tuple[dict[str, Any], bool]:
        self._require_v2()
        if not self.healthy:
            raise ServiceError("storage_unavailable", 503)
        frozen = EvalRequest.model_validate(json.loads(encoded(request.model_dump(mode="json"))))
        eval_id = str(uuid.uuid4())
        digest = fingerprint(frozen.model_dump(mode="json"))
        target = json.loads(encoded(target))
        execution = json.loads(encoded(execution))

        async def operation(conn: AsyncConnection) -> tuple[dict[str, Any], bool]:
            old = (
                (
                    await conn.execute(
                        select(evaluations).where(evaluations.c.request_key == frozen.request_key)
                    )
                )
                .mappings()
                .first()
            )
            if old is not None:
                if old["request_hash"] != digest:
                    raise ServiceError("key_conflict")
                return await self._eval_snapshot(conn, old["id"]), False
            dataset = await self._dataset(conn, frozen.dataset.name, frozen.dataset.version)
            if dataset.fingerprint != frozen.dataset.fingerprint:
                raise ServiceError("invalid_input", 422)
            now = time.time()
            await conn.execute(
                insert(evaluations).values(
                    id=eval_id,
                    request_key=frozen.request_key,
                    request_hash=digest,
                    request_json=frozen.model_dump(mode="json"),
                    dataset_name=dataset.name,
                    dataset_version=dataset.version,
                    dataset_fingerprint=dataset.fingerprint,
                    target=target,
                    rules=[r.model_dump(mode="json") for r in frozen.rules],
                    execution=execution,
                    status="queued",
                    code=None,
                    created_at=now,
                    finished_at=None,
                    stop_requested=False,
                    revision=1,
                    planned_count=len(dataset.cases) * frozen.execution.repetitions,
                    report=None,
                    report_hash=None,
                )
            )
            for index, case in enumerate(dataset.cases):
                for repetition in range(frozen.execution.repetitions):
                    await conn.execute(
                        insert(eval_items).values(
                            eval_id=eval_id,
                            case_id=case.case_id,
                            repetition=repetition,
                            case_index=index,
                            run_request_key=f"lc-eval.{eval_id}.{index}.{repetition}",
                            run_id=None,
                            status="pending",
                            code=None,
                            created_at=now,
                            finished_at=None,
                            output=None,
                            scores=None,
                            quality=None,
                            content_hash=None,
                        )
                    )
            return await self._eval_snapshot(conn, eval_id), True

        async def confirm() -> tuple[dict[str, Any], bool] | None:
            found = await self.eval_by_key(frozen.request_key)
            if found is not None and found["request_hash"] == digest:
                return found, found["id"] == eval_id
            return None

        return await self._eval_write(operation, confirm)

    async def child_request(
        self, eval_id: str, case_id: str, repetition: int
    ) -> tuple[RunRequest, str]:
        async def operation(conn: AsyncConnection) -> tuple[RunRequest, str]:
            snapshot = await self._eval_snapshot(conn, eval_id)
            if snapshot["status"] in TERMINAL or snapshot["stop_requested"]:
                raise ServiceError("closed")
            item = next(
                (
                    i
                    for i in snapshot["items"]
                    if i["case_id"] == case_id and i["repetition"] == repetition
                ),
                None,
            )
            if item is None:
                raise ServiceError("invalid_input", 422)
            case = next(c for c in snapshot["dataset"]["cases"] if c["case_id"] == case_id)
            request = RunRequest(
                text=case["input"],
                request_key=item["run_request_key"],
                target=snapshot["request_json"]["target_key"],
            )
            return request, fingerprint(snapshot["target"])

        return await self.read(operation)

    async def attach_child(self, eval_id: str, case_id: str, repetition: int, run_id: str) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            snapshot = await self._eval_snapshot(conn, eval_id)
            item = next(
                i
                for i in snapshot["items"]
                if i["case_id"] == case_id and i["repetition"] == repetition
            )
            run = await self._snapshot(conn, run_id)
            case = next(c for c in snapshot["dataset"]["cases"] if c["case_id"] == case_id)
            if (
                run.request.request_key != item["run_request_key"]
                or run.request.text != case["input"]
                or run.request.target != snapshot["request_json"]["target_key"]
                or fingerprint(run.target) != fingerprint(snapshot["target"])
                or item["run_id"] not in {None, run_id}
            ):
                raise ServiceError("key_conflict")
            if item["run_id"] is None:
                await conn.execute(
                    update(eval_items)
                    .where(
                        eval_items.c.eval_id == eval_id,
                        eval_items.c.case_id == case_id,
                        eval_items.c.repetition == repetition,
                    )
                    .values(run_id=run_id, status="running")
                )
                await conn.execute(
                    update(evaluations)
                    .where(evaluations.c.id == eval_id)
                    .values(revision=evaluations.c.revision + 1)
                )
            return True

        async def confirm() -> bool | None:
            snapshot = await self.eval_snapshot(eval_id)
            item = next(
                i
                for i in snapshot["items"]
                if i["case_id"] == case_id and i["repetition"] == repetition
            )
            run = await self.snapshot(run_id)
            return (
                True
                if item["run_id"] == run_id
                and run.request.request_key == item["run_request_key"]
                and fingerprint(run.target) == fingerprint(snapshot["target"])
                else None
            )

        await self._eval_write(operation, confirm)

    async def set_eval_running(self, eval_id: str) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            snapshot = await self._eval_snapshot(conn, eval_id)
            if snapshot["status"] != "queued":
                raise ServiceError("closed")
            await conn.execute(
                update(evaluations)
                .where(evaluations.c.id == eval_id)
                .values(status="running", revision=evaluations.c.revision + 1)
            )
            return True

        async def confirm() -> bool | None:
            return True if (await self.eval_snapshot(eval_id))["status"] == "running" else None

        await self._eval_write(operation, confirm)

    async def stop_eval(self, eval_id: str) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            snapshot = await self._eval_snapshot(conn, eval_id)
            if snapshot["status"] not in TERMINAL:
                await conn.execute(
                    update(evaluations)
                    .where(evaluations.c.id == eval_id)
                    .values(stop_requested=True, revision=evaluations.c.revision + 1)
                )
            return True

        async def confirm() -> bool | None:
            snapshot = await self.eval_snapshot(eval_id)
            return True if snapshot["stop_requested"] or snapshot["status"] in TERMINAL else None

        await self._eval_write(operation, confirm)

    async def _finalize_eval(
        self, conn: AsyncConnection, eval_id: str, status: str, code: str | None
    ) -> None:
        from krim_agent.evaluation.regression import make_report

        await conn.execute(
            update(evaluations)
            .where(evaluations.c.id == eval_id)
            .values(
                status=status,
                code=code,
                finished_at=time.time(),
                revision=evaluations.c.revision + 1,
            )
        )
        snapshot = await self._eval_snapshot(conn, eval_id)
        report = make_report(snapshot)
        await conn.execute(
            update(evaluations)
            .where(evaluations.c.id == eval_id)
            .values(report=report, report_hash=report["report_hash"])
        )

    async def commit_item(
        self, eval_id: str, case_id: str, repetition: int, body: dict[str, JsonValue]
    ) -> None:
        check_json(body, max_bytes=20480)
        body = json.loads(encoded(body))
        digest = fingerprint(body)

        async def operation(conn: AsyncConnection) -> bool:
            snapshot = await self._eval_snapshot(conn, eval_id)
            item = next(
                i
                for i in snapshot["items"]
                if i["case_id"] == case_id and i["repetition"] == repetition
            )
            if item["content_hash"] is not None:
                if item["content_hash"] != digest:
                    raise ServiceError("key_conflict")
                return True
            if snapshot["status"] in TERMINAL:
                raise ServiceError("closed")
            await conn.execute(
                update(eval_items)
                .where(
                    eval_items.c.eval_id == eval_id,
                    eval_items.c.case_id == case_id,
                    eval_items.c.repetition == repetition,
                )
                .values(status="finished", finished_at=time.time(), content_hash=digest, **body)
            )
            current = await self._eval_snapshot(conn, eval_id)
            if all(i["status"] == "finished" for i in current["items"]):
                await self._finalize_eval(conn, eval_id, "completed", None)
            else:
                await conn.execute(
                    update(evaluations)
                    .where(evaluations.c.id == eval_id)
                    .values(revision=evaluations.c.revision + 1)
                )
            return True

        async def confirm() -> bool | None:
            snapshot = await self.eval_snapshot(eval_id)
            item = next(
                i
                for i in snapshot["items"]
                if i["case_id"] == case_id and i["repetition"] == repetition
            )
            return True if item["content_hash"] == digest else None

        await self._eval_write(operation, confirm)

    async def finish_eval(self, eval_id: str, status: str, code: str | None = None) -> None:
        async def operation(conn: AsyncConnection) -> bool:
            snapshot = await self._eval_snapshot(conn, eval_id)
            if snapshot["status"] in TERMINAL:
                return True
            await conn.execute(
                update(eval_items)
                .where(eval_items.c.eval_id == eval_id, eval_items.c.status != "finished")
                .values(status="interrupted")
            )
            await self._finalize_eval(conn, eval_id, status, code)
            return True

        async def confirm() -> bool | None:
            snapshot = await self.eval_snapshot(eval_id)
            return (
                True
                if snapshot["status"] == status
                and snapshot["code"] == code
                and snapshot["report"] is not None
                else None
            )

        await self._eval_write(operation, confirm)

    async def turn_request(self, turn_id: str) -> tuple[RunRequest, str]:
        return await session_sql.turn_request(self, turn_id)

    async def begin_turn_run(
        self, turn_id: str, request: RunRequest, target: dict[str, JsonValue], settings: Settings
    ) -> tuple[RunView, bool]:
        return await session_sql.begin_run(self, turn_id, request, target, settings)

    async def recover(self) -> None:
        async def operation(conn: AsyncConnection) -> None:
            ids = list(
                (
                    await conn.execute(select(runs.c.id).where(runs.c.status.not_in(TERMINAL)))
                ).scalars()
            )
            for run_id in ids:
                from . import observation_outbox as hot_sql

                row = await self._row(conn, run_id)
                if (self.schema_version >= 28 and row["status"] == "running"
                        and not row["stop_requested"]):
                    from krim_agent.collaboration.contracts import GrantContext
                    from krim_agent.collaboration.execution.workspace_consumer import (
                        ConsumerRecord,
                        verify_consumer_wait_evidence,
                    )

                    from .collaboration_execution_models import (
                        execution_continuations,
                        execution_deliveries,
                        execution_segments,
                    )
                    from .collaboration_models import collab_deliveries
                    from .peer_workspace_models import peer_workspace_actions

                    continuation = (await conn.execute(select(execution_continuations).where(
                        execution_continuations.c.consumer_run_id == run_id,
                        execution_continuations.c.consumer_state == "waiting",
                    ))).mappings().one_or_none()
                    if continuation is not None:
                        try:
                            record = ConsumerRecord.model_validate(continuation["consumer_record"])
                            wait = record.current_wait
                            if (wait is None or wait.get("resolved")
                                    or record.source_fingerprint != record.source.identity):
                                raise ServiceError("facts_corrupt")
                            mapping = (await conn.execute(select(
                                turns.c.id, execution_deliveries.c.claim,
                                execution_segments.c.grant,
                            ).join(
                                execution_segments,
                                execution_segments.c.session_id == turns.c.session_id,
                            ).join(execution_deliveries,
                                   execution_deliveries.c.delivery_id
                                   == continuation["delivery_id"]).join(
                                collab_deliveries,
                                collab_deliveries.c.id == execution_deliveries.c.delivery_id,
                            ).where(
                                turns.c.id == continuation["consumer_turn_id"],
                                turns.c.run_id == run_id, turns.c.status == "running",
                                turns.c.session_id == continuation["consumer_session_id"],
                                execution_segments.c.id == continuation["consumer_segment_id"],
                                execution_segments.c.workspace.is_(None),
                                execution_deliveries.c.status == "active",
                                collab_deliveries.c.status == "running",
                                execution_deliveries.c.delivery_id == record.source.delivery_id,
                            ))).mappings().one_or_none()
                            if (mapping is None or mapping["grant"]
                                    != mapping["claim"]["delivery"]["grant"]
                                    or continuation["state"] in {"blocked", "cancelled"}
                                    or await conn.scalar(select(run_events.c.seq).where(
                                        run_events.c.run_id == run_id,
                                        run_events.c.kind.in_(("terminal",
                                                              "workspace_action_wait_resolved")),
                                    ).limit(1)) is not None):
                                raise ServiceError("facts_corrupt")
                            await verify_consumer_wait_evidence(
                                conn, run_id, record.source.preparation_id, wait,
                            )
                            action = (await conn.execute(select(peer_workspace_actions).where(
                                peer_workspace_actions.c.id == wait["action_id"],
                                peer_workspace_actions.c.preparation_id
                                == record.source.preparation_id,
                            ))).mappings().one_or_none()
                            if (action is None
                                    or action["request_hash"] != wait["action_request_hash"]
                                    or fingerprint(action["request"]) != action["request_hash"]
                                    or GrantContext.model_validate(action["grant"]).context_key()
                                    != record.source.grant_context_key):
                                raise ServiceError("facts_corrupt")
                        except (ServiceError, ValueError, TypeError, KeyError):
                            pass  # Incomplete evidence follows the normal interrupted path.
                        else:
                            await conn.execute(update(runs).where(
                                runs.c.id == run_id, runs.c.status == "running",
                                runs.c.stop_requested == 0,
                            ).values(status="awaiting"))
                            continue
                if row["status"] == "awaiting":
                    # 停靠是合法持久状态（ADR-0015）：仍有未过期待批请求的保持
                    # awaiting 等人答复；全部过期才惰性定稿 approval_expired。
                    events = (
                        (
                            await conn.execute(
                                select(run_events.c.kind, run_events.c.data)
                                .where(run_events.c.run_id == run_id)
                                .order_by(run_events.c.seq)
                            )
                        )
                        .mappings()
                        .all()
                    )
                    answered = {
                        str(e["data"]["request_id"])
                        for e in events
                        if e["kind"] in {"approval_reply", "execution_policy_allow"}
                        and e["data"].get("request_id") is not None
                    }
                    pending = [
                        e["data"] for e in events
                        if e["kind"] == "approval_request"
                        and str(e["data"]["request_id"]) not in answered
                    ]
                    if any(data.get("expires_at") is None for data in pending):
                        continue  # No product countdown; keep the same parked run.
                    expires = [float(data["expires_at"]) for data in pending]
                    if expires and max(expires) > time.time():
                        continue  # 跨重启存活：保持 awaiting
                    if not expires:
                        continue  # 无待批事件的停靠（异常态）：保持，交答复路径处理

                capture = (
                    await hot_sql.prepare_terminal(conn, run_id, "interrupted", "interrupted")
                    if self.schema_version in range(5, SCHEMA_VERSION + 1)
                    else None
                )
                recovered_code = (
                    "approval_expired" if row["status"] == "awaiting" else "interrupted"
                )
                recovered_status = (
                    "failed" if recovered_code == "approval_expired" else "interrupted"
                )
                terminal_data: dict[str, JsonValue] = {
                    "status": recovered_status,
                    "code": recovered_code,
                    **(
                        {"observation_capture": capture["disposition"]}
                        if capture is not None
                        else {}
                    ),
                }
                await self._event(
                    conn,
                    run_id,
                    "terminal",
                    terminal_data,
                    "terminal:" + run_id,
                    terminal=True,
                )
                await conn.execute(
                    update(runs)
                    .where(runs.c.id == run_id)
                    .values(
                        status=recovered_status,
                        code=recovered_code,
                        finished_at=time.time(),
                    )
                )
                if self.schema_version in range(3, SCHEMA_VERSION + 1):
                    await session_sql.finish_turn(conn, await self._snapshot(conn, run_id))
                if capture is not None:
                    await hot_sql.finalize_terminal(
                        conn, capture, await self._snapshot(conn, run_id)
                    )
            active = (
                (
                    await conn.execute(
                        select(evaluations.c.id).where(evaluations.c.status.not_in(TERMINAL))
                    )
                )
                .scalars()
                .all()
            )
            for eval_id in active:
                snapshot = await self._eval_snapshot(conn, eval_id)
                for item in snapshot["items"]:
                    if item["run_id"] is None:
                        found = (
                            await conn.execute(
                                select(runs.c.id).where(
                                    runs.c.request_key == item["run_request_key"]
                                )
                            )
                        ).scalar_one_or_none()
                        if found is not None:
                            run = await self._snapshot(conn, found)
                            case = next(
                                c
                                for c in snapshot["dataset"]["cases"]
                                if c["case_id"] == item["case_id"]
                            )
                            if run.request.text != case["input"] or fingerprint(
                                run.target
                            ) != fingerprint(snapshot["target"]):
                                raise ServiceError("facts_corrupt")
                            await conn.execute(
                                update(eval_items)
                                .where(
                                    eval_items.c.eval_id == eval_id,
                                    eval_items.c.case_id == item["case_id"],
                                    eval_items.c.repetition == item["repetition"],
                                )
                                .values(run_id=found)
                            )
                await conn.execute(
                    update(eval_items)
                    .where(eval_items.c.eval_id == eval_id, eval_items.c.status != "finished")
                    .values(status="interrupted")
                )
                await self._finalize_eval(conn, eval_id, "interrupted", "interrupted")
            if self.schema_version in range(3, SCHEMA_VERSION + 1):
                await session_sql.pause_queues(conn)
                await session_sql.recover_controls(conn)

        await settled(self._write(operation))

    async def backup_to(self, destination: Path) -> Path:
        """Create a consistent online SQLite backup using sqlite3.Connection.backup().

        Safe to run while WAL readers and writers are active. Writes to a 0600
        staging file in the destination directory and atomically replaces the
        target path, rejecting symlinked parents or targets.
        """
        if self.closed or self.path is None:
            raise ServiceError("closed" if self.closed else "storage_unavailable", 503)
        source_path = self.path

        def _run_backup() -> Path:
            target = destination.absolute()
            if target == source_path.absolute():
                raise ServiceError("invalid_input", 422)
            for parent in reversed(target.parents):
                if parent.is_symlink():
                    raise ServiceError("invalid_input", 422)
            if target.exists() and target.is_symlink():
                raise ServiceError("invalid_input", 422)
            target.parent.mkdir(parents=True, exist_ok=True)
            staging = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
            fd = os.open(
                staging,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
            os.close(fd)
            src = sqlite3.connect(
                f"file:{source_path}?mode=ro", uri=True, timeout=5.0
            )
            dst = sqlite3.connect(str(staging), timeout=5.0)
            try:
                src.backup(dst, pages=256)
                dst.execute("PRAGMA journal_mode=DELETE")
            except BaseException:
                dst.close()
                src.close()
                try:
                    staging.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            else:
                dst.close()
                src.close()
                os.replace(staging, target)
            return target

        try:
            return await asyncio.to_thread(_run_backup)
        except ServiceError:
            raise
        except Exception:
            raise ServiceError("storage_unavailable", 503) from None

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._notify_all_runs()
        try:
            await self.engine.dispose()
            if not self.readonly and self.healthy and self.path is not None:
                db_path = self.path

                def _finalize_wal() -> None:
                    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        conn.execute("PRAGMA journal_mode=DELETE")
                    finally:
                        conn.close()

                try:
                    await asyncio.to_thread(_finalize_wal)
                except Exception:
                    pass
        finally:
            os.close(self.fd)

    async def work_read(self, operation: Callable[[AsyncConnection], Awaitable[T]]) -> T:
        work_sql.require(self)
        return await session_sql.read(self, operation)

    async def work_write(
        self,
        operation: Callable[[AsyncConnection], Awaitable[T]],
        confirm: Callable[[], Awaitable[T | None]],
    ) -> T:
        work_sql.require(self)
        return await self._eval_write(operation, confirm)
