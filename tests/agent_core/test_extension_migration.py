import sqlite3

import pytest

from krim_agent.contracts import RunRequest, ServiceError
from krim_agent.storage.extension_models import EXTENSION_TABLE_NAMES
from krim_agent.storage.mcp_models import MCP_TABLE_NAMES
from krim_agent.storage.session_lifecycle_models import SESSION_LIFECYCLE_TABLE_NAMES
from krim_agent.storage.sqlite import SCHEMA_VERSION, SQLiteStore


def table_names(path):
    with sqlite3.connect(path) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def rows(path, name):
    with sqlite3.connect(path) as conn:
        return conn.execute(f'SELECT * FROM "{name}"').fetchall()


MCP_V12_TABLE_NAMES = {"mcp_connections", "session_mcp", "turn_mcp", "mcp_requests"}


def test_integrated_feature_metadata():
    assert MCP_TABLE_NAMES == MCP_V12_TABLE_NAMES
    assert SESSION_LIFECYCLE_TABLE_NAMES == {"session_lifecycle", "session_lifecycle_requests"}


# Historical sets are explicit and independent of the production subtraction ladder.
HISTORICAL_TABLES = {1: {"runs", "run_events"}}
for version, additions in (
    (2, {"dataset_revisions", "evaluations", "eval_items"}),
    (3, {"sessions", "turns", "session_controls"}),
    (4, {"work_sessions", "work_turns", "compactions", "tool_effects", "artifact_revisions"}),
    (5, {"capture_meta", "capture_policies", "observation_outbox"}),
    (6, {"park_checkpoints"}),
    (
        7,
        {
            "accounts",
            "access_keys",
            "account_workspaces",
            "workspace_profiles",
            "account_events",
            "account_meta",
        },
    ),
    (8, {"sandbox_environments", "sandbox_projects", "sandbox_operations"}),
    (9, {"sandbox_session_bindings"}),
    (10, {"sandbox_quota_state"}),
    (
        11,
        {
            "skills",
            "skill_versions",
            "memories",
            "memory_preferences",
            "session_extensions",
            "turn_extensions",
            "extension_requests",
        },
    ),
    (12, MCP_V12_TABLE_NAMES),
    (13, {"sandbox_turn_contracts"}),
    (14, {"session_lifecycle", "session_lifecycle_requests"}),
    (15, {"development_environments", "development_operations", "development_processes",
          "project_access_records"}),
    (16, {"development_previews", "development_preview_credentials"}),
    (17, {"session_sidebars"}),
    (18, {"session_plans", "session_plan_versions", "session_plan_steps",
          "session_plan_requests", "interaction_modes", "interaction_requests",
          "interaction_mutations", "context_requests", "session_goals", "goal_versions",
          "goal_requests", "goal_continuations", "session_media_artifacts"}),
    (19, {"project_memberships", "project_defaults", "session_execution_policies",
          "session_execution_policy_requests", "session_allow_rules"}),
):
    HISTORICAL_TABLES[version] = HISTORICAL_TABLES[version - 1] | additions

# schema20 增量：子代理树/驻留/消息/结果/通知、Team 任务板与请求预算。
SCHEMA20_ADDITIONS = frozenset(
    {
        "subagent_activations",
        "subagent_budget_charges",
        "subagent_budget_leases",
        "subagent_budgets",
        "subagent_child_runs",
        "subagent_history",
        "subagent_input_checkpoints",
        "subagent_members",
        "subagent_messages",
        "subagent_notifications",
        "subagent_results",
        "subagent_tasks",
        "subagent_team_task_deps",
        "subagent_team_task_evidence",
        "subagent_team_tasks",
        "subagent_trees",
    }
)

HISTORICAL_TABLES[20] = HISTORICAL_TABLES[19] | SCHEMA20_ADDITIONS

# schema21 增量：无新表（项目分组复用 schema19/20 既有表）。
HISTORICAL_TABLES[21] = HISTORICAL_TABLES[20]

# schema22 增量：账号模型网关当前文档、版本历史与更新请求台账。
SCHEMA22_ADDITIONS = frozenset(
    {
        "model_gateway_documents",
        "model_gateway_requests",
        "model_gateway_revisions",
    }
)

HISTORICAL_TABLES[22] = HISTORICAL_TABLES[21] | SCHEMA22_ADDITIONS

SCHEMA23_ADDITIONS = {
    "collab_agents", "collab_agent_versions", "collab_conversations", "collab_members",
    "collab_topics", "collab_grants", "collab_messages", "collab_message_revisions",
    "collab_deliveries", "collab_events", "collaboration_resource_owners",
    "collaboration_resource_requests", "collaboration_resource_locks",
    "collaboration_workspace_bindings", "collaboration_workspace_decisions",
    "collaboration_workspace_current", "channel_installations", "channel_mutations",
    "channel_endpoint_bindings", "channel_identities", "channel_identity_challenges",
    "channel_inbox", "channel_outbox", "channel_attempts", "channel_message_refs",
    "channel_rate_limits",
}
HISTORICAL_TABLES[23] = HISTORICAL_TABLES[22] | SCHEMA23_ADDITIONS
HISTORICAL_TABLES[24] = HISTORICAL_TABLES[23] | {"collaboration_resource_stop_proofs"}
HISTORICAL_TABLES[25] = HISTORICAL_TABLES[24] | {
    "collab_execution_threads", "collab_execution_segments", "collab_execution_deliveries",
    "collab_execution_publications",
}
HISTORICAL_TABLES[26] = HISTORICAL_TABLES[25] | {
    "project_execution_environments", "session_execution_environments",
}
HISTORICAL_TABLES[27] = HISTORICAL_TABLES[26] | {
    "collab_peer_workspace_selections", "collab_peer_workspace_preparations",
    "collab_peer_workspace_artifacts", "collab_peer_workspace_actions",
}
HISTORICAL_TABLES[28] = HISTORICAL_TABLES[27] | {
    "child_interaction_modes", "collab_execution_continuations",
}
HISTORICAL_TABLES[29] = HISTORICAL_TABLES[28] | {
    "session_origins", "collab_project_changes",
}
HISTORICAL_TABLES[30] = HISTORICAL_TABLES[29]
HISTORICAL_TABLES[31] = HISTORICAL_TABLES[30] | {
    "dependency_settings",
    "dependency_setting_requests",
    "dependency_preparations",
    "dependency_entrypoints",
}
HISTORICAL_TABLES[32] = HISTORICAL_TABLES[31]


def downgrade_to_version(path, version):
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        names = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for name in sorted(names - HISTORICAL_TABLES[version]):
            conn.execute(f'DROP TABLE "{name}"')
        if 11 <= version < 18:
            conn.execute("DROP INDEX IF EXISTS ix_memories_owner_scope_updated")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(memories)")}
            for column in ("authorization_turn_id", "memory_kind", "source_kind",
                           "project_id", "workspace_id"):
                if column in columns:
                    conn.execute(f'ALTER TABLE memories DROP COLUMN "{column}"')
        conn.execute(f"PRAGMA user_version={version}")


async def seed_run(path):
    store = await SQLiteStore.open(path)
    try:
        run, created = await store.begin(
            RunRequest(text="保留的运行", request_key="extension-migration"),
            {"source": "legacy"},
        )
        assert created is True
        return run
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_fresh_schema18_registers_all_feature_tables(tmp_path):
    database = tmp_path / "fresh.sqlite"
    store = await SQLiteStore.open(database)
    try:
        assert store.schema_version == SCHEMA_VERSION
        assert table_names(database) == HISTORICAL_TABLES[SCHEMA_VERSION]
        assert EXTENSION_TABLE_NAMES <= table_names(database)
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [11, 12, 13, 14, 15, 16])
async def test_feature_upgrade_preserves_data(tmp_path, version):
    database = tmp_path / f"feature-{version}.sqlite"
    run = await seed_run(database)
    before = rows(database, "runs")
    downgrade_to_version(database, version)
    assert table_names(database) == HISTORICAL_TABLES[version]
    store = await SQLiteStore.open(database)
    try:
        assert store.schema_version == SCHEMA_VERSION
        assert table_names(database) == HISTORICAL_TABLES[SCHEMA_VERSION]
        assert rows(database, "runs") == before
        assert (await store.snapshot(run.id)).request.text == "保留的运行"
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", range(1, SCHEMA_VERSION))
async def test_all_historical_versions_readonly_then_upgrade(tmp_path, version):
    database = tmp_path / f"historical-v{version}.sqlite"
    run = await seed_run(database)
    downgrade_to_version(database, version)
    expected = HISTORICAL_TABLES[version]
    assert table_names(database) == expected
    before_rows = {name: rows(database, name) for name in expected}
    with sqlite3.connect(database) as conn:
        before_schema = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"))
    before_bytes = database.read_bytes()

    reader = await SQLiteStore.open(database, readonly=True)
    try:
        assert reader.schema_version == version
        assert (await reader.snapshot(run.id)).request.text == "保留的运行"
        assert table_names(database) == expected
    finally:
        await reader.close()
    assert database.read_bytes() == before_bytes

    writer = await SQLiteStore.open(database)
    try:
        assert writer.schema_version == SCHEMA_VERSION
        assert table_names(database) == HISTORICAL_TABLES[SCHEMA_VERSION]
        assert (await writer.snapshot(run.id)).request.text == "保留的运行"
        for name in expected:
            assert rows(database, name) == before_rows[name]
        with sqlite3.connect(database) as conn:
            after_schema = dict(
                conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")
            )
        unchanged = expected - {"memories"}
        assert {name: after_schema[name] for name in unchanged} == {
            name: before_schema[name] for name in unchanged
        }
    finally:
        await writer.close()

    reader = await SQLiteStore.open(database, readonly=True)
    try:
        assert reader.schema_version == SCHEMA_VERSION
        assert (await reader.snapshot(run.id)).run.id == run.id
    finally:
        await reader.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version,table",
    [
        (11, "skills"),
        (12, "mcp_connections"),
        (13, "sandbox_turn_contracts"),
        (14, "session_lifecycle"),
        (15, "development_environments"),
        (16, "development_previews"),
        (17, "session_sidebars"),
    ],
)
@pytest.mark.parametrize("damage", ["missing", "extra"])
async def test_invalid_historical_table_set_is_rejected(tmp_path, version, table, damage):
    database = tmp_path / f"invalid-v{version}-{damage}.sqlite"
    await seed_run(database)
    downgrade_to_version(database, version)
    with sqlite3.connect(database) as conn:
        if damage == "missing":
            conn.execute(f'DROP TABLE "{table}"')
        else:
            conn.execute("CREATE TABLE extension_surprise(value TEXT)")
    before = database.read_bytes()
    with pytest.raises(ServiceError, match="database_invalid"):
        await SQLiteStore.open(database)
    assert database.read_bytes() == before
