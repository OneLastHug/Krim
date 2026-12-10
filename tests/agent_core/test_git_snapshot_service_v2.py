"""Snapshot adapter with the real account/project/environment service chain.

Only Docker snapshot transport is replaced with the fixed-script local runner.
This is not a real container or mount-isolation acceptance result.
"""
from __future__ import annotations

from sqlalchemy import update
from test_execution_environment_resolution import Script, environment_application
from test_git_snapshot_adapter_v2 import LocalReadRunner
from test_peer_workspace_full_run import _ready
from test_workspace_bootstrap_v2 import repository

from krim_agent.collaboration.workspaces.git_snapshot_adapter import DevelopmentGitSnapshotAdapter
from krim_agent.contracts import ServiceError
from krim_agent.storage.development_models import development_environments


async def test_git_adapter_real_service_environment_and_project_checks(tmp_path, monkeypatch):
    import pytest

    async with environment_application(tmp_path, monkeypatch, Script(), sandbox=True) as world:
        root = await _ready(world)
        head = repository(root, 451)
        (root / "file-0000.txt").write_bytes(b"user uncommitted\n")
        runner = LocalReadRunner(root)
        world.app.development.environments.runner = runner
        execution = world.app.collaboration.execution

        async def decide(conn):
            return await world.app.environments.decide_in_transaction(
                conn, principal=world.actor, project_id=world.project, requested="development",
            )

        environment = await world.app.store.work_read(decide)

        async def check():
            world.app.identities.validate(world.actor)
            project = await world.app.sandbox.project(world.actor, world.project)
            assert project["principal_id"] == world.actor.principal_id

        assignment, baseline = await DevelopmentGitSnapshotAdapter(execution).assign(
            actor=world.actor, project_id=world.project, environment=environment,
            check=check, agent_id="peer-snapshot", input_version=1,
        )
        assert baseline.head == head and baseline.baseline_source == "git_head"
        assert assignment.baseline_source == "git_head"
        assert len(baseline.manifest) == 453  # repository files, .gitignore, existing value.txt
        assert runner.value is None
        assert not (root / assignment.directory).exists()
        assert (root / "file-0000.txt").read_bytes() == b"user uncommitted\n"

        async def replace_generation(conn):
            raw = await conn.scalar(development_environments.select().with_only_columns(
                development_environments.c.record,
            ).where(development_environments.c.project_id == world.project))
            raw = {**raw, "environment": {**raw["environment"],
                                         "generation": raw["environment"]["generation"] + 1}}
            await conn.execute(update(development_environments).where(
                development_environments.c.project_id == world.project,
            ).values(generation=raw["environment"]["generation"], record=raw))

        await world.app.store.work_write(replace_generation, lambda: _none())
        before = len(runner.calls)
        with pytest.raises(ServiceError):
            await DevelopmentGitSnapshotAdapter(execution).assign(
                actor=world.actor, project_id=world.project, environment=environment,
                check=check, agent_id="stale-peer", input_version=1,
            )
        assert len(runner.calls) == before


async def _none():
    return None
