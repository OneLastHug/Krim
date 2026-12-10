"""Schema 27 records remain intact across the additive child-mode migration."""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import func, select

from krim_agent.contracts import RunRequest, ServiceError
from krim_agent.storage.collaboration_execution_models import execution_continuations
from krim_agent.storage.interaction_models import child_interaction_modes
from krim_agent.storage.session_origins import ORIGIN_TABLES
from krim_agent.storage.sqlite import SCHEMA_VERSION, SQLiteStore


async def test_schema27_readonly_upgrade_and_reopen_preserve_frozen_run(tmp_path):
    path = tmp_path / "schema27.sqlite"
    store = await SQLiteStore.open(path)
    run, _ = await store.begin(RunRequest(text="keep input", request_key="frozen"), {})
    original = await store.snapshot(run.id)
    await store.close()
    with sqlite3.connect(path) as conn:
        for table in ORIGIN_TABLES:
            conn.execute('DROP TABLE "' + table.name + '"')
        conn.execute("DROP TABLE child_interaction_modes")
        conn.execute('DROP TABLE "' + execution_continuations.name + '"')
        conn.execute("PRAGMA user_version=27")
    readonly = await SQLiteStore.open(path, readonly=True)
    try:
        assert readonly.schema_version == 27
        assert (await readonly.snapshot(run.id)).request == original.request
    finally:
        await readonly.close()
    for _ in range(2):
        current = await SQLiteStore.open(path)
        try:
            assert current.schema_version == SCHEMA_VERSION
            actual = await current.snapshot(run.id)
            assert actual.request == original.request and actual.run == original.run

            async def count(conn):
                return await conn.scalar(select(func.count()).select_from(child_interaction_modes))

            assert await current.work_read(count) == 0
        finally:
            await current.close()
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO child_interaction_modes VALUES (?, ?, ?, ?)",
                         ("forged-run", "plan", 1, 0.0))


async def test_schema28_rejects_malformed_child_mode_table(tmp_path):
    path = tmp_path / "malformed.sqlite"
    store = await SQLiteStore.open(path)
    await store.close()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE child_interaction_modes")
        conn.execute("CREATE TABLE child_interaction_modes (run_id TEXT PRIMARY KEY, mode TEXT)")
    with pytest.raises(ServiceError, match="database_invalid"):
        await SQLiteStore.open(path)
