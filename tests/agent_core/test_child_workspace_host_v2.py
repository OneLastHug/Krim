"""Child resolver with real peer bootstrap, SQLite grants and task ownership.

The existing environment fixture replaces container transport only. No
execution authority, grant check, ready verifier or child resolver is mocked.
"""
from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import update
from test_collaboration_e2e_authority import send
from test_execution_environment_resolution import environment_application, open_room
from test_peer_workspace_full_run import (
    _approval_or_terminal,
    _approve,
    _launch,
    _manual_before_submit,
    _preparation,
    _ready,
)

from krim_agent.collaboration.execution.child_workspaces import ChildWorkspaceHost
from krim_agent.collaboration.execution.workspace_contracts import PeerWorkspaceSelectionRequest
from krim_agent.contracts import RunRequest, ServiceError
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.storage.subagent_models import subagent_activations
from krim_agent.subagents.service import Caller
from krim_agent.subagents.storage import SubagentStore
from krim_agent.subagents.types import AcceptSpawn, ReserveAgent, StartTask, TreeScope
from krim_agent.tools.session import SessionToolScope


class ParentWritesThenWaits:
    def __init__(self):
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, messages, tools):
        if not any(message.role == "tool" for message in messages):
            yield ModelToolCall(id="parent-write", name="write", arguments={
                "path": "value.txt", "content": "parent sentinel\n",
                "expected_sha256": hashlib.sha256(b"source-before\n").hexdigest(),
            })
            return
        self.blocked.set()
        await self.release.wait()
        yield ModelText(text="parent finished")

    async def close(self):
        self.release.set()


@asynccontextmanager
async def child_world(tmp_path, monkeypatch):
    model = ParentWritesThenWaits()
    async with environment_application(tmp_path, monkeypatch, model, sandbox=True) as world:
        root = await _ready(world)
        _manual_before_submit(world, monkeypatch)
        grant = await open_room(world.app, world.actor, world.workspace, world.project)
        execution = world.app.collaboration.execution
        await execution.set_workspace_selection(
            grant, "room", "alpha", PeerWorkspaceSelectionRequest(
                request_key="child-host-isolated", expected_revision=0, mode="isolated",
                reason="parent source view", access="write",
            ),
        )
        accepted = await send(world.app, grant, "parent-input", "room", targets=("alpha",),
                              text="write parent sentinel then wait")
        turn = await _launch(world, accepted.deliveries[0].id)
        bootstrap = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(bootstrap, dict) and bootstrap["name"] == "shell"
        await _approve(world, turn.session_id, turn.id, bootstrap, key="approve-parent-bootstrap")
        write = await _approval_or_terminal(world, turn.run_id)
        assert isinstance(write, dict) and write["name"] == "write"
        await _approve(world, turn.session_id, turn.id, write, key="approve-parent-write")
        await asyncio.wait_for(model.blocked.wait(), 30)
        prep = await _preparation(world, accepted.deliveries[0].id)
        assert prep["state"] == "ready"
        parent_directory = prep["intent"]["assignment"]["directory"]
        assert (root / "value.txt").read_bytes() == b"source-before\n"
        assert (root / parent_directory / "value.txt").read_bytes() == b"parent sentinel\n"
        repository = SubagentStore(world.app.store)
        tree = await repository.ensure_tree(TreeScope(
            session_id=turn.session_id, turn_id=turn.id, run_id=turn.run_id,
            workspace_id=world.workspace, owner_id=world.actor.principal_id,
            project_id=world.project, request_key="parent-tree",
        ))
        parent = await repository.reserve_agent(ReserveAgent(
            tree_id=tree["tree_id"], role="root", path="lead", provider="sdk_session",
            profile="root", provider_version="1", profile_version="1", request_key="root-member",
        ))
        scope = SessionToolScope(
            actor=world.actor, workspace_id=world.workspace, session_id=turn.session_id,
            turn_id=turn.id, run_id=turn.run_id, project_id=world.project,
        )
        caller = Caller(parent["agent"], tree, scope)
        host = ChildWorkspaceHost(execution, contract_ready=True)
        try:
            yield SimpleNamespace(**vars(world), root=root, turn=turn, repository=repository,
                                  caller=caller, host=host, parent_directory=parent_directory)
        finally:
            model.release.set()


async def reserve_child(world, name="worker"):
    return await world.repository.reserve_agent(ReserveAgent(
        tree_id=world.caller.tree["tree_id"], parent_id=world.caller.member["agent_id"],
        path="lead/" + name, provider="sdk_session", profile="reader",
        provider_version="1", profile_version="1", request_key="child-" + name,
    ))


@pytest.mark.asyncio
async def test_real_peer_readonly_child_freezes_parent_sentinel(tmp_path, monkeypatch):
    async with child_world(tmp_path, monkeypatch) as world:
        reserved = await reserve_child(world)
        facts = await world.host.for_spawn(
            world.caller, child_agent_id=reserved["agent"]["agent_id"],
            activation_id=reserved["activation"]["activation_id"],
            profile_workspace="shared_read_only", provider_kind="sdk_session",
        )
        assert facts.assignment.mode == "shared_read_only"
        assert facts.target_view.directory == world.parent_directory
        assert facts.target_view.access == "read"
        assert facts.baseline.manifest[0].sha256 == hashlib.sha256(b"parent sentinel\n").hexdigest()
        child_directory = ".krim/subagent-workspaces/" + reserved["agent"]["agent_id"]
        assert not (world.root / child_directory).exists()
        await world.host.recheck_spawn(world.caller, facts)
        payload = {"child_workspace": facts.model_dump(mode="json"),
                   "profile_snapshot": {"provider": "sdk_session", "workspace": "shared_read_only"},
                   "text": "read sentinel"}
        accepted = await world.repository.accept_spawn(AcceptSpawn(
            agent_id=reserved["agent"]["agent_id"],
            activation_id=reserved["activation"]["activation_id"], input=payload,
            parent_run_id=world.turn.run_id,
        ))
        started = await world.repository.start_task(StartTask(
            agent_id=reserved["agent"]["agent_id"], task_id=accepted["task_id"],
            activation_id=reserved["activation"]["activation_id"],
            request=RunRequest(text="read sentinel", request_key="child-read-run"),
            target={"key": "target-development", "tools": []}, owner_turn_id=world.turn.id,
        ))
        child_scope = replace(world.caller.scope, run_id=started["run_id"])
        assert await world.host.for_run(child_scope) == facts
        with pytest.raises(ServiceError, match="permission_denied"):
            await world.host.for_run(replace(child_scope, project_id="forged-project"))
        async def release(conn):
            await conn.execute(update(subagent_activations).where(
                subagent_activations.c.id == facts.target_view.activation_id,
            ).values(status="released"))
        await world.app.store.work_write(release, lambda: asyncio.sleep(0, result=None))
        with pytest.raises(ServiceError, match="permission_denied"):
            await world.host.for_run(child_scope)


@pytest.mark.asyncio
async def test_parent_child_resolver_rejects_cross_tree_and_process_profile(tmp_path, monkeypatch):
    async with child_world(tmp_path, monkeypatch) as world:
        reserved = await reserve_child(world)
        arguments = {"child_agent_id": reserved["agent"]["agent_id"],
                     "activation_id": reserved["activation"]["activation_id"],
                     "profile_workspace": "isolated_write"}
        with pytest.raises(ServiceError, match="workspace_contract_required"):
            await world.host.for_spawn(world.caller, **arguments, provider_kind="process")
        bad_caller = Caller(world.caller.member,
                            {**world.caller.tree, "tree_id": "other-tree"}, world.caller.scope)
        with pytest.raises(ServiceError, match="permission_denied"):
            await world.host.for_spawn(bad_caller, **arguments, provider_kind="sdk_session")
