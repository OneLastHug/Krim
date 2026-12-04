"""项目级默认执行环境偏好：读取与 revision CAS 修改。

只存偏好，不创建/准备/启动任何环境。缺行等价 ``auto``（由宿主规则决定）。
项目归属、ACL 与主体在同一事务内核对；修改以 expected_revision 作 CAS，
重复提交同值不推进版本，过期基线返回 revision_conflict 而不覆盖他人决定。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.contracts import ServiceError
from krim_agent.execution_environments.contracts import EnvironmentMode
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.security import PrincipalContext

from .execution_environment_models import project_execution_environments
from .sandbox_models import sandbox_projects
from .sessions import read

if TYPE_CHECKING:
    from .sqlite import SQLiteStore

EXECUTION_ENVIRONMENT_SCHEMA = 26  # project_execution_environments 自 schema 26 引入
MODES: frozenset[str] = frozenset({"auto", "sandbox", "development"})


def require(store: SQLiteStore) -> None:
    if store.schema_version < EXECUTION_ENVIRONMENT_SCHEMA:
        raise ServiceError("schema_upgrade_required")


@dataclass(frozen=True)
class ProjectEnvironmentPreference:
    project_id: str
    mode: EnvironmentMode
    revision: int
    updated_at: float


async def read_preference(
    conn: AsyncConnection, project_id: str,
) -> ProjectEnvironmentPreference | None:
    row = (
        (
            await conn.execute(
                select(project_execution_environments).where(
                    project_execution_environments.c.project_id == project_id
                )
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    mode, revision = row["mode"], row["revision"]
    if mode not in MODES or type(revision) is not int or revision < 1:
        raise ServiceError("facts_corrupt")
    return ProjectEnvironmentPreference(
        project_id=project_id, mode=cast(EnvironmentMode, mode),
        revision=revision, updated_at=row["updated_at"],
    )


async def project_row(
    conn: AsyncConnection, principal: PrincipalContext, project_id: str,
) -> Any:
    """按真实项目 ACL 读取；设置默认环境另行要求项目创建者和 workspace 写权限。"""
    row = (
        (
            await conn.execute(
                select(sandbox_projects).where(sandbox_projects.c.project_id == project_id)
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ServiceError("not_found", 404)
    access = await resolve_project_access(conn, principal, project_id)
    access.require()
    return row


async def set_preference(
    store: SQLiteStore,
    *,
    principal: PrincipalContext,
    project_id: str,
    mode: EnvironmentMode,
    expected_revision: int,
) -> ProjectEnvironmentPreference:
    require(store)
    if mode not in MODES or type(expected_revision) is not int or expected_revision < 0:
        raise ServiceError("invalid_input", 422)

    async def operation(conn: AsyncConnection) -> ProjectEnvironmentPreference:
        project = await project_row(conn, principal, project_id)
        if project["principal_id"] != principal.principal_id:
            raise ServiceError("permission_denied", 403)
        principal.member(project["workspace_id"], write=True)
        current = await read_preference(conn, project_id)
        current_revision = current.revision if current is not None else 0
        if current_revision != expected_revision:
            raise ServiceError("revision_conflict", 409)
        if current is not None and current.mode == mode:
            return current  # 确认现状：不改动、不推进版本
        revision = current_revision + 1
        now = time.time()
        if current is None:
            await conn.execute(
                insert(project_execution_environments).values(
                    project_id=project_id, principal_id=principal.principal_id,
                    mode=mode, revision=revision, updated_at=now,
                )
            )
        else:
            await conn.execute(
                update(project_execution_environments)
                .where(project_execution_environments.c.project_id == project_id)
                .values(mode=mode, revision=revision, updated_at=now)
            )
        return ProjectEnvironmentPreference(
            project_id=project_id, mode=mode, revision=revision, updated_at=now,
        )

    async def confirm() -> ProjectEnvironmentPreference | None:
        async def read_back(conn: AsyncConnection) -> ProjectEnvironmentPreference | None:
            current = await read_preference(conn, project_id)
            if current is None or current.mode != mode or current.revision != expected_revision + 1:
                return None
            return current

        return await read(store, read_back)

    return await store._eval_write(operation, confirm)
