import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from krim_agent.accounts.service import IdentityService
from krim_agent.contracts import ServiceError
from krim_agent.development.dependency_settings import (
    POLICY_ID,
    STANDARD_HOSTS,
    DependencySettings,
    DependencySettingsInput,
)
from krim_agent.development.service import DevelopmentService, ShellInput
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sandbox.service import SandboxService
from krim_agent.storage.development_models import project_access_records
from krim_agent.storage.sqlite import SQLiteStore


async def fixture(tmp_path):
    from contextlib import asynccontextmanager

    store = await SQLiteStore.open(tmp_path / "settings.sqlite")
    identities = await IdentityService.open(store)
    result = await identities.bootstrap("dependency test", request_key="boot")
    actor = identities.authenticate("Bearer " + str(result.token))
    sandbox = SandboxService(store, identities, SandboxConfiguration())
    project = await sandbox.create_project(actor, {
        "workspace_id": actor.memberships[0].workspace_id, "title": "dependencies",
    }, request_key="project")
    invalidations = []

    @asynccontextmanager
    async def access_update(owner, project_id, **kwargs):
        yield
        invalidations.append((owner, project_id, kwargs))

    service = SimpleNamespace(store=store, identities=identities, sandbox=sandbox,
                              _access_update=access_update)
    settings = DependencySettings(service)
    return store, sandbox, actor, project["project_id"], settings, invalidations


async def test_settings_are_explicit_project_bound_cas_and_idempotent(tmp_path):
    store, sandbox, actor, project, settings, invalidations = await fixture(tmp_path)
    try:
        initial = await settings.read(actor, project)
        assert initial["mode"] == "unconfigured"
        assert initial["status"] == "unconfigured"
        assert await settings.policy(actor, project) is None
        body = DependencySettingsInput(
            request_key="configure", expected_revision=0, mode="standard",
        )
        first = await settings.configure(actor, project, body)
        replay = await settings.configure(actor, project, body)
        assert replay == first
        ready = await settings.read(actor, project)
        assert ready["status"] == "ready"
        assert ready["hosts"] == list(STANDARD_HOSTS)
        assert ready["can_manage"] is True
        assert await settings.policy(actor, project) == POLICY_ID + "-1"
        assert 6 * 86400 < ready["expires_at"] - time.time() <= 7 * 86400
        with pytest.raises(ServiceError, match="revision_conflict"):
            await settings.configure(
                actor, project, body.model_copy(update={"request_key": "stale"}),
            )
        with pytest.raises(ServiceError, match="key_conflict"):
            await settings.configure(actor, project, body.model_copy(update={"mode": "offline"}))
        await settings.configure(actor, project, DependencySettingsInput(
            request_key="offline", expected_revision=1, mode="offline",
        ))
        assert await settings.policy(actor, project) is None
        async with store.engine.connect() as conn:
            record = await conn.scalar(select(project_access_records.c.document).where(
                project_access_records.c.project_id == project,
                project_access_records.c.resource_id == POLICY_ID + "-1",
            ))
        assert record["revoked"] is True
        assert record["revision"] == 2
        assert invalidations
    finally:
        await sandbox.close()
        await store.close()


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "*.example.com",
                                 "https://example.com", "localhost", "example.com:443"])
async def test_custom_sources_reject_addresses_wildcards_and_urls(tmp_path, host):
    store, sandbox, actor, project, settings, _ = await fixture(tmp_path)
    try:
        with pytest.raises((ServiceError, ValueError)):
            await settings.configure(actor, project, DependencySettingsInput(
                request_key="unsafe", expected_revision=0, mode="custom", hosts=[host],
            ))
        assert (await settings.read(actor, project))["revision"] == 0
    finally:
        await sandbox.close()
        await store.close()


async def test_command_uses_approved_default_only_for_run_and_can_choose_offline(tmp_path):
    from krim_agent.development.contracts import EnvironmentHandle, OperationIdentity, RunOwnership

    store, sandbox, actor, project, settings, _ = await fixture(tmp_path)
    try:
        environment = EnvironmentHandle(owner_id=actor.principal_id, project_id=project,
                                        environment_id="environment", generation=1, state="ready")
        ownership = RunOwnership(owner_id=actor.principal_id, session_id="session", run_id="run")
        scope = SimpleNamespace(actor=actor, environment=environment, ownership=ownership,
                                workspace_id=actor.memberships[0].workspace_id)
        identity = OperationIdentity(operation_id="op", call_id="call", environment=environment,
                                     ownership=ownership, request_digest="a" * 64)
        service = SimpleNamespace(dependency_settings=settings)
        async def command(values):
            return await DevelopmentService._command(
                service, scope, values, identity, None, activate=False,
            )

        assert (await command(ShellInput(command="npm install"))
                ).authorization.network_policy_ref is None
        await settings.configure(actor, project, DependencySettingsInput(
            request_key="standard", expected_revision=0, mode="standard",
        ))
        authorized = await command(ShellInput(command="npm install"))
        assert authorized.authorization.network_policy_ref == POLICY_ID + "-1"
        assert (await command(ShellInput(command="node app.js", lifecycle="project_service"))
                ).authorization.network_policy_ref is None
        assert (await command(ShellInput(command="npm test", network="offline"))
                ).authorization.network_policy_ref is None
        assert authorized.authorization.arguments_digest != (
            await command(ShellInput(command="npm install", network="offline"))
        ).authorization.arguments_digest
    finally:
        await sandbox.close()
        await store.close()


async def test_settings_survive_reopen_without_authorizing_a_different_project(tmp_path):
    store, sandbox, actor, project, settings, _ = await fixture(tmp_path)
    await settings.configure(actor, project, DependencySettingsInput(
        request_key="custom", expected_revision=0, mode="custom", hosts=["cdn.example.com"],
    ))
    await sandbox.close()
    await store.close()
    reopened = await SQLiteStore.open(tmp_path / "settings.sqlite")
    try:
        identities = await IdentityService.open(reopened)
        sandbox = SandboxService(reopened, identities, SandboxConfiguration())
        restored = DependencySettings(SimpleNamespace(store=reopened, identities=identities,
                                                      sandbox=sandbox))
        assert (await restored.read(actor, project))["hosts"] == [
            *STANDARD_HOSTS, "cdn.example.com",
        ]
        with pytest.raises(ServiceError):
            await restored.read(actor, "different-project")
    finally:
        await sandbox.close()
        await reopened.close()
