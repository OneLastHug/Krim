"""Storage diagnostics identify code paths without disclosing persisted values."""

import asyncio
import logging
import sqlite3

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.contracts import RunRequest, ServiceError
from krim_agent.storage.preview import SQLitePreviewStore
from krim_agent.storage.sqlite import SQLiteStore, _log_write_failure


async def test_preview_read_cancellation_keeps_store_lock_until_connection_cleanup(
    tmp_path, monkeypatch,
):
    store = await SQLiteStore.open(tmp_path / "cancelled-preview-read.sqlite")
    preview = SQLitePreviewStore(store)
    run, _ = await store.begin(RunRequest(text="cancellation test", request_key="read-test"), {})
    entered, read_release = asyncio.Event(), asyncio.Event()
    closing, close_release = asyncio.Event(), asyncio.Event()
    closed = asyncio.Event()
    write_entered = asyncio.Event()
    original_close = AsyncConnection.close
    reader_connection = None
    read_calls = 0
    tasks = []

    async def record(connection, _preview_id):
        nonlocal reader_connection, read_calls
        reader_connection = connection
        read_calls += 1
        await connection.exec_driver_sql("SELECT COUNT(*) FROM runs")
        entered.set()
        await read_release.wait()
        return None

    async def delayed_close(connection):
        if connection is reader_connection:
            closing.set()
            await close_release.wait()
        await original_close(connection)
        if connection is reader_connection:
            closed.set()

    async def write(connection):
        write_entered.set()
        await connection.exec_driver_sql(
            "UPDATE runs SET stop_requested=1 WHERE id=?", (run.id,),
        )
        return True

    monkeypatch.setattr(preview, "record", record)
    monkeypatch.setattr(AsyncConnection, "close", delayed_close)
    reader = asyncio.create_task(preview.records.get("preview-test"))
    tasks.append(reader)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        reader.cancel()
        read_release.set()
        await asyncio.wait_for(closing.wait(), 3)
        reader.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not reader.done()
        assert store.lock.locked()
        writer = asyncio.create_task(store._write(write))
        tasks.append(writer)
        for _ in range(5):
            await asyncio.sleep(0)
        assert not write_entered.is_set()
        close_release.set()
        with pytest.raises(asyncio.CancelledError):
            await reader
        assert await asyncio.wait_for(writer, 3) is True
        assert store.healthy and read_calls == 1
    finally:
        read_release.set()
        close_release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        if closing.is_set():
            await asyncio.wait_for(closed.wait(), 3)
        await store.close()


async def test_write_failure_logs_types_without_sql_or_parameter_values(tmp_path, caplog):
    store = await SQLiteStore.open(tmp_path / "private-errors.sqlite")
    marker = "private-parameter-never-log"

    async def fail(_connection):
        try:
            raise ValueError(marker)
        except ValueError as error:
            raise RuntimeError("INSERT INTO private_values: " + marker) from error

    try:
        with caplog.at_level(logging.ERROR, logger="krim_agent.storage.sqlite"):
            with pytest.raises(ServiceError, match="storage_unavailable"):
                await store._write(fail)
        assert store.healthy is False
        assert "RuntimeError" in caplog.text and "ValueError" in caplog.text
        assert "frames=" in caplog.text
        assert "stage=operation" in caplog.text
        assert marker not in caplog.text
        assert "INSERT INTO" not in caplog.text
    finally:
        await store.close()


def test_sqlite_error_codes_are_logged_without_the_database_error_payload(caplog):
    marker = "private-database-parameters"
    error = sqlite3.OperationalError("UPDATE private_values " + marker)
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    error.sqlite_errorname = "SQLITE_BUSY"
    with caplog.at_level(logging.ERROR, logger="krim_agent.storage.sqlite"):
        _log_write_failure(error, stage="begin")
    assert "stage=begin" in caplog.text and "SQLITE_BUSY" in caplog.text
    assert marker not in caplog.text and "UPDATE private_values" not in caplog.text


async def test_domain_rejection_does_not_poison_storage_or_log_payload(tmp_path, caplog):
    store = await SQLiteStore.open(tmp_path / "domain-rejection.sqlite")

    async def reject(_connection):
        raise ServiceError("invalid_input")

    try:
        with caplog.at_level(logging.ERROR, logger="krim_agent.storage.sqlite"):
            with pytest.raises(ServiceError, match="invalid_input"):
                await store._write(reject)
        assert store.healthy is True
        assert "Storage write failed" not in caplog.text
    finally:
        await store.close()


async def test_unconfirmed_write_logs_sanitized_cause_and_remains_fail_closed(tmp_path, caplog):
    store = await SQLiteStore.open(tmp_path / "unconfirmed.sqlite")
    marker = "private-confirmation-value"

    async def fail(_connection):
        try:
            raise ValueError(marker)
        except ValueError:
            raise ServiceError("storage_unavailable") from None

    async def unconfirmed():
        return None

    try:
        with caplog.at_level(logging.ERROR, logger="krim_agent.storage.sqlite"):
            with pytest.raises(ServiceError, match="storage_unavailable"):
                await store._eval_write(fail, unconfirmed)
        assert store.healthy is False
        assert "ServiceError" in caplog.text and "ValueError" in caplog.text
        assert marker not in caplog.text
    finally:
        await store.close()
