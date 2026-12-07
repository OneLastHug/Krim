"""Current collaboration tables coexist with genuine schema22 and older data."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import create_async_engine

from krim_agent.contracts import ServiceError
from krim_agent.storage.channel_models import CHANNEL_TABLE_NAMES
from krim_agent.storage.collaboration_execution_models import EXECUTION_TABLE_NAMES
from krim_agent.storage.collaboration_models import COLLABORATION_TABLE_NAMES
from krim_agent.storage.collaboration_resource_host_models import RESOURCE_HOST_TABLE_NAMES
from krim_agent.storage.collaboration_resource_models import COLLABORATION_RESOURCE_TABLE_NAMES
from krim_agent.storage.execution_environment_models import (
    EXECUTION_ENVIRONMENT_TABLE_NAMES,
)
from krim_agent.storage.interaction_models import CHILD_INTERACTION_TABLE_NAMES
from krim_agent.storage.models import metadata, sessions
from krim_agent.storage.observation_outbox import create_schema
from krim_agent.storage.peer_workspace_models import PEER_WORKSPACE_TABLE_NAMES
from krim_agent.storage.session_origins import ORIGIN_TABLE_NAMES
from krim_agent.storage.sqlite import APPLICATION_ID, SCHEMA_VERSION, SQLiteStore

NEW_TABLES = (
    COLLABORATION_TABLE_NAMES | COLLABORATION_RESOURCE_TABLE_NAMES | CHANNEL_TABLE_NAMES
    | RESOURCE_HOST_TABLE_NAMES | EXECUTION_TABLE_NAMES
    | EXECUTION_ENVIRONMENT_TABLE_NAMES
    | PEER_WORKSPACE_TABLE_NAMES | CHILD_INTERACTION_TABLE_NAMES | ORIGIN_TABLE_NAMES
)


async def legacy22(path: Path) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///" + str(path))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: metadata.create_all(
                sync, tables=[table for name, table in metadata.tables.items()
                              if name not in NEW_TABLES],
            ))
            await create_schema(conn)
            await conn.execute(insert(sessions).values(
                id="legacy-session", workspace_id="local", owner_id="local", create_key="legacy",
                request_hash="a" * 64, title="Preserved", target_key="target-http",
                target={"legacy": True}, context_policy={}, revision=0, status="open",
                dispatch_paused=False, created_at=1.0, closed_at=None,
            ))
            await conn.exec_driver_sql(f"PRAGMA application_id={APPLICATION_ID}")
            await conn.exec_driver_sql("PRAGMA user_version=22")
    finally:
        await engine.dispose()


async def table_names(store: SQLiteStore) -> set[str]:
    async def read(conn):
        return set((await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )).scalars())
    return await store.work_read(read)


async def test_readonly22_then_upgrade_preserves_rows_and_reopens_current_schema(tmp_path: Path):
    path = tmp_path / "legacy22.sqlite"
    await legacy22(path)
    readonly = await SQLiteStore.open(path, readonly=True)
    try:
        assert readonly.schema_version == 22
        assert not (NEW_TABLES & await table_names(readonly))
    finally:
        await readonly.close()
    upgraded = await SQLiteStore.open(path)
    try:
        assert upgraded.schema_version == SCHEMA_VERSION
        assert NEW_TABLES <= await table_names(upgraded)
        row = await upgraded.work_read(lambda conn: conn.scalar(
            select(sessions.c.title).where(sessions.c.id == "legacy-session")
        ))
        assert row == "Preserved"
    finally:
        await upgraded.close()
    reopened = await SQLiteStore.open(path)
    try:
        assert reopened.schema_version == SCHEMA_VERSION
    finally:
        await reopened.close()


@pytest.mark.parametrize("version", [23, 24])
async def test_schema23_24_readonly_and_upgrade_keep_original_runs(tmp_path: Path, version: int):
    import sqlite3

    from krim_agent.contracts import RunRequest

    path = tmp_path / "legacy23.sqlite"
    store = await SQLiteStore.open(path)
    run, _ = await store.begin(RunRequest(text="preserve", request_key="legacy23"), {})
    await store.close()
    with sqlite3.connect(path) as conn:
        for name in sorted(EXECUTION_TABLE_NAMES | EXECUTION_ENVIRONMENT_TABLE_NAMES
                           | PEER_WORKSPACE_TABLE_NAMES | CHILD_INTERACTION_TABLE_NAMES
                           | ORIGIN_TABLE_NAMES):
            conn.execute(f'DROP TABLE "{name}"')
        if version == 23:
            conn.execute("DROP TABLE collaboration_resource_stop_proofs")
        conn.execute(f"PRAGMA user_version={version}")
    readonly = await SQLiteStore.open(path, readonly=True)
    try:
        assert readonly.schema_version == version
        assert not (EXECUTION_TABLE_NAMES & await table_names(readonly))
        assert not (EXECUTION_ENVIRONMENT_TABLE_NAMES & await table_names(readonly))
        if version == 23:
            assert not (RESOURCE_HOST_TABLE_NAMES & await table_names(readonly))
        assert (await readonly.snapshot(run.id)).request.text == "preserve"
    finally:
        await readonly.close()
    upgraded = await SQLiteStore.open(path)
    try:
        assert upgraded.schema_version == SCHEMA_VERSION
        assert RESOURCE_HOST_TABLE_NAMES <= await table_names(upgraded)
        assert (await upgraded.snapshot(run.id)).request.text == "preserve"
    finally:
        await upgraded.close()


async def test_integer_primary_key_queue_is_valid_after_fresh_database_reopen(tmp_path: Path):
    path = tmp_path / "fresh.sqlite"
    store = await SQLiteStore.open(path)
    await store.close()
    reopened = await SQLiteStore.open(path)
    try:
        assert "collaboration_resource_requests" in await table_names(reopened)
    finally:
        await reopened.close()


async def test_missing_unique_constraint_still_rejects_database(tmp_path: Path):
    path = tmp_path / "damaged.sqlite"
    store = await SQLiteStore.open(path)
    await store.close()
    engine = create_async_engine("sqlite+aiosqlite:///" + str(path))
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE collaboration_resource_requests")
            await conn.exec_driver_sql("""CREATE TABLE collaboration_resource_requests (
                ticket INTEGER NOT NULL PRIMARY KEY,
                id VARCHAR(128) NOT NULL,
                owner_run_id VARCHAR(128) NOT NULL REFERENCES runs(id),
                request_key VARCHAR(128) NOT NULL, request_hash VARCHAR(64) NOT NULL,
                claim JSON NOT NULL, checks JSON NOT NULL, status VARCHAR(16) NOT NULL,
                lease_epoch INTEGER NOT NULL, expires_at FLOAT, wait_expires_at FLOAT,
                job_id VARCHAR(128), created_at FLOAT NOT NULL, updated_at FLOAT NOT NULL
            )""")
    finally:
        await engine.dispose()
    with pytest.raises(ServiceError, match="database_invalid"):
        await SQLiteStore.open(path)


async def test_notice_protocol_upgrade_preserves_data_and_blocks_old_program(tmp_path, monkeypatch):
    import sqlite3

    from krim_agent.storage import sqlite as storage

    path = tmp_path / "version29.sqlite"
    await legacy22(path)
    store = await SQLiteStore.open(path)
    await store.close()
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=29")
        before = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    upgraded = await SQLiteStore.open(path)
    assert upgraded.schema_version == 30
    assert await upgraded.work_read(lambda conn: conn.scalar(select(sessions.c.title).where(
        sessions.c.id == "legacy-session",
    ))) == "Preserved"
    await upgraded.close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 30
        after = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        assert after == before
    monkeypatch.setattr(storage, "SCHEMA_VERSION", 29)
    with pytest.raises(ServiceError, match="database_invalid"):
        await SQLiteStore.open(path)
