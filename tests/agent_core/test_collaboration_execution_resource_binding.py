"""Resource-host presence narrows only the project-wide peer admission fallback.

These transaction tests use real identities, S1/S2, Sessions and delivery binds.
The host marker tests admission policy only; real effect locking belongs to the
resource-host/application integration suite.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import func, select, update

from krim_agent.accounts.service import IdentityService
from krim_agent.collaboration.agents import AgentConfiguration
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    MessageOrigin,
    MessageRequest,
    ParticipantRef,
    TextBlock,
)
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.collaboration.execution import ExecutionService
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.storage.collaboration_execution_models import (
    execution_deliveries,
    migrate_collaboration_execution,
)
from krim_agent.storage.models import turns
from krim_agent.storage.sandbox_models import sandbox_projects
from krim_agent.storage.sqlite import SQLiteStore
from tests.support.fake_provider import FakeProvider


class HostMarker:
    """A non-None host must count as present, even if it defines false truthiness."""

    def __bool__(self):
        return False


@asynccontextmanager
async def project_execution(tmp_path: Path):
    database = tmp_path / "resource-admission.sqlite"
    store = await SQLiteStore.open(database)
    identities = await IdentityService.open(store)
    try:
        bootstrap = await identities.bootstrap("Binding fixture", request_key="boot")
        token = str(bootstrap.token)
    finally:
        await identities.close()
        await store.close()
    app = await open_application(
        database, provider=FakeProvider(), sandbox_configuration=SandboxConfiguration(),
        collaboration_configuration=CollaborationConfiguration(
            enabled=True, max_active_deliveries=2,
        ),
    )
    collaboration = app.collaboration
    assert collaboration is not None
    execution = getattr(collaboration, "execution", None)
    legacy = execution is None
    try:
        if legacy:
            # r5 has no automatic execution assembly. Exercise the same real
            # binding service without touching its public composition files.
            async def migrate(connection):
                await migrate_collaboration_execution(connection)
                return True
            await app.store.work_write(migrate, lambda: asyncio.sleep(0, result=None))
            execution = ExecutionService(collaboration)
        else:
            # New production assembly owns this instance and all its hooks.
            async with execution._lifecycle:
                worker = execution._worker
                assert worker is not None and not execution.tasks
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                execution._worker = None
        actor = app.identities.authenticate("Bearer " + token)
        workspace_id = actor.memberships[0].workspace_id
        project_view = await app.sandbox.create_project(
            actor, {"workspace_id": workspace_id, "title": "Shared"}, request_key="project",
        )
        project_id = project_view["project_id"]

        async def ready(connection):
            # No filesystem/container operation is needed for transaction binding.
            await connection.execute(update(sandbox_projects).where(
                sandbox_projects.c.project_id == project_id,
            ).values(status="ready"))
            return True
        await app.store.work_write(ready, lambda: asyncio.sleep(0, result=None))
        names = ("alpha", "beta", "gamma")
        for name in names:
            await collaboration.agents.create(
                actor, workspace_id,
                AgentConfiguration(name=name, role_prompt="Inspect the project."), agent_id=name,
            )
        await collaboration.conversations.create(
            actor, workspace_id, ConversationCreate(
                title="Shared peers", project_id=project_id,
                participants=tuple(ParticipantRef(kind="agent", id=name) for name in names),
            ), conversation_id="room",
        )
        grant = await collaboration.resolve_human_grant(actor, workspace_id, "room", "message")
        await collaboration.messages.accept(
            MessageRequest(
                request_key="peers", conversation_id="room",
                content=(TextBlock(text="Inspect independently."),),
                audience=AudienceRequest(kind="agents", agent_ids=names),
            ), sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
        )
        claims = {}
        for index in range(3):
            claim = await execution.deliveries.claim(
                "binding-" + str(index), now=time.time(), lease_seconds=120,
            )
            assert claim is not None
            claims[claim.delivery.target.agent_id] = claim
        yield app, execution, grant, claims
    finally:
        if legacy and execution is not None:
            await execution.close()
        await app.close()
        if execution is not None:
            assert execution.closed


@pytest.mark.parametrize("host_state", ["missing", "none", "present"])
async def test_project_fallback_requires_absent_host_and_retains_other_limits(
    tmp_path: Path, monkeypatch, host_state: str,
):
    async with project_execution(tmp_path) as (app, execution, grant, claims):
        with monkeypatch.context() as patch:
            if host_state == "missing":
                patch.delattr(app, "collaboration_resources", raising=False)
            else:
                patch.setattr(app, "collaboration_resources",
                              HostMarker() if host_state == "present" else None, raising=False)
            alpha = await execution.bind(claims["alpha"])
            if host_state == "present":
                beta = await execution.bind(claims["beta"])
                assert beta.session_id != alpha.session_id and beta.turn_id != alpha.turn_id
                assert beta.agent_thread_id != alpha.agent_thread_id
                # The host relaxes project serialization, not the active ceiling.
                with pytest.raises(ServiceError, match="capacity"):
                    await execution.bind(claims["gamma"])
                expected_active = 2
            else:
                with pytest.raises(ServiceError, match="capacity"):
                    await execution.bind(claims["beta"])
                assert await execution.deliveries.launch(claims["beta"].delivery.id) is None
                expected_active = 1

            await app.collaboration.messages.accept(
                MessageRequest(
                    request_key="alpha-again", conversation_id="room",
                    content=(TextBlock(text="Queue behind the same peer."),),
                    audience=AudienceRequest(kind="agents", agent_ids=("alpha",)),
                ), sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
            )
            again = await execution.deliveries.claim(
                "same-thread", now=time.time(), lease_seconds=120,
            )
            assert again is not None and again.delivery.target.agent_id == "alpha"
            with pytest.raises(ServiceError, match="capacity"):
                await execution.bind(again)
            assert await execution.deliveries.launch(again.delivery.id) is None
            replay = await execution.bind(claims["alpha"])
            assert replay.turn_id == alpha.turn_id

            async def counts(connection):
                return (
                    await connection.scalar(select(func.count()).select_from(execution_deliveries)
                                            .where(execution_deliveries.c.status == "active")),
                    await connection.scalar(select(func.count()).select_from(turns)),
                )
            assert await app.store.work_read(counts) == (expected_active, expected_active)
