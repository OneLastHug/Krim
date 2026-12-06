"""The received r10 schema25 opens readonly and upgrades without rewriting runs."""
from __future__ import annotations

import sqlite3

from sqlalchemy import func, select

from krim_agent.contracts import RunRequest
from krim_agent.storage.collaboration_execution_models import execution_continuations
from krim_agent.storage.execution_environment_models import EXECUTION_ENVIRONMENT_TABLES
from krim_agent.storage.interaction_models import CHILD_INTERACTION_TABLES
from krim_agent.storage.peer_workspace_models import PEER_WORKSPACE_TABLES
from krim_agent.storage.session_origins import ORIGIN_TABLES
from krim_agent.storage.sqlite import SCHEMA_VERSION, SQLiteStore


async def test_schema25_readonly_then_upgrade_preserves_run_and_starts_with_no_environment_bindings(
    tmp_path,
):
    path = tmp_path / "schema25.sqlite"
    store = await SQLiteStore.open(path)
    original, _ = await store.begin(
        RunRequest(text="preserve original input", request_key="r10"), {},
    )
    before = await store.snapshot(original.id)
    await store.close()
    # As in the existing migration fixtures, remove only the new tables to
    # reproduce the exact preceding schema, keeping real service-populated rows.
    with sqlite3.connect(path) as connection:
        for table in reversed((
            *EXECUTION_ENVIRONMENT_TABLES, *PEER_WORKSPACE_TABLES, *CHILD_INTERACTION_TABLES,
            execution_continuations,
            *ORIGIN_TABLES,
        )):
            connection.execute('DROP TABLE "' + table.name + '"')
        connection.execute("PRAGMA user_version=25")
    readonly = await SQLiteStore.open(path, readonly=True)
    try:
        assert readonly.schema_version == 25
        assert (await readonly.snapshot(original.id)).run == before.run
    finally:
        await readonly.close()
    upgraded = await SQLiteStore.open(path)
    try:
        assert upgraded.schema_version == SCHEMA_VERSION
        after = await upgraded.snapshot(original.id)
        assert after.run == before.run and after.request == before.request
        for table in EXECUTION_ENVIRONMENT_TABLES:
            async def count(conn, selected=table):
                return await conn.scalar(select(func.count()).select_from(selected))
            assert await upgraded.work_read(count) == 0
    finally:
        await upgraded.close()
