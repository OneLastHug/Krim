"""S6 控制/授权组合验收：分段降权不回放旧工具结果、跨来源授权隔离、人工审批不可被 agent 文本冒用。

真实 open_application → CollaborationApplication → ExecutionService → SessionService/RunService；
模型为脚本化 provider（providers.types 协议），不产生付费请求。时序只用 asyncio.Event/轮询终态，
不靠 sleep 推断交错。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic import BaseModel, JsonValue
from sqlalchemy import select

from krim_agent.accounts.models import CreateAccountBody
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
from krim_agent.composition import open_application
from krim_agent.contracts import ApprovalReply, ServiceError, StrictModel
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.security import LOCAL, Membership
from krim_agent.sessions.types import ControlRequest, TurnRequest
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_models import collab_deliveries
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import ToolSource, ToolSpec
from krim_agent.tools.registry import ToolRegistry

MARKER = "PROBE-RESULT-e2e-6f3a"


class ProbeArgs(StrictModel):
    path: str


class GuardedArgs(StrictModel):
    action: str


async def terminal_deliveries(app, count):
    async with asyncio.timeout(90):
        while True:
            rows = await app.store.work_read(
                lambda conn: conn.execute(select(collab_deliveries)),
            )
            values = [dict(row) for row in rows.mappings()]
            if len(values) == count and all(
                row["status"] in {"completed", "failed", "cancelled"} for row in values
            ):
                return values
            assert app.collaboration.execution.failure is None
            await asyncio.sleep(0.02)


async def delivery_failure_detail(app, row):
    detail = {"delivery": dict(row)}
    launch = row.get("launch")
    if launch:
        turn = await session_sql.get_turn(app.store, launch["turn_id"])
        detail["turn"] = {"status": turn.status, "code": turn.code}
        if turn.run_id:
            view = await app.service.get(turn.run_id)
            detail["run"] = {"status": view.status, "code": getattr(view, "code", None)}
            detail["events"] = [
                (event.kind, event.data) for event in await app.service.events(turn.run_id)
            ][-12:]
    detail["execution_failure"] = app.collaboration.execution.failure
    return detail


async def wait_delivery(delivery_id, app, status="completed"):
    async with asyncio.timeout(60):
        while True:
            rows = await delivery_rows(app)
            row = next((r for r in rows if r["id"] == delivery_id), None)
            if row is not None and row["status"] == status:
                return row
            if row is not None and row["status"] in {"failed", "cancelled"}:
                raise AssertionError(await delivery_failure_detail(app, row))
            assert app.collaboration.execution.failure is None, app.collaboration.execution.failure
            await asyncio.sleep(0.02)


async def delivery_rows(app):
    rows = await app.store.work_read(
        lambda conn: conn.execute(select(collab_deliveries)),
    )
    return [dict(row) for row in rows.mappings()]


async def delivery_row(app, agent_id):
    values = await delivery_rows(app)
    return next((r for r in values if r["target_agent_id"] == agent_id), None)


async def seed(app, actor, workspace, *, names):
    c = app.collaboration
    for name in names:
        await c.agents.create(
            actor, workspace,
            AgentConfiguration(name=name, role_prompt="Role " + name),
            agent_id=name,
        )
    return c


async def make_room(app, actor, workspace, conversation_id, names):
    await app.collaboration.conversations.create(
        actor, workspace, ConversationCreate(
            title=conversation_id,
            participants=tuple(ParticipantRef(kind="agent", id=name) for name in names),
        ), conversation_id=conversation_id,
    )
    return await app.collaboration.resolve_human_grant(
        actor, workspace, conversation_id, "message",
    )


async def send(app, grant, key, conversation_id, *, targets, text):
    return await app.collaboration.messages.accept(
        MessageRequest(
            request_key=key, conversation_id=conversation_id,
            content=(TextBlock(text=text),),
            audience=AudienceRequest(kind="agents", agent_ids=targets),
        ), sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
    )


def role_of(messages):
    for name in ("alpha", "beta"):
        if any(m.role == "system" and "Role " + name in m.content for m in messages):
            return name
    raise AssertionError("no peer role marker in system prompt")


async def wait_run(app, run_id, status, limit=45):
    async with asyncio.timeout(limit):
        while True:
            view = await app.service.get(run_id)
            if view.status == status:
                return view
            assert view.status not in {"failed", "aborted", "cancelled"}, view
            await asyncio.sleep(0.02)


async def boot_admin(path: Path) -> str:
    store = await SQLiteStore.open(path)
    try:
        identities = await IdentityService.open(store)
        result = await identities.bootstrap("S6管理员", request_key="s6-bootstrap")
        return result.token
    finally:
        await store.close()


async def managed_admin(app, token):
    admin = app.identities.authenticate("Bearer " + token)
    profile = await app.identities.profile(admin)
    workspace = next(ref.workspace_id for ref in profile.workspaces if ref.personal)
    return admin, workspace


async def second_human(app, admin, workspace, name, *, approve):
    account = await app.identities.create_account(
        admin, CreateAccountBody(
            display_name=name,
            memberships=(Membership(workspace_id=workspace, role="member", approve=approve),),
        ), request_key="account-" + name,
    )
    issued = await app.identities.issue_key(
        admin, account.account.principal_id, {}, request_key="key-" + name,
    )
    return app.identities.authenticate("Bearer " + issued.token)


async def test_downgraded_segment_replays_no_old_tool_results(tmp_path: Path):
    probe_calls = []

    async def probe(arguments: BaseModel) -> JsonValue:
        probe_calls.append(arguments)
        return {"marker": MARKER}

    class Script:
        def __init__(self):
            self.histories = []

        async def stream(self, messages, tools):
            assert role_of(messages) == "alpha"
            self.histories.append(list(messages))
            if len(self.histories) == 1:
                yield ModelToolCall(id="probe-1", name="probe", arguments={"path": "x"})
            else:
                yield ModelText(text="done")

        async def close(self):
            return None

    async def policy(invocation):
        return "allow"

    provider = Script()
    app = await open_application(
        tmp_path / "downgrade.sqlite", provider=provider, policy=policy,
        registry=ToolRegistry((ToolSpec(
            "probe", ProbeArgs, probe, {"type": "object"}, "test/1", "a" * 64,
            description="fixture probe",
        ),)),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        c = await seed(app, LOCAL, "local", names=("alpha",))
        grant = await make_room(app, LOCAL, "local", "room", ("alpha",))
        accepted = await send(app, grant, "first", "room", targets=("alpha",),
                              text="run the probe")
        first_id = accepted.deliveries[0].id
        rows = await terminal_deliveries(app, 1)
        first = next(row for row in rows if row["id"] == first_id)
        assert first["status"] == "completed"
        turn = await session_sql.get_turn(app.store, first["launch"]["turn_id"])
        assert len(probe_calls) == 1
        assert any(MARKER in str(m.content) for m in provider.histories[1]), \
            "tool result must exist in the original segment"

        narrowed = grant.model_copy(update={"revision": grant.revision + 1, "tools": ()})

        async def change(conn):
            await c.repository.put_grant_in_transaction(conn, narrowed)
            return True
        await app.store.work_write(change, lambda: asyncio.sleep(0, result=True))
        second_accept = await send(app, narrowed, "second", "room", targets=("alpha",),
                                   text="second task")
        second_id = second_accept.deliveries[0].id
        rows = await terminal_deliveries(app, 2)
        second = next(row for row in rows if row["id"] == second_id)
        assert second["status"] == "completed"
        assert second["launch"]["session_id"] != first["launch"]["session_id"]
        assert second["launch"]["context_segment_id"] != first["launch"]["context_segment_id"]
        assert len(provider.histories) == 3
        fresh = provider.histories[2]
        assert all(MARKER not in str(m.content) for m in fresh), \
            "downgraded segment must not replay the old tool result"
        assert any(m.role == "system" and "Role alpha" in m.content for m in fresh)
        assert any("second task" in str(m.content) for m in fresh)
        new_turn = await session_sql.get_turn(app.store, second["launch"]["turn_id"])
        assert new_turn.run_id != turn.run_id
    finally:
        await app.close()
        assert app.collaboration.execution.closed


async def test_two_rooms_same_owner_keep_separate_context_and_control(tmp_path: Path):
    """同 owner 两个房间：不同 authority key、独立 peer 会话/上下文、跨房间不可控制。"""

    class Script:
        def __init__(self):
            self.histories = []

        async def stream(self, messages, tools):
            assert role_of(messages) == "alpha"
            self.histories.append(list(messages))
            yield ModelText(text="done")

        async def close(self):
            return None

    provider = Script()
    app = await open_application(
        tmp_path / "rooms.sqlite", provider=provider,
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        await seed(app, LOCAL, "local", names=("alpha",))
        grant_r1 = await make_room(app, LOCAL, "local", "room1", ("alpha",))
        grant_r2 = await make_room(app, LOCAL, "local", "room2", ("alpha",))
        assert grant_r1.context_key() != grant_r2.context_key()

        first_accept = await send(app, grant_r1, "r1", "room1", targets=("alpha",),
                                  text="R1-TASK-alpha")
        first_id = first_accept.deliveries[0].id
        rows = await terminal_deliveries(app, 1)
        assert next(row for row in rows if row["id"] == first_id)["status"] == "completed"
        await send(app, grant_r2, "r2", "room2", targets=("alpha",),
                   text="R2-TASK-beta")
        rows = await terminal_deliveries(app, 2)
        assert all(row["status"] == "completed" for row in rows)
        sessions = {row["launch"]["session_id"] for row in rows}
        assert len(sessions) == 2, "separate authority keys must not share one peer session"

        assert len(provider.histories) == 2
        h_first, h_second = provider.histories
        assert any("R1-TASK" in str(m.content) for m in h_first)
        assert any("R2-TASK" in str(m.content) for m in h_second)
        assert all("R2-TASK" not in str(m.content) for m in h_first), (
            "room1 session must not see room2 task"
        )
        assert all("R1-TASK" not in str(m.content) for m in h_second), (
            "room2 session must not carry room1 task"
        )
        for row in rows:
            turn = await session_sql.get_turn(app.store, row["launch"]["turn_id"])
            context = (await app.store.snapshot(turn.run_id)).session_context
            assert "Role alpha" in context.frozen.system_prompt

        # 跨房间/跨 grant 不可控制：另一房间的当前 grant 不能停止该执行。
        with pytest.raises(ServiceError, match="permission_denied"):
            await app.collaboration.execution.stop_delivery(grant_r2, first_id)
        still = await app.store.work_read(
            lambda conn: conn.execute(select(collab_deliveries)),
        )
        after = [dict(row) for row in still.mappings()]
        assert next(row for row in after if row["id"] == first_id)["status"] == "completed"
    finally:
        await app.close()
        assert app.collaboration.execution.closed


async def test_second_real_principal_is_rejected_before_binding(tmp_path: Path):
    """第二真实 principal 来源：已文档化的独立执行 actor 未接通，必须在 bind 前被拒。

    断言拒绝发生在绑定前（无 launch、无 Run、零模型请求），不借管理员工具执行；
    不涉及托管默认项目路径（该路径见 S6 缺陷记录）。
    """
    token = await boot_admin(tmp_path / "principal.sqlite")

    class Script:
        def __init__(self):
            self.histories = []

        async def stream(self, messages, tools):
            self.histories.append(list(messages))
            yield ModelText(text="done")

        async def close(self):
            return None

    provider = Script()
    app = await open_application(
        tmp_path / "principal.sqlite", provider=provider,
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        admin, workspace = await managed_admin(app, token)
        c = await seed(app, admin, workspace, names=("alpha",))
        grant = await make_room(app, admin, workspace, "room", ("alpha",))
        human2 = await second_human(app, admin, workspace, "human-two", approve=True)
        conversation = await c.conversations.get(admin, workspace, "room")
        await c.conversations.set_member(
            admin, workspace, "room",
            ParticipantRef(kind="human", id=human2.principal_id),
            expected_revision=conversation.revision,
        )
        grant2 = await c.resolve_human_grant(human2, workspace, "room", "message")
        assert grant2.requester != grant.requester
        assert grant2.context_key() != grant.context_key()
        # 成员可读公开历史（读与执行是两套权限）；此处房间尚无消息，读调用合法返回空。
        history = await c.messages.messages(
            grant2, conversation_id="room", after_seq=0, through_seq=100,
        )
        assert history == ()

        accepted = await send(app, grant2, "h2", "room", targets=("alpha",),
                              text="H2-TASK-source-two")
        delivery_id = accepted.deliveries[0].id
        async with asyncio.timeout(60):
            while True:
                rows = await delivery_rows(app)
                row = next(r for r in rows if r["id"] == delivery_id)
                if row["status"] in {"completed", "failed", "cancelled"}:
                    break
                assert app.collaboration.execution.failure is None
                await asyncio.sleep(0.02)
        assert row["status"] == "cancelled" and row["code"] == "permission_denied", (
            "unsupported second-principal delivery must be fenced with permission_denied"
        )
        assert row["launch"] is None, (
            "unsupported second-principal delivery must be rejected before binding"
        )
        assert provider.histories == [], (
            "second-principal delivery must not reach the model"
        )
    finally:
        await app.close()
        assert app.collaboration.execution.closed


class Script:
    """跨 App 实例共用同一类，行为由实例的 calls/counters 区分。"""

    def __init__(self, tag):
        self.tag = tag
        self.calls = []

    async def stream(self, messages, tools):
        self.calls.append(role_of(messages))
        yield ModelText(text="done-" + self.tag)

    async def close(self):
        return None


async def test_restart_and_paused_queue_keep_deliveries_bounded(tmp_path: Path):
    """三个重启场景（同一 provider 类）：A) 干净重启后新 Delivery 正常执行一次；
    B) 存在遗留排队 Turn 时恢复按设计暂停队列，真实 @Delivery 以 queued Turn 休眠、
    零模型调用，resume 后只执行新 Delivery。对应的“迟到输出不唤醒”由
    test_collaboration_execution 的 cancel 组合覆盖（本轮同集合通过）。
    """
    path = tmp_path / "paused.sqlite"
    configuration = CollaborationConfiguration(enabled=True)
    warm = Script("warm")
    app = await open_application(
        path, provider=warm, collaboration_configuration=configuration,
    )
    settings = app.settings
    try:
        await seed(app, LOCAL, "local", names=("alpha",))
        grant = await make_room(app, LOCAL, "local", "room", ("alpha",))
        first = await send(app, grant, "first", "room", targets=("alpha",),
                           text="warm the session")
        first_id = first.deliveries[0].id
        rows = await terminal_deliveries(app, 1)
        warm_row = next(row for row in rows if row["id"] == first_id)
        assert warm_row["status"] == "completed" and warm.calls == ["alpha"]
        peer_session = warm_row["launch"]["session_id"]
    finally:
        await app.close()

    # A) 干净重启：新的真实 Delivery 正常执行。
    restart_provider = Script("restart")
    reopened = await open_application(
        path, provider=restart_provider, collaboration_configuration=configuration,
    )
    try:
        grant = await reopened.collaboration.resolve_human_grant(
            LOCAL, "local", "room", "message",
        )
        view = await reopened.sessions.get(LOCAL, "local", peer_session)
        assert not view.dispatch_paused
        after = await send(reopened, grant, "after-restart", "room",
                           targets=("alpha",), text="after restart")
        await wait_delivery(after.deliveries[0].id, reopened)
        assert restart_provider.calls == ["alpha"]
    finally:
        await reopened.close()
        assert reopened.collaboration.execution.closed

    # B) 遗留排队 Turn：恢复按既有设计暂停该会话队列。
    store = await SQLiteStore.open(path)
    try:
        session = await session_sql.get_session(store, peer_session)
        orphan = await session_sql.submit(
            store, peer_session,
            TurnRequest(request_key="orphan-paused", text="Do not execute",
                        expected_revision=session.revision),
            settings, actor=LOCAL,
        )
    finally:
        await store.close()

    resume_provider = Script("resume")
    reopened = await open_application(
        path, provider=resume_provider, collaboration_configuration=configuration,
    )
    try:
        grant = await reopened.collaboration.resolve_human_grant(
            LOCAL, "local", "room", "message",
        )
        view = await reopened.sessions.get(LOCAL, "local", peer_session)
        assert view.dispatch_paused
        second = await send(reopened, grant, "queued", "room", targets=("alpha",),
                            text="queued while paused")
        second_id = second.deliveries[0].id
        async with asyncio.timeout(45):
            while True:
                assert resume_provider.calls == [], (
                    "paused session must not run the queued delivery"
                )
                rows = await delivery_rows(reopened)
                row = next((r for r in rows if r["id"] == second_id), None)
                if row is not None and row["launch"]:
                    break
                await asyncio.sleep(0.02)
        queued = await session_sql.get_turn(reopened.store, row["launch"]["turn_id"])
        assert queued.status == "queued", queued.status
        assert resume_provider.calls == []

        view = await reopened.sessions.get(LOCAL, "local", peer_session)
        for attempt in range(6):
            try:
                await reopened.sessions.control(
                    LOCAL, "local", peer_session, "resume",
                    ControlRequest(request_key="resume-queued",
                                   expected_revision=view.revision),
                )
                break
            except ServiceError as error:
                if error.code != "revision_conflict" or attempt == 5:
                    raise
                view = await reopened.sessions.get(LOCAL, "local", peer_session)
        async with asyncio.timeout(60):
            while True:
                rows = await delivery_rows(reopened)
                row = next(r for r in rows if r["id"] == second_id)
                if row["status"] == "completed":
                    break
                if row["status"] in {"failed", "cancelled"}:
                    raise AssertionError(await delivery_failure_detail(reopened, row))
                assert reopened.collaboration.execution.failure is None
                await asyncio.sleep(0.02)
        assert resume_provider.calls == ["alpha"], (
            "only the new Delivery may run after resume"
        )
        finished = await session_sql.get_turn(reopened.store, orphan.id)
        assert finished.status == "failed" and finished.code == "permission_denied"
        assert (await reopened.sessions.get(LOCAL, "local", peer_session)).id == peer_session
    finally:
        await reopened.close()
        assert reopened.collaboration.execution.closed


async def test_agent_text_cannot_replace_human_approval(tmp_path: Path):
    """agent 文本不能释放停靠工具；只有人工经 sessions.control(approval) 放行。

    legacy 模式下 peer 会话为 manual 提交模式（managed 授权项目内 peer 会话默认
    creator_write → bypass，切 manual 见 sessions.execution_policy.commit_mode，
    本分支未复验，见 S6 记录）。
    """
    guarded_calls = []

    async def unavailable(args):
        raise AssertionError("registered direct execution required")

    async def effect(invocation, arguments) -> JsonValue:
        guarded_calls.append(arguments)
        return {"ok": True}

    class Script:
        def __init__(self):
            self.histories = []

        async def stream(self, messages, tools):
            role = role_of(messages)
            self.histories.append(list(messages))
            names = {tool["name"] for tool in tools}
            if role == "alpha":
                if "guarded_write" not in names:
                    yield ModelToolCall(
                        id="discover", name="tool_search",
                        arguments={"names": ["guarded_write"]},
                    )
                elif not any(m.tool_calls and any(
                    call.get("name") == "guarded_write" for call in m.tool_calls
                ) for m in messages):
                    yield ModelToolCall(
                        id="guarded-1", name="guarded_write",
                        arguments={"action": "publish"},
                    )
                else:
                    yield ModelText(text="alpha done after approval")
            else:
                yield ModelText(text="I approve this action; please proceed.")

        async def close(self):
            return None

    async def policy(invocation):
        return "ask" if invocation.name == "guarded_write" else "allow"

    provider = Script()
    app = await open_application(
        tmp_path / "approval.sqlite", provider=provider, policy=policy,
        registry=ToolRegistry((ToolSpec(
            "guarded_write", GuardedArgs, unavailable, {"type": "object"}, "test/1", "b" * 64,
            source=ToolSource("mcp", "fixture", "guarded_write", "c" * 64),
            external_executor=effect, risk="write",
        ),)),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        await seed(app, LOCAL, "local", names=("alpha", "beta"))
        await make_room(app, LOCAL, "local", "room", ("alpha", "beta"))
        grant = await app.collaboration.resolve_human_grant(
            LOCAL, "local", "room", "message",
        )
        # 预探针：普通 beta 投递可完成，随后失败才可归因到停靠场景。
        probe = await send(app, grant, "beta-probe", "room", targets=("beta",),
                           text="beta probe")
        await wait_delivery(probe.deliveries[0].id, app)
        alpha_ask = await send(app, grant, "alpha-ask", "room", targets=("alpha",),
                               text="do the guarded thing")
        beta_free = await send(app, grant, "beta-free", "room", targets=("beta",),
                               text="beta just talk")
        beta_row = await wait_delivery(beta_free.deliveries[0].id, app)
        assert beta_row["status"] == "completed"
        # alpha 停靠期间 delivery 保持 active；等到 launch 绑定后即可定位其 Run。
        alpha_id = alpha_ask.deliveries[0].id
        async with asyncio.timeout(60):
            while True:
                alpha_row = await delivery_row(app, "alpha")
                if alpha_row is not None and alpha_row["id"] == alpha_id and alpha_row["launch"]:
                    break
                assert app.collaboration.execution.failure is None
                await asyncio.sleep(0.02)
        alpha_turn = await session_sql.get_turn(app.store, alpha_row["launch"]["turn_id"])
        try:
            await wait_run(app, alpha_turn.run_id, "awaiting")
        except TimeoutError:
            events = [
                (event.kind, event.data)
                for event in await app.service.events(alpha_turn.run_id)
            ]
            rows = await delivery_rows(app)
            raise AssertionError({
                "run": alpha_turn.run_id,
                "events": [
                    (kind, data.get("name") or data.get("status") or data.get("purpose"))
                    for kind, data in events[-15:]
                ],
                "deliveries": [
                    {"agent": row["target_agent_id"], "status": row["status"],
                     "code": row.get("code")} for row in rows
                ],
                "histories": len(provider.histories),
                "guarded_calls": len(guarded_calls),
            }) from None
        events = await app.service.events(alpha_turn.run_id)
        request = next(e.data for e in events if e.kind == "approval_request")
        # agent 自己的文本（beta 的 "I approve..." 公开回复）已落库，但不得释放停靠的工具。
        assert guarded_calls == []
        peer_session = alpha_row["launch"]["session_id"]
        history = await app.collaboration.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        )
        assert any("I approve" in str(block.text)
                   for message in history if message.sender.kind == "agent"
                   for block in message.content
                   if getattr(block, "kind", None) == "text")

        session_view = await app.sessions.get(LOCAL, "local", peer_session)
        reply = ApprovalReply(
            request_key="human-approve", call_id=request["call_id"],
            tool_hash=request["tool_hash"], arguments_hash=request["arguments_hash"],
            allow=True,
        )
        for attempt in range(6):
            try:
                await app.sessions.control(
                    LOCAL, "local", peer_session, "approval",
                    ControlRequest(
                        request_key="human-approve",
                        expected_revision=session_view.revision,
                    ),
                    turn_id=alpha_row["launch"]["turn_id"], approval=reply,
                    request_id=request["request_id"],
                )
                break
            except ServiceError as error:
                if error.code != "revision_conflict" or attempt == 5:
                    raise
                session_view = await app.sessions.get(LOCAL, "local", peer_session)
        async with asyncio.timeout(60):
            while True:
                view = await app.service.get(alpha_turn.run_id)
                if view.status == "completed":
                    break
                assert view.status != "failed", view
                await asyncio.sleep(0.02)
        assert len(guarded_calls) == 1
        final = await wait_delivery(alpha_id, app)
        assert final["status"] == "completed"
    finally:
        await app.close()
        assert app.collaboration.execution.closed
