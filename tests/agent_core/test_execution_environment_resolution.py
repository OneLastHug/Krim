"""统一执行环境：Code 与协作成员共用同一解析与装配入口。

证据范围：沙箱侧使用真实 StorageBroker 文件语义；开发侧使用真实
DevelopmentService、终端授权、审批与资源链，仅容器传输被进程内 broker
替换（与 tests/coding_agent/test_development_entrypoint.py 同一替身边界）。
本文件不主张真实容器隔离验收。
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_collaboration_e2e_authority import (
    boot_admin,
    delivery_row,
    managed_admin,
    seed,
    send,
    wait_delivery,
)

from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import ParticipantRef
from krim_agent.collaboration.conversations import ConversationCreate
from krim_agent.composition import open_application
from krim_agent.contracts import ServiceError
from krim_agent.development.configuration import DevelopmentConfiguration
from krim_agent.development.service import DevelopmentService
from krim_agent.execution_environments import KIND_TARGETS
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.sandbox.configuration import SandboxConfiguration
from krim_agent.sandbox.filesystem import ProjectFiles
from krim_agent.sessions.types import SessionCreate
from krim_agent.storage import execution_environments as environment_sql
from krim_agent.storage.collaboration_execution_models import execution_segments
from krim_agent.storage.models import sessions

IMAGE = "sha256:" + "a" * 64


class ProjectBroker:
    """真实项目文件语义；只把容器/broker 传输换成进程内实现。"""

    def __init__(self, root) -> None:
        self.root = root
        self.files = ProjectFiles(root)

    async def call(self, action, **values):
        if action == "provision_environment":
            return {"status": "ready"}
        if action == "provision_project":
            self.files.create(values["environment_id"], values["project_id"])
            return {"status": "ready"}
        if action == "read":
            return self.files.read(**values)
        if action == "list":
            return self.files.list(**values)
        raise AssertionError("unexpected broker action: " + action)


class Script:
    """按角色与轮次产出工具调用；记录每一次模型请求。"""

    def __init__(self, tool: str | None = None, arguments: dict | None = None) -> None:
        self.tool = tool
        self.arguments = arguments or {}
        self.calls: list[list] = []

    async def stream(self, messages, tools):
        self.calls.append(list(messages))
        if self.tool is not None and not any(message.tool_calls for message in messages):
            yield ModelToolCall(id="call-1", name=self.tool, arguments=self.arguments)
            return
        yield ModelText(text="任务完成")

    async def close(self):
        pass


def ready_environment(development):
    """真实登记记录 + 受控就绪转换；不跳过任何授权或账本步骤。"""

    async def start(handle):
        record = await development.repositories.environments.resolve(handle)
        ready = replace(
            record, revision=record.revision + 1,
            environment=record.environment.model_copy(update={"state": "ready"}),
        )
        await development.repositories.environments.compare_and_swap(record, ready)
        from test_git_snapshot_adapter_v2 import LocalReadRunner

        # This fixture replaces container transport with local processes. The
        # read worker must use the same registered local project mapping.
        development.environments.runner = LocalReadRunner(ready.content_path)
        return ready.environment

    return start



@asynccontextmanager
async def environment_application(tmp_path, monkeypatch, provider, *, sandbox: bool):
    """按需装配脚本沙箱与开发工作区的真实应用（同一项目、同一账号）。"""
    path = tmp_path / "environment.sqlite"
    token = await boot_admin(path)
    environments = tmp_path / "environments"
    environments.mkdir(mode=0o700)

    async def supervisor(_self):
        return

    monkeypatch.setattr(DevelopmentService, "start_supervisor", supervisor)
    from krim_agent.sandbox import service as sandbox_module

    broker = ProjectBroker(environments)
    monkeypatch.setattr(sandbox_module, "BrokerClient", lambda *args, **kwargs: broker)
    app = await open_application(
        path, provider=provider,
        sandbox_configuration=SandboxConfiguration(
            broker_socket=tmp_path / "fixture.sock",
            command_image=(IMAGE if sandbox else None),
        ),
        development_configuration=DevelopmentConfiguration(
            image_id=IMAGE, broker_environments_root=environments,
            private_state_root=tmp_path / "private",
        ),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        actor, workspace = await managed_admin(app, token)
        project = await app.sandbox.create_project(
            actor, {"workspace_id": workspace, "title": "环境统一"}, request_key="project",
        )
        await app.sandbox.provision(
            actor, project_id=project["project_id"], request_key="provision",
        )
        development = app.development
        import os

        def verify_local_mount(spec):
            # Match the real verifier's path/fd/inode checks. The functional
            # transport runs as this test user, not the container uid 65532.
            path = spec.mount.path
            if path.resolve(strict=True) != path:
                raise ServiceError("environment_binding_changed")
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
            finally:
                os.close(fd)
            if ((info.st_dev, info.st_ino) != (spec.mount.device, spec.mount.inode)
                    or (info.st_uid, info.st_gid) != (os.getuid(), os.getgid())):
                raise ServiceError("environment_binding_changed")

        monkeypatch.setattr(development.environments, "mount_check", verify_local_mount)
        monkeypatch.setattr(development.environments, "start", ready_environment(development))
        from fixtures.execution_environment_local import LocalExecutionPort

        supervisor_root = tmp_path / "test-supervisors"
        supervisor_root.mkdir(mode=0o700)
        port = LocalExecutionPort(development, supervisor_root)
        port.attach()
        yield SimpleNamespace(
            app=app, actor=actor, workspace=workspace, project=project["project_id"],
            port=port, broker=broker, token=token,
        )
    finally:
        try:
            await asyncio.wait_for(app.close(), 90)
        finally:
            if "port" in locals():
                await port.close()


async def create_session(app, actor, workspace, project_id, **overrides):
    body = {
        "request_key": "code-" + str(time.time_ns()),
        "title": "Code 会话",
        "project_id": project_id,
    }
    body.update(overrides)
    return await app.sessions.create(actor, workspace, SessionCreate(**body))


async def frozen_session(app, session_id):
    async def read(conn):
        return (await conn.execute(select(
            sessions.c.target_key, sessions.c.target,
        ).where(sessions.c.id == session_id))).mappings().one()

    return await app.store.work_read(read)


async def peer_session_id(app, delivery_id: str) -> str:
    from krim_agent.storage.collaboration_execution_models import (
        execution_deliveries as executions,
    )

    async def read(conn):
        segment_id = await conn.scalar(select(executions.c.segment_id).where(
            executions.c.delivery_id == delivery_id,
        ))
        return await conn.scalar(select(execution_segments.c.session_id).where(
            execution_segments.c.id == segment_id,
        ))

    return str(await app.store.work_read(read))


async def open_room(app, actor, workspace, project_id, *, names=("alpha",)):
    await seed(app, actor, workspace, names=names)
    await app.collaboration.conversations.create(
        actor, workspace, ConversationCreate(
            title="room", project_id=project_id,
            participants=tuple(ParticipantRef(kind="agent", id=name) for name in names),
        ), conversation_id="room",
    )
    return await app.collaboration.resolve_human_grant(actor, workspace, "room", "message")


async def session_titles(app):
    async def read(conn):
        return list(await conn.scalars(
            select(sessions.c.title).where(sessions.c.title == "Code 会话")
        ))

    return await app.store.work_read(read)


async def segment_generations(app):
    async def read(conn):
        return list(await conn.scalars(
            select(execution_segments.c.generation).order_by(execution_segments.c.generation)
        ))

    return await app.store.work_read(read)


async def test_both_entries_resolve_the_same_prepared_development_workspace(
    tmp_path, monkeypatch,
):
    """同项目、同授权下 Code 与 peer 解析出同一环境与同一工具面。"""
    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as world:
        app, actor, workspace, project = (
            world.app, world.actor, world.workspace, world.project,
        )
        await app.development.prepare_project(actor, project, request_key="prepare")
        await environment_sql.set_preference(
            app.store, principal=actor, project_id=project, mode="development",
            expected_revision=0,
        )
        decision = await app.environments.decide(
            principal=actor, project_id=project, requested=None,
        )
        assert (decision.kind, decision.target_key) == (
            "development", KIND_TARGETS["development"],
        )
        assert decision.selection_source == "project"
        code = await create_session(app, actor, workspace, project)

        grant = await open_room(app, actor, workspace, project)
        accepted = await send(app, grant, "ask", "room", targets=("alpha",), text="跑一下")
        await wait_delivery(accepted.deliveries[0].id, app)
        peer_id = await peer_session_id(app, accepted.deliveries[0].id)
        code_frozen = await frozen_session(app, code.id)
        peer_frozen = await frozen_session(app, peer_id)

        assert code_frozen["target_key"] == peer_frozen["target_key"] == "target-development"
        code_tools = {item["name"] for item in code_frozen["target"]["tools"]}
        peer_tools = {item["name"] for item in peer_frozen["target"]["tools"]}
        assert code_tools == peer_tools
        assert {"shell", "read", "write", "edit", "list", "find", "search"} <= code_tools


async def test_peer_really_runs_a_development_tool_not_only_schema(tmp_path, monkeypatch):
    """peer 在开发工作区真实执行 shell：终端授权与预留真实发生。"""
    provider = Script(tool="shell", arguments={"command": "printf unified"})
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as world:
        app, actor, workspace, project = (
            world.app, world.actor, world.workspace, world.project,
        )
        await app.development.prepare_project(actor, project, request_key="prepare")
        await environment_sql.set_preference(
            app.store, principal=actor, project_id=project, mode="development",
            expected_revision=0,
        )
        grant = await open_room(app, actor, workspace, project)
        accepted = await send(app, grant, "run", "room", targets=("alpha",), text="跑一下")
        await wait_delivery(accepted.deliveries[0].id, app)
        submitted = world.port.requests
        assert submitted, "peer 未真正提交开发命令"
        assert submitted[0].environment.project_id == project
        assert submitted[0].authorization.actor_id == actor.principal_id
        worker = world.port.workers[project]
        process = next(iter(worker.processes.values()))
        assert process.finished.is_set()
        assert process.record["exit_code"] == 0
        assert process.log.read(0, 32768, eof=True)["text"] == "unified"
        row = await delivery_row(app, "alpha")
        assert row["status"] == "completed", row


async def test_sandbox_stays_usable_without_any_development_workspace(tmp_path, monkeypatch):
    """脚本沙箱不依赖开发工作区：未准备开发环境的项目解析为沙箱。"""
    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as world:
        app, actor, workspace, project = (
            world.app, world.actor, world.workspace, world.project,
        )
        decision = await app.environments.decide(
            principal=actor, project_id=project, requested=None,
        )
        assert (decision.kind, decision.target_key) == ("sandbox", KIND_TARGETS["sandbox"])
        session = await create_session(app, actor, workspace, project)
        frozen = await frozen_session(app, session.id)
        assert frozen["target_key"] == "target-http"
        tools = {item["name"] for item in frozen["target"]["tools"]}
        assert {"sandbox_read", "sandbox_command_run", "sandbox_write"} <= tools
        assert "shell" not in tools


async def test_explicit_unavailable_environment_is_refused_not_switched(tmp_path, monkeypatch):
    """请求不可用的环境：给出具体原因并拒绝，不静默改用另一种。"""
    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as world:
        app, actor, workspace, project = (
            world.app, world.actor, world.workspace, world.project,
        )
        with pytest.raises(ServiceError) as refused:
            await app.environments.decide(
                principal=actor, project_id=project, requested="development",
            )
        assert refused.value.code == "environment_not_prepared"
        with pytest.raises(ServiceError) as failure:
            await create_session(app, actor, workspace, project, environment="development")
        assert failure.value.code == "environment_not_prepared"
        assert await session_titles(app) == [], "被拒绝的请求不得留下会话"


async def test_project_preference_selects_between_two_available_environments(
    tmp_path, monkeypatch,
):
    """两种环境都可用时由项目偏好决定，并以 revision CAS 更新。"""
    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as world:
        app, actor, workspace, project = (
            world.app, world.actor, world.workspace, world.project,
        )
        await app.development.prepare_project(actor, project, request_key="prepare")
        await environment_sql.set_preference(
            app.store, principal=actor, project_id=project, mode="development",
            expected_revision=0,
        )
        automatic = await app.environments.decide(
            principal=actor, project_id=project, requested=None,
        )
        assert automatic.kind == "development"
        updated = await environment_sql.set_preference(
            app.store, principal=actor, project_id=project, mode="sandbox",
            expected_revision=1,
        )
        assert updated.revision == 2
        chosen = await app.environments.decide(
            principal=actor, project_id=project, requested=None,
        )
        assert (chosen.kind, chosen.mode, chosen.selection_source, chosen.revision) == (
            "sandbox", "sandbox", "project", 2,
        )
        session = await create_session(app, actor, workspace, project)
        assert (await frozen_session(app, session.id))["target_key"] == "target-http"
        with pytest.raises(ServiceError) as conflict:
            await environment_sql.set_preference(
                app.store, principal=actor, project_id=project, mode="development",
                expected_revision=0,
            )
        assert conflict.value.code == "revision_conflict"
        # 会话显式请求优先于项目偏好。
        explicit = await create_session(app, actor, workspace, project, environment="development")
        assert (await frozen_session(app, explicit.id))["target_key"] == "target-development"


async def test_environment_change_starts_a_new_context_segment(tmp_path, monkeypatch):
    """环境变化后新输入重新解析并建立新上下文段，旧段与旧目标不被改写。"""
    provider = Script()
    async with environment_application(tmp_path, monkeypatch, provider, sandbox=True) as world:
        app, actor, workspace, project = (
            world.app, world.actor, world.workspace, world.project,
        )
        await app.development.prepare_project(actor, project, request_key="prepare")
        await environment_sql.set_preference(
            app.store, principal=actor, project_id=project, mode="development",
            expected_revision=0,
        )
        grant = await open_room(app, actor, workspace, project)
        first = await send(app, grant, "one", "room", targets=("alpha",), text="第一轮")
        await wait_delivery(first.deliveries[0].id, app)
        first_session = await peer_session_id(app, first.deliveries[0].id)

        assert await segment_generations(app) == [1]
        await environment_sql.set_preference(
            app.store, principal=actor, project_id=project, mode="sandbox",
            expected_revision=1,
        )
        second = await send(app, grant, "two", "room", targets=("alpha",), text="第二轮")
        await wait_delivery(second.deliveries[0].id, app)
        assert await segment_generations(app) == [1, 2], "环境变化必须建立新上下文段"
        second_session = await peer_session_id(app, second.deliveries[0].id)
        assert second_session != first_session
        original = await frozen_session(app, first_session)
        changed = await frozen_session(app, second_session)
        assert original["target_key"] == "target-development"
        assert changed["target_key"] == "target-http"
