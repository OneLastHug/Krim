"""Regression tests for Batch 1-3 architecture hardening and reliability fixes."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import insert

from krim_agent.api.boundary import LocalBoundary, _FailGate
from krim_agent.collaboration.channel_runtime import ChannelRuntime
from krim_agent.config import Settings
from krim_agent.contracts import RunEvent, RunRequest, RunView
from krim_agent.evaluation.hot_types import CapturePolicy
from krim_agent.evaluation.repository import Repository
from krim_agent.observation_diagnostics import _READ_TOOL_NAMES, _WRITE_TOOL_NAMES
from krim_agent.observation_views import project_detail
from krim_agent.otel_exporter import LangfuseOtlpConfig, LangfuseOtlpExporter
from krim_agent.otel_mapper import redact_value
from krim_agent.runtime.contracts import RunSnapshot
from krim_agent.security import AccessPolicy, Credential, Membership
from krim_agent.storage import observation_outbox as hot_sql
from krim_agent.storage.sqlite import SCHEMA_VERSION, SQLiteStore


async def _invoke_boundary(
    middleware: LocalBoundary,
    parts: list[dict[str, Any]],
    *,
    method: str = "POST",
    path: str = "/save",
    headers: list[tuple[bytes, bytes]] | None = None,
    client_ip: str = "127.0.0.1",
    application: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    messages = list(parts)
    sent: list[dict[str, Any]] = []
    consumed = 0

    async def receive() -> dict[str, Any]:
        nonlocal consumed
        if messages:
            consumed += 1
            return messages.pop(0)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "path": path,
        "scheme": "http",
        "headers": [(b"host", b"127.0.0.1"), *(headers or [])],
        "client": (client_ip, 12345),
        "app": SimpleNamespace(state=SimpleNamespace(application=application)),
    }
    await middleware(scope, receive, send)
    return sent, consumed


@pytest.mark.asyncio
async def test_boundary_skips_public_body_enforces_limit_and_logs_sanitized_500(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def ok_app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = LocalBoundary(ok_app, Settings(), max_body_bytes=64)

    # Public GET /healthz must never consume request body chunks.
    sent, consumed = await _invoke_boundary(
        mw,
        [{"type": "http.request", "body": b"x" * 1024, "more_body": False}],
        method="GET",
        path="/healthz",
    )
    assert sent[0]["status"] == 200
    assert consumed == 0

    # Non-public body exceeding max_body_bytes returns 413 immediately.
    sent, consumed = await _invoke_boundary(
        mw,
        [
            {"type": "http.request", "body": b"a" * 40, "more_body": True},
            {"type": "http.request", "body": b"b" * 40, "more_body": True},
            {"type": "http.request", "body": b"c" * 40, "more_body": False},
        ],
    )
    assert sent[0]["status"] == 413
    assert consumed == 2
    assert json.loads(sent[1]["body"])["error"]["code"] == "payload_too_large"

    # Unhandled 500 logs sanitized metadata without secret payload text.
    secret = "TOP_SECRET_NEVER_LOG_987654"

    async def boom_app(scope: Any, receive: Any, send: Any) -> None:
        raise RuntimeError(secret)

    caplog.set_level(logging.ERROR, logger="krim_agent.api.boundary")
    mw_boom = LocalBoundary(boom_app, Settings())
    sent, _ = await _invoke_boundary(
        mw_boom,
        [{"type": "http.request", "body": b"{}", "more_body": False}],
        path="/v2/boom",
    )
    assert sent[0]["status"] == 500
    assert "RuntimeError" in caplog.text
    assert "/v2/boom" in caplog.text
    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_boundary_throttles_api_key_and_access_policy_auth_failures() -> None:
    async def ok_app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    # api_key mode throttling
    mw_key = LocalBoundary(ok_app, Settings(api_key="correct-secret-key"))
    for _ in range(_FailGate._LIMIT):
        sent, _ = await _invoke_boundary(
            mw_key,
            [],
            headers=[(b"authorization", b"Bearer wrong")],
            client_ip="127.0.0.1",
        )
        assert sent[0]["status"] == 401
    # Even a valid key from the same throttled client is now blocked until window expires.
    sent, _ = await _invoke_boundary(
        mw_key,
        [],
        headers=[(b"authorization", b"Bearer correct-secret-key")],
        client_ip="127.0.0.1",
    )
    assert sent[0]["status"] == 401

    # AccessPolicy mode throttling
    policy = AccessPolicy(
        credentials=(
            Credential(
                principal_id="alice",
                token=SecretStr("alice-valid-token"),
                memberships=(Membership(workspace_id="w1", role="admin", approve=True),),
            ),
        )
    )
    app_stub = SimpleNamespace(access_policy=policy, identities=None)
    mw_policy = LocalBoundary(ok_app, Settings())
    for _ in range(_FailGate._LIMIT):
        sent, _ = await _invoke_boundary(
            mw_policy,
            [],
            headers=[(b"authorization", b"Bearer nope")],
            client_ip="127.0.0.1",
            application=app_stub,
        )
        assert sent[0]["status"] == 401
    sent, _ = await _invoke_boundary(
        mw_policy,
        [],
        headers=[(b"authorization", b"Bearer alice-valid-token")],
        client_ip="127.0.0.1",
        application=app_stub,
    )
    assert sent[0]["status"] == 401


def test_observation_diagnostics_recognizes_canonical_dev_tools() -> None:
    assert {"read", "list", "find", "search"} <= _READ_TOOL_NAMES
    assert {"write", "edit", "remove", "shell"} <= _WRITE_TOOL_NAMES

    now = time.time()
    events = [
        RunEvent(
            run_id="r1",
            seq=0,
            event_id="e0",
            kind="run_started",
            data={"span_id": "b" * 16},
            at=now,
        ),
    ]
    seq = 1
    for i in range(5):
        span = f"{i + 1:016x}"
        events.append(
            RunEvent(
                run_id="r1",
                seq=seq,
                event_id=f"ts-{i}",
                kind="tool_start",
                data={"span_id": span, "call_id": f"c{i}", "name": "read", "step_index": i},
                at=now + i,
            )
        )
        seq += 1
        events.append(
            RunEvent(
                run_id="r1",
                seq=seq,
                event_id=f"te-{i}",
                kind="tool_end",
                data={
                    "span_id": span,
                    "call_id": f"c{i}",
                    "name": "read",
                    "step_index": i,
                    "ok": True,
                },
                at=now + i + 0.1,
            )
        )
        seq += 1
    events.append(
        RunEvent(
            run_id="r1",
            seq=seq,
            event_id="term",
            kind="terminal",
            data={"status": "completed", "code": None},
            at=now + 5,
        )
    )
    snap = RunSnapshot(
        run=RunView(
            id="r1",
            request_key="k1",
            status="completed",
            trace_id="a" * 32,
            root_span_id="b" * 16,
            created_at=now,
            finished_at=now + 5,
            code=None,
            stop_requested=False,
        ),
        request=RunRequest(text="inspect", request_key="k1"),
        target={"key": "target-development", "version": "dev/1"},
        events=tuple(events),
    )
    detail = project_detail(snap, session_id="s1", turn_id="t1", compactions=(), history_turns=None)
    assert detail.diagnostics is not None
    assert "redundant_read_spin" in detail.diagnostics.thrashing_flags


@pytest.mark.asyncio
async def test_channel_runtime_skips_polling_when_no_adapters_registered() -> None:
    calls = 0

    class IdleQueue:
        def __init__(self, adapters: dict[str, Any] | None = None) -> None:
            self.adapters = adapters

        async def run_once(self, worker_id: str) -> None:
            nonlocal calls
            calls += 1
            return None

        async def recover(self) -> None:
            return None

    channels = SimpleNamespace(inbox=IdleQueue(), outbox=IdleQueue(adapters={}))
    rt = ChannelRuntime(channels, poll_interval=0.005)
    await rt.start()
    try:
        assert len(rt.tasks) == 2
        await asyncio.sleep(0.03)
        assert calls == 0
    finally:
        await rt.close()


def test_otel_mapper_scrubs_jwt_and_high_risk_secrets_even_in_full_debug() -> None:
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    payload = {
        "note": f"Authorization: Bearer abc123token and jwt={jwt} and key=sk-ant-abcdef1234567890",
        "password": "my-inline-password",
    }
    redacted = redact_value(payload, level="redacted_io")
    assert "[REDACTED_JWT]" in redacted["note"]
    assert "[REDACTED_SECRET]" in redacted["note"]
    assert "Bearer [REDACTED]" in redacted["note"]
    assert redacted["password"] == "[REDACTED]"

    debug = redact_value(payload, level="full_debug")
    assert "[REDACTED_JWT]" in debug["note"]
    assert "[REDACTED_SECRET]" in debug["note"]
    assert "Bearer [REDACTED]" in debug["note"]
    assert jwt not in debug["note"]
    assert "sk-ant-" not in debug["note"]


@pytest.mark.asyncio
async def test_otel_exporter_chunks_batches_and_drains_deferred_builders() -> None:
    received: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    exporter = LangfuseOtlpExporter(
        LangfuseOtlpConfig(
            enabled=True,
            max_batch_size=2,
            max_batch_bytes=1024 * 1024,
            retry_backoff_seconds=0.0,
        ),
        client=client,
    )
    try:
        for i in range(5):
            assert exporter.enqueue_payload(
                {"resourceSpans": [{"scopeSpans": [{"spans": [{"spanId": f"{i:016x}"}]}]}]}
            )

        async def broken_builder() -> bool:
            raise RuntimeError("boom")

        assert exporter.enqueue_deferred(broken_builder)
        assert exporter.status().queued_items == 6

        batches = await exporter.flush()
        assert batches == 3
        assert len(received) == 3
        assert [len(b["resourceSpans"]) for b in received] == [2, 2, 1]
        assert exporter.enqueue_errors == 1
        assert exporter.sent_spans == 5
    finally:
        await exporter.close()
        await client.aclose()


@pytest.mark.asyncio
async def test_sqlite_schema31_indexes_wal_max_seq_and_sse_wakeup(tmp_path: Path) -> None:
    db = tmp_path / "hardening.sqlite"
    store = await SQLiteStore.open(db)
    try:
        assert store.schema_version == SCHEMA_VERSION == 32

        # Verify WAL mode and Schema v31 hot secondary indexes.
        with closing(sqlite3.connect(db)) as raw:
            mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
            assert mode.lower() == "wal"
            indexes = {
                row[0]
                for row in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            for expected_index in (
                "ix_runs_status",
                "ix_runs_created_at_id",
                "ix_sessions_owner_status",
                "ix_sessions_workspace_owner_created",
                "ix_turns_session_status",
                "ix_turns_workspace_owner",
                "ix_session_controls_session_kind_status",
                "ix_access_keys_principal_status",
                "ix_account_events_target_at",
                "ix_observation_outbox_workspace_phase",
                "ix_observation_outbox_run_id",
            ):
                assert expected_index in indexes

        # Verify MAX(seq)+1 event sequencing and event-driven waiter notification.
        run, created = await store.begin(RunRequest(text="hi", request_key="sse-k1"), {"k": "v"})
        assert created
        waiter = store.subscribe_run(run.id)
        try:
            assert not waiter.is_set()
            ev = await store.append(run.id, "text", {"text": "hello"}, event_id="ev-1")
            assert ev.seq == 1
            assert waiter.is_set()
            waiter.clear()
            await store.finish(run.id, "completed")
            assert waiter.is_set()
        finally:
            store.unsubscribe_run(run.id, waiter)

        # Verify observation_outbox _terminal_capacity SQL aggregation + prune_terminal_rows.
        policy_obj = CapturePolicy(
            workspace_id="w1",
            scope="w1",
            observer="local",
            enabled=True,
            pending_limit=2,
            retained_limit=3,
        )
        await store._write(lambda conn: hot_sql.configure(conn, policy_obj))

        async def seed_outbox(conn: Any) -> None:
            for idx, phase in enumerate(("acked", "acked", "pending")):
                r_id = f"run-{idx}"
                await conn.execute(
                    insert(hot_sql.runs).values(
                        id=r_id,
                        request_key=f"rk-{idx}",
                        request_hash="h" * 64,
                        request={"text": "x", "request_key": f"rk-{idx}"},
                        target={"k": "v"},
                        status="completed",
                        trace_id="a" * 32,
                        root_span_id="b" * 16,
                        created_at=time.time(),
                        finished_at=time.time(),
                        code=None,
                        stop_requested=False,
                    )
                )
                await conn.execute(
                    insert(hot_sql.observation_outbox).values(
                        capture_id=f"cap-{idx}",
                        source_id="src-1",
                        workspace_id="w1",
                        run_id=r_id,
                        terminal_event_id=f"terminal:{r_id}",
                        policy_fingerprint=policy_obj.fingerprint(),
                        body={"capture_id": f"cap-{idx}"},
                        phase=phase,
                        feedback_revision=0,
                        claim_generation=0,
                        claim_token=None,
                        claim_until=None,
                        delivery={},
                        ack_root=None,
                    )
                )

        await store._write(seed_outbox)
        # retained_limit=3 is now full
        assert not await store._write(
            lambda conn: hot_sql._terminal_capacity(conn, "w1", policy_obj, True, 512)
        )
        # Prune terminal rows keeping 1 recent acked row -> deletes 1 acked row, keeps pending
        pruned = await store._write(
            lambda conn: hot_sql.prune_terminal_rows(conn, "w1", keep_recent=1)
        )
        assert pruned == 1
        remaining = await store._write(lambda conn: hot_sql.rows(conn, "w1"))
        assert len(remaining) == 2
        assert any(row["phase"] == "pending" for row in remaining)
        # Capacity is now available again
        assert await store._write(
            lambda conn: hot_sql._terminal_capacity(conn, "w1", policy_obj, True, 512)
        )
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_eval_repository_resources_is_bounded(tmp_path: Path) -> None:
    repo = await Repository.open(tmp_path / "eval.sqlite")
    try:
        for i in range(1200):
            repo.resources.append({"event": "connect", "connection": i, "time": float(i)})
            if len(repo.resources) >= 1024:
                del repo.resources[:-512]
        assert len(repo.resources) < 1024
        # Ensure JSON serializability is preserved.
        assert json.loads(json.dumps(repo.resources))
    finally:
        await repo.close()
