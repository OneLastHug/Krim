"""S6 迁移验收：schema22 非空库升级 27 —— 旧普通会话、子代理树/历史/检查点、
模型网关文档与两条真实合成凭据 revision（本地 AESGCM，无网络）全部保留；
重开幂等；run 事件不改建群公开消息；公开视图不泄露密钥或密文。

旧库由当前元数据剔除协作新增表构造（与既有 test_extension_migration、
test_model_gateway_api 的降级方式一致），但数据全部经真实服务产出。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

from sqlalchemy import select

from krim_agent.account_mcp.secrets import AuthenticatedSecretVault, MasterKeyring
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
from krim_agent.contracts import RunRequest
from krim_agent.model_gateway.service import ModelGatewayService
from krim_agent.providers.types import ModelText
from krim_agent.security import LOCAL
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.channel_models import CHANNEL_TABLE_NAMES
from krim_agent.storage.collaboration_execution_models import EXECUTION_TABLE_NAMES
from krim_agent.storage.collaboration_models import COLLABORATION_TABLE_NAMES
from krim_agent.storage.collaboration_resource_host_models import RESOURCE_HOST_TABLE_NAMES
from krim_agent.storage.collaboration_resource_models import COLLABORATION_RESOURCE_TABLE_NAMES
from krim_agent.storage.execution_environment_models import (
    EXECUTION_ENVIRONMENT_TABLE_NAMES,
)
from krim_agent.storage.interaction_models import CHILD_INTERACTION_TABLE_NAMES
from krim_agent.storage.models import runs, sessions
from krim_agent.storage.sqlite import SCHEMA_VERSION, SQLiteStore
from krim_agent.subagents import (
    AcceptSpawn,
    CommitInput,
    ReserveAgent,
    SendMessage,
    SettleResult,
    StartTask,
    TreeScope,
)
from krim_agent.subagents.configuration import SubagentsConfiguration

NEW_TABLE_NAMES = (
    COLLABORATION_TABLE_NAMES
    | COLLABORATION_RESOURCE_TABLE_NAMES
    | CHANNEL_TABLE_NAMES
    | RESOURCE_HOST_TABLE_NAMES
    | EXECUTION_TABLE_NAMES
    | EXECUTION_ENVIRONMENT_TABLE_NAMES
    | CHILD_INTERACTION_TABLE_NAMES
    | frozenset({
        "collab_peer_workspace_selections",
        "collab_peer_workspace_preparations",
        "collab_peer_workspace_artifacts",
        "collab_peer_workspace_actions",
    })
)
PRESERVED_TABLE_NAMES = (
    "sessions",
    "turns",
    "runs",
    "run_events",
    "subagent_trees",
    "subagent_members",
    "subagent_activations",
    "subagent_tasks",
    "subagent_child_runs",
    "subagent_messages",
    "subagent_results",
    "subagent_notifications",
    "subagent_input_checkpoints",
    "subagent_history",
    "park_checkpoints",
    "model_gateway_documents",
    "model_gateway_revisions",
    "model_gateway_requests",
)
# 合成凭据：固定明显测试主密钥与两个网关密钥；AESGCM 本地加密，全程无网络。
MASTER_KEY = b"0" * 32
OLD_KEY = "sk-s6-migration-old-secret"
NEW_KEY = "sk-s6-migration-new-secret"


def vault() -> AuthenticatedSecretVault:
    return AuthenticatedSecretVault(MasterKeyring.create(MASTER_KEY))


def dump(path: Path, names: tuple[str, ...] | frozenset[str]) -> dict[str, list]:
    conn = sqlite3.connect(path)
    try:
        return {name: conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in names}
    finally:
        conn.close()


def table_names(path: Path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()


def downgrade_to_22(path: Path) -> None:
    """schema22 剔除 23–27 新增域；peer 四表单独列明，避免残留新表伪装旧库。"""
    conn = sqlite3.connect(path)
    try:
        for name in sorted(NEW_TABLE_NAMES):
            conn.execute(f'DROP TABLE "{name}"')
        conn.execute("PRAGMA user_version=22")
        conn.commit()
    finally:
        conn.close()


def gateway_document(request_key: str, expected_revision: int, api_key: str) -> dict:
    return {
        "expected_revision": expected_revision,
        "request_key": request_key,
        "gateways": [
            {
                "gateway_id": "custom",
                "name": "Custom",
                "base_url": "https://gateway.example/v1",
                "wire_api": "responses",
                "api_key": api_key,
                "models": [
                    {
                        "id": "custom-model",
                        "display_name": "Custom Model",
                        "reasoning_levels": {"deep": {"effort": "high"}},
                    }
                ],
            }
        ],
        "default_selection": {
            "gateway_id": "custom",
            "model_id": "custom-model",
            "reasoning_level": "deep",
        },
    }


class PlainScript:
    """旧普通会话轮次用 scripted provider 真实跑完，不外呼网络。"""

    async def stream(self, messages, tools) -> AsyncIterator[ModelText]:
        yield ModelText(text="旧会话回复")

    async def close(self):
        pass


async def populate(path: Path) -> dict[str, str]:
    """旧普通会话/turn/run/事件、子代理树、网关文档与凭据 revision 全走真实服务。"""
    app = await open_application(
        path, provider=PlainScript(),
        subagent_configuration=SubagentsConfiguration(enabled=True),
    )
    try:
        view = await app.sessions.create(
            LOCAL, "local", SessionCreate(request_key="legacy-plain", title="旧普通会话"),
        )
        session = await session_sql.get_session(app.store, view.id)
        turn = await session_sql.submit(
            app.store, view.id,
            TurnRequest(
                request_key="legacy-turn", text="存量轮次",
                expected_revision=session.revision,
            ),
            app.settings, actor=LOCAL,
        )
        finished = await app.sessions.wait(LOCAL, "local", view.id, turn.id)
        assert finished.status == "completed", finished
        run, _ = await app.store.begin(
            RunRequest(text="存量运行", request_key="legacy-run"), {"v": 1},
        )
        sub = app.subagents.repository
        tree = await sub.ensure_tree(TreeScope(
            session_id=view.id, workspace_id="local", owner_id="local", request_key="tree-1",
        ))
        reserved = await sub.reserve_agent(ReserveAgent(
            tree_id=tree["tree_id"], path="lead", role="root", provider="local-sdk",
            profile="lead", provider_version="prov-1", profile_version="prof-1",
            request_key="root-key",
        ))
        root_id = reserved["agent"]["agent_id"]
        await sub.accept_spawn(AcceptSpawn(
            agent_id=root_id, activation_id=reserved["activation"]["activation_id"],
            input={"text": "协调"},
        ))
        child = await sub.reserve_agent(ReserveAgent(
            tree_id=tree["tree_id"], parent_id=root_id, path="lead/worker",
            provider="local-sdk", profile="worker", provider_version="prov-1",
            profile_version="prof-1", request_key="spawn-a",
        ))
        child_id = child["agent"]["agent_id"]
        child_spawn = await sub.accept_spawn(AcceptSpawn(
            agent_id=child_id, activation_id=child["activation"]["activation_id"],
            input={"text": "任务"},
        ))
        started = await sub.start_task(StartTask(
            agent_id=child_id, task_id=child_spawn["task_id"],
            activation_id=child["activation"]["activation_id"],
            request=RunRequest(
                text="执行子任务", request_key=f"ac-child.{child_spawn['task_id']}.1",
                target="target-http",
            ),
            target={"k": 1},
        ))
        await sub.accept_message(SendMessage(
            tree_id=tree["tree_id"], target_id=child_id, sender_id=root_id,
            body={"text": "进度"}, send_key="note-1",
        ))
        await sub.commit_input(CommitInput(agent_id=child_id, payload={"step": 1}))
        await sub.settle_result(SettleResult(
            task_id=child_spawn["task_id"], stop_reason="completed",
            output={"answer": "done"},
        ))
        await sub.save_history(root_id, {"messages": [{"role": "user", "content": "协调"}]})
        gateway_service = ModelGatewayService(app.store, vault())
        await gateway_service.update("local", gateway_document("gateway-save", 0, OLD_KEY))
        await gateway_service.update("local", gateway_document("gateway-second", 1, NEW_KEY))
        # 升级前基线：两条 credential revision 均可由真实 vault 解析还原。
        old_before, _, old_revision = await gateway_service.resolve("local", None, 1)
        assert old_revision == 1
        assert old_before.api_key.get_secret_value() == OLD_KEY
        new_before, _, current_revision = await gateway_service.resolve("local", None, None)
        assert current_revision == 2
        assert new_before.api_key.get_secret_value() == NEW_KEY
        return {"session_id": view.id, "legacy_run_id": run.id, "child_run_id": started["run_id"]}
    finally:
        await app.close()


async def build_legacy22(path: Path) -> dict[str, str]:
    handles = await populate(path)
    downgrade_to_22(path)
    assert not (NEW_TABLE_NAMES & table_names(path))
    return handles


async def test_nonempty_schema22_upgrade_preserves_rows_and_collab_tables_stay_empty(
    tmp_path: Path,
):
    path = tmp_path / "legacy22.sqlite"
    handles = await build_legacy22(path)
    before = dump(path, PRESERVED_TABLE_NAMES)
    assert before["subagent_messages"] and before["subagent_results"]
    assert before["subagent_history"] and before["subagent_input_checkpoints"]
    assert len(before["model_gateway_revisions"]) == 2

    readonly = await SQLiteStore.open(path, readonly=True)
    try:
        assert readonly.schema_version == 22
        title = await readonly.work_read(
            lambda conn: conn.scalar(
                select(sessions.c.title).where(sessions.c.id == handles["session_id"])
            )
        )
        assert title == "旧普通会话"
    finally:
        await readonly.close()

    upgraded = await SQLiteStore.open(path)
    try:
        assert upgraded.schema_version == SCHEMA_VERSION
        after = dump(path, PRESERVED_TABLE_NAMES)
        assert after == before
        assert NEW_TABLE_NAMES <= table_names(path)
        for name in sorted(NEW_TABLE_NAMES):
            conn = sqlite3.connect(path)
            try:
                count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            finally:
                conn.close()
            assert count == 0, name
        snapshot = await upgraded.snapshot(handles["legacy_run_id"])
        assert snapshot.run.status == "queued"
        assert snapshot.run.request_key == "legacy-run"
        # 升级后：revision 行逐字节保留（after == before），旧/当前两条
        # credential revision 都能用同一 vault 解析还原原密钥。
        vaulted = ModelGatewayService(upgraded, vault())
        old_after, selection, revision = await vaulted.resolve("local", None, 1)
        assert (revision, selection.model_id) == (1, "custom-model")
        assert old_after.api_key.get_secret_value() == OLD_KEY
        new_after, _, revision = await vaulted.resolve("local", None, None)
        assert revision == 2
        assert new_after.api_key.get_secret_value() == NEW_KEY
    finally:
        await upgraded.close()


async def test_repeated_open_after_upgrade_is_idempotent(tmp_path: Path):
    path = tmp_path / "idempotent.sqlite"
    await build_legacy22(path)
    before = dump(path, PRESERVED_TABLE_NAMES)
    for _ in range(2):
        store = await SQLiteStore.open(path)
        try:
            assert store.schema_version == SCHEMA_VERSION
        finally:
            await store.close()
        assert dump(path, PRESERVED_TABLE_NAMES) == before
    conn = sqlite3.connect(path)
    try:
        revisions = conn.execute("SELECT COUNT(*) FROM model_gateway_revisions").fetchone()[0]
        histories = conn.execute("SELECT COUNT(*) FROM subagent_history").fetchone()[0]
        events = conn.execute("SELECT COUNT(*) FROM run_events").fetchone()[0]
    finally:
        conn.close()
    assert (revisions, histories) == (2, 1)
    assert events == len(before["run_events"])


async def test_upgraded_database_serves_real_application_without_resurrecting_history(
    tmp_path: Path,
):
    path = tmp_path / "serve.sqlite"
    handles = await build_legacy22(path)
    before = dump(path, PRESERVED_TABLE_NAMES)
    legacy_events = {(row[3], row[2]) for row in before["run_events"]}

    app = await open_application(
        path, collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        assert app.store.schema_version == SCHEMA_VERSION
        session = await app.sessions.get(LOCAL, "local", handles["session_id"])
        # 旧普通轮次已完成，重启后无排队 turn，按文档语义本会话不暂停。
        assert session.status == "open" and session.dispatch_paused is False

        async def event_rows(conn):
            rows = (
                await conn.exec_driver_sql(
                    "SELECT kind, event_id FROM run_events ORDER BY run_id, seq"
                )
            ).fetchall()
            return [(row[0], row[1]) for row in rows]

        current_events = await app.store.work_read(event_rows)
        new_events = set(current_events) - legacy_events
        # 恢复只为两个非终态 run（存量独立 run 与子代理 run）各补一条 terminal
        # 事件；旧普通轮次已完成，保持原事件不动。
        assert len(current_events) == len(before["run_events"]) + 2
        assert {kind for kind, _ in new_events} == {"terminal"}
        async def run_rows(conn):
            return (await conn.execute(select(runs.c.status))).fetchall()

        rows = await app.store.work_read(run_rows)
        assert {status for (status,) in rows} == {"completed", "interrupted"}

        # run 事件没有被重建为群公开消息/投递/频道内容。
        for name in sorted(
            COLLABORATION_TABLE_NAMES | CHANNEL_TABLE_NAMES | EXECUTION_TABLE_NAMES
            | RESOURCE_HOST_TABLE_NAMES
        ):
            async def count_rows(conn, name=name):
                return (
                    await conn.exec_driver_sql(f'SELECT COUNT(*) FROM "{name}"')
                ).scalar_one()

            count = await app.store.work_read(count_rows)
            assert count == 0, name

        # 升级库上真实协作可用：建 agent/群并收一条无 @ 背景消息。
        c = app.collaboration
        await c.agents.create(
            LOCAL, "local", AgentConfiguration(name="alpha", role_prompt="Role alpha"),
            agent_id="alpha",
        )
        await c.conversations.create(
            LOCAL, "local", ConversationCreate(
                title="Upgraded", participants=(ParticipantRef(kind="agent", id="alpha"),),
            ),
            conversation_id="room",
        )
        grant = await c.resolve_human_grant(LOCAL, "local", "room", "message")
        accepted = await c.messages.accept(
            MessageRequest(
                request_key="background", conversation_id="room",
                content=(TextBlock(text="背景无 @"),), audience=AudienceRequest(),
            ),
            sender=grant.requester, origin=MessageOrigin(source="krim"), grant=grant,
        )
        assert accepted.deliveries == ()
        await asyncio.sleep(0.2)
        history = await c.messages.messages(
            grant, conversation_id="room", after_seq=0, through_seq=100,
        )
        assert len(history) == 1 and history[0].sender.kind == "human"

        # 旧子代理与网关数据仍逐字节一致。
        after = dump(path, PRESERVED_TABLE_NAMES)
        preserved = ("subagent_", "model_gateway_")
        assert {
            name: rows for name, rows in after.items() if name.startswith(preserved)
        } == {
            name: rows for name, rows in before.items() if name.startswith(preserved)
        }
        # 公开视图只含 api_key_set 状态：两条合成密钥与两份密文都不出现。
        view = await app.model_gateways.get("local")
        assert view.revision == 2 and view.gateways[0].api_key_set is True
        rendered = json.dumps(view.model_dump(mode="json"))
        assert OLD_KEY not in rendered and NEW_KEY not in rendered
        for row in after["model_gateway_revisions"]:
            ciphertext = json.loads(row[3])["gateways"]["custom"]["ciphertext"]
            assert ciphertext not in rendered
        # 三条：root/child 各自 accept_spawn 首条任务消息 + 手工 note-1。
        assert len(after["subagent_messages"]) == 3
    finally:
        await app.close()
