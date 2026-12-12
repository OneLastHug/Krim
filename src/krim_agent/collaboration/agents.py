"""Persistent peer identities; configuration versions are immutable snapshots."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, field_validator, model_validator
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    AgentRef,
    AgentVersion,
    Key,
    validate_avatar_url,
)
from krim_agent.collaboration.repository import new_id
from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.model_gateway.contracts import GatewaySelection
from krim_agent.security import PrincipalContext
from krim_agent.storage.collaboration_models import collab_agent_versions, collab_agents

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore

ModelValidator = Callable[[PrincipalContext, GatewaySelection], Awaitable[None]]
ActorValidator = Callable[[PrincipalContext], None]


class AgentConfiguration(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    role_prompt: str = Field(min_length=1, max_length=262144)
    model_selection: GatewaySelection | None = None
    tools: tuple[Key, ...] | None = None
    may_delegate: bool = False
    avatar_url: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("tools", mode="before")
    @classmethod
    def tuple_tools(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @field_validator("avatar_url", mode="before")
    @classmethod
    def check_avatar_url(cls, value: object) -> str | None:
        return validate_avatar_url(value)

    @model_validator(mode="after")
    def valid_configuration(self) -> AgentConfiguration:
        # Reuse canonical role/model/tool-ceiling validation before entering SQL.
        self.version("validation", 1)
        return self

    def version(self, agent_id: str, version: int) -> AgentVersion:
        return AgentVersion(agent=AgentRef(agent_id=agent_id, version=version), **self.model_dump())


class AgentView(StrictModel):
    workspace_id: Key
    owner_id: Key
    status: Literal["active", "paused", "archived"]
    configuration: AgentVersion
    created_at: float


class AgentService:
    def __init__(
        self,
        store: SQLiteStore,
        *,
        validate_actor: ActorValidator | None = None,
        validate_model: ModelValidator | None = None,
    ) -> None:
        self.store = store
        self.validate_actor = validate_actor
        self.validate_model = validate_model
        self.on_activity: Callable[[], None] | None = None

    def _actor(self, actor: PrincipalContext, workspace_id: str, *, write: bool = False) -> None:
        if self.validate_actor is not None:
            self.validate_actor(actor)
        actor.member(workspace_id, write=write)

    async def _model(self, actor: PrincipalContext, config: AgentConfiguration) -> None:
        if config.model_selection is not None:
            if self.validate_model is None:
                raise ServiceError("provider_not_configured", 503)
            await self.validate_model(actor, config.model_selection)

    async def _view(self, conn: AsyncConnection, row: Any, version: int | None = None) -> AgentView:
        body = await conn.scalar(
            select(collab_agent_versions.c.body).where(
                collab_agent_versions.c.agent_id == row["id"],
                collab_agent_versions.c.version == (version or row["current_version"]),
            )
        )
        if body is None:
            raise ServiceError("not_found", 404)
        return AgentView(
            workspace_id=row["workspace_id"],
            owner_id=row["owner_id"],
            status=row["status"],
            configuration=AgentVersion.model_validate(body),
            created_at=row["created_at"],
        )

    async def create(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        config: AgentConfiguration,
        *,
        agent_id: str | None = None,
    ) -> AgentView:
        self._actor(actor, workspace_id, write=True)
        identity = agent_id or new_id()
        version = config.version(identity, 1)
        await self._model(actor, config)

        async def existing(conn: AsyncConnection) -> AgentView | None:
            row = (
                (
                    await conn.execute(
                        select(collab_agents).where(
                            collab_agents.c.id == identity,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if row["workspace_id"] != workspace_id or row["owner_id"] != actor.principal_id:
                raise ServiceError("key_conflict")
            view = await self._view(conn, row, 1)
            if view.configuration != version:
                raise ServiceError("key_conflict")
            return view

        async def operation(conn: AsyncConnection) -> AgentView:
            self._actor(actor, workspace_id, write=True)
            old = await existing(conn)
            if old is not None:
                return old
            now = time.time()
            await conn.execute(
                insert(collab_agents).values(
                    id=identity,
                    workspace_id=workspace_id,
                    owner_id=actor.principal_id,
                    current_version=1,
                    status="active",
                    created_at=now,
                )
            )
            await conn.execute(
                insert(collab_agent_versions).values(
                    agent_id=identity,
                    version=1,
                    body=version.model_dump(mode="json"),
                    created_at=now,
                )
            )
            return AgentView(
                workspace_id=workspace_id,
                owner_id=actor.principal_id,
                status="active",
                configuration=version,
                created_at=now,
            )

        return await self.store.work_write(operation, lambda: self.store.work_read(existing))

    async def get(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        agent_id: str,
        *,
        version: int | None = None,
    ) -> AgentView:
        self._actor(actor, workspace_id)

        async def read(conn: AsyncConnection) -> AgentView:
            self._actor(actor, workspace_id)
            row = (
                (
                    await conn.execute(
                        select(collab_agents).where(
                            collab_agents.c.id == agent_id,
                            collab_agents.c.workspace_id == workspace_id,
                            collab_agents.c.owner_id == actor.principal_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ServiceError("not_found", 404)
            return await self._view(conn, row, version)

        return await self.store.work_read(read)

    async def list(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        *,
        after_id: str = "",
        limit: int = 100,
    ) -> tuple[AgentView, ...]:
        self._actor(actor, workspace_id)
        if not 1 <= limit <= 200:
            raise ServiceError("invalid_input", 422)

        async def read(conn: AsyncConnection) -> tuple[AgentView, ...]:
            self._actor(actor, workspace_id)
            rows = (
                (
                    await conn.execute(
                        select(
                            collab_agents.c.id,
                            collab_agents.c.workspace_id,
                            collab_agents.c.owner_id,
                            collab_agents.c.status,
                            collab_agents.c.created_at,
                            collab_agent_versions.c.body.label("version_body"),
                        )
                        .select_from(
                            collab_agents.join(
                                collab_agent_versions,
                                (collab_agents.c.id == collab_agent_versions.c.agent_id)
                                & (
                                    collab_agents.c.current_version
                                    == collab_agent_versions.c.version
                                ),
                            )
                        )
                        .where(
                            collab_agents.c.workspace_id == workspace_id,
                            collab_agents.c.owner_id == actor.principal_id,
                            collab_agents.c.id > after_id,
                        )
                        .order_by(collab_agents.c.id)
                        .limit(limit)
                    )
                )
                .mappings()
                .all()
            )
            return tuple(
                AgentView(
                    workspace_id=row["workspace_id"],
                    owner_id=row["owner_id"],
                    status=row["status"],
                    configuration=AgentVersion.model_validate(row["version_body"]),
                    created_at=row["created_at"],
                )
                for row in rows
            )

        return await self.store.work_read(read)

    async def configure(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        agent_id: str,
        config: AgentConfiguration,
        *,
        expected_version: int,
    ) -> AgentView:
        await self.get(actor, workspace_id, agent_id)
        self._actor(actor, workspace_id, write=True)
        next_version = config.version(agent_id, expected_version + 1)
        await self._model(actor, config)

        async def existing(conn: AsyncConnection) -> AgentView | None:
            body = await conn.scalar(
                select(collab_agent_versions.c.body).where(
                    collab_agent_versions.c.agent_id == agent_id,
                    collab_agent_versions.c.version == expected_version + 1,
                )
            )
            if body is None:
                return None
            if AgentVersion.model_validate(body) != next_version:
                raise ServiceError("revision_conflict")
            row = (
                (
                    await conn.execute(
                        select(collab_agents).where(
                            collab_agents.c.id == agent_id,
                            collab_agents.c.owner_id == actor.principal_id,
                            collab_agents.c.workspace_id == workspace_id,
                        )
                    )
                )
                .mappings()
                .one()
            )
            return await self._view(conn, row, expected_version + 1)

        async def operation(conn: AsyncConnection) -> AgentView:
            self._actor(actor, workspace_id, write=True)
            old = await existing(conn)
            if old is not None:
                return old
            row = (
                (
                    await conn.execute(
                        select(collab_agents).where(
                            collab_agents.c.id == agent_id,
                            collab_agents.c.owner_id == actor.principal_id,
                            collab_agents.c.workspace_id == workspace_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ServiceError("not_found", 404)
            if row["current_version"] != expected_version:
                raise ServiceError("revision_conflict")
            await conn.execute(
                insert(collab_agent_versions).values(
                    agent_id=agent_id,
                    version=next_version.agent.version,
                    body=next_version.model_dump(mode="json"),
                    created_at=time.time(),
                )
            )
            await conn.execute(
                update(collab_agents)
                .where(collab_agents.c.id == agent_id)
                .values(
                    current_version=next_version.agent.version,
                )
            )
            return await self._view(conn, {**row, "current_version": next_version.agent.version})

        return await self.store.work_write(operation, lambda: self.store.work_read(existing))

    async def set_status(
        self,
        actor: PrincipalContext,
        workspace_id: str,
        agent_id: str,
        status: Literal["active", "paused", "archived"],
        *,
        expected_version: int,
    ) -> AgentView:
        self._actor(actor, workspace_id, write=True)
        if status not in {"active", "paused", "archived"}:
            raise ServiceError("invalid_input", 422)

        async def operation(conn: AsyncConnection) -> AgentView:
            self._actor(actor, workspace_id, write=True)
            row = (
                (
                    await conn.execute(
                        select(collab_agents).where(
                            collab_agents.c.id == agent_id,
                            collab_agents.c.workspace_id == workspace_id,
                            collab_agents.c.owner_id == actor.principal_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ServiceError("not_found", 404)
            if row["current_version"] != expected_version:
                raise ServiceError("revision_conflict")
            await conn.execute(
                update(collab_agents)
                .where(collab_agents.c.id == agent_id)
                .values(
                    status=status,
                )
            )
            return await self._view(conn, {**row, "status": status})

        async def confirm() -> AgentView | None:
            view = await self.get(actor, workspace_id, agent_id)
            return view if view.status == status else None

        updated = await self.store.work_write(operation, confirm)
        if status == "active" and self.on_activity is not None:
            self.on_activity()
        return updated
