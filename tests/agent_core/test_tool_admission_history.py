"""Admission failure must remain a failed turn, not an unrecoverable ledger."""

from dataclasses import replace

import pytest

from krim_agent.context import builder
from krim_agent.contracts import RunEvent, ServiceError, parse_json
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.sqlite import SQLiteStore
from tests.agent_core.test_tool_timeout_history import snapshot_with_outcome
from tests.coding_agent.test_development_storage import prepare


def unadmitted_snapshot(status="failed"):
    snapshot = snapshot_with_outcome()
    return replace(
        snapshot,
        run=snapshot.run.model_copy(update={"status": status, "code": "invalid_input"}),
        events=snapshot.events[:1],
    )


@pytest.mark.parametrize("status", ["failed", "aborted", "interrupted"])
def test_failed_unadmitted_call_has_unknown_pairing_without_fabricated_execution(status):
    snapshot = unadmitted_snapshot(status)
    before = [event.model_dump(mode="json") for event in snapshot.events]
    first = session_sql.task_transcript(snapshot)
    assert first == session_sql.task_transcript(snapshot)
    tool = next(message for message in first if message.role == "tool")
    payload = parse_json(tool.content)
    assert tool.call_id == "provider-write"
    assert payload["status"] == "unknown"
    assert payload["source"] == "persisted_model_call_without_tool_start"
    assert payload["executor_started"] is None
    assert payload["result_available"] is None
    assert payload["replay_forbidden"] is True
    assert builder.deterministic_signature(snapshot.events) is None
    assert builder.has_unknown_execution(snapshot.events) is True
    assert builder.has_waiting_task(snapshot.events) is False
    assert [event.model_dump(mode="json") for event in snapshot.events] == before
    builder.validate_groups(first)


def test_completed_call_without_admission_remains_corrupt():
    with pytest.raises(ServiceError, match="facts_corrupt"):
        session_sql.task_transcript(unadmitted_snapshot("completed"))


def test_tool_end_without_admission_remains_corrupt():
    snapshot = snapshot_with_outcome()
    snapshot = replace(snapshot, events=(snapshot.events[0], snapshot.events[-1]))
    with pytest.raises(ServiceError, match="facts_corrupt"):
        session_sql.task_transcript(snapshot)


def test_tool_intent_without_admission_remains_corrupt():
    snapshot = snapshot_with_outcome()
    snapshot = replace(snapshot, events=snapshot.events[:1] + snapshot.events[2:3])
    with pytest.raises(ServiceError, match="facts_corrupt"):
        session_sql.task_transcript(snapshot)


def input_reentry_snapshot():
    snapshot = snapshot_with_outcome()
    model = {"step_index": 0, "tool_calls": [{
        "id": "provider-write", "name": "ask_user", "arguments": {},
    }]}
    start = {**snapshot.events[1].data, "name": "ask_user"}
    intent = dict(snapshot.events[2].data)
    end = {**snapshot.events[-1].data, "name": "ask_user", "status": "ok", "code": None,
           "executor_started": True, "result_available": True, "value": {"status": "answered"}}
    raw = [
        ("model_end", model), ("tool_start", start), ("tool_intent", intent),
        ("user_input_request", {"call_id": "host-write", "name": "ask_user",
                                "request_id": "question"}),
        ("user_input_reply", {"request_id": "question", "status": "answered"}),
        ("tool_intent", dict(intent)), ("tool_end", end),
    ]
    return replace(
        snapshot, run=snapshot.run.model_copy(update={"status": "completed", "code": None}),
        events=tuple(RunEvent(run_id=snapshot.run.id, seq=index, event_id=f"e{index}",
                              kind=kind, data=data)
                     for index, (kind, data) in enumerate(raw)),
    )


def test_recorded_input_reentry_projects_once_without_rewriting_history():
    snapshot = input_reentry_snapshot()
    before = [event.model_dump(mode="json") for event in snapshot.events]
    messages = session_sql.task_transcript(snapshot)
    tools = [message for message in messages if message.role == "tool"]
    assert len(tools) == 1
    assert tools[0].call_id == "provider-write"
    assert parse_json(tools[0].content) == {"status": "answered"}
    assert [event.model_dump(mode="json") for event in snapshot.events] == before


@pytest.mark.parametrize("corruption", ["reply", "name", "intent", "request", "third", "malformed"])
def test_input_reentry_still_rejects_unproven_or_changed_duplicates(corruption):
    snapshot = input_reentry_snapshot()
    if corruption == "reply":
        snapshot.events[4].data["status"] = "pending"
    elif corruption == "name":
        snapshot.events[1].data["name"] = "write"
        snapshot.events[0].data["tool_calls"][0]["name"] = "write"
        snapshot.events[-1].data["name"] = "write"
    elif corruption == "intent":
        snapshot.events[5].data["decision"] = "deny"
    elif corruption == "request":
        snapshot.events[4].data["request_id"] = "another-question"
    elif corruption == "malformed":
        snapshot.events[4].data["status"] = []
    else:
        duplicate = snapshot.events[5].model_copy(update={"seq": 6, "event_id": "third"})
        end = snapshot.events[-1].model_copy(update={"seq": 7, "event_id": "last"})
        snapshot = replace(snapshot, events=(*snapshot.events[:-1], duplicate, end))
    with pytest.raises(ServiceError, match="facts_corrupt"):
        session_sql.task_transcript(snapshot)


async def record_model_call_before_admission(store):
    async with store.lock, store.engine.connect() as connection:
        row = (await connection.exec_driver_sql("SELECT id FROM runs")).first()
    run_id = row[0]
    await store.append(run_id, "model_start", {"span_id": "e" * 16, "step_index": 0})
    await store.append(run_id, "model_end", {
        "span_id": "e" * 16,
        "step_index": 0,
        "tool_calls": [{"id": "invalid-find", "name": "find",
                        "arguments": {"include_glob": "**/*", "limit": 150, "path": "."}}],
    })
    return run_id


async def test_session_admission_failure_can_commit_terminal_state(tmp_path):
    store, _repositories, _environment, _request = await prepare(tmp_path / "admission.sqlite")
    try:
        run_id = await record_model_call_before_admission(store)
        result = await store.finish(run_id, "failed", "invalid_input")
        assert result.status == "failed" and result.code == "invalid_input"
        snapshot = await store.snapshot(run_id)
        assert len([event for event in snapshot.events if event.kind == "terminal"]) == 1
        assert not any(event.kind.startswith("tool_") for event in snapshot.events)
        assert builder.has_unknown_execution(snapshot.events)
        assert store.healthy
    finally:
        await store.close()


async def test_restart_recovers_unadmitted_model_call_without_rewriting_facts(tmp_path):
    path = tmp_path / "recovery.sqlite"
    store, _repositories, _environment, _request = await prepare(path)
    run_id = await record_model_call_before_admission(store)
    original = [event.model_dump(mode="json") for event in (await store.snapshot(run_id)).events]
    await store.close()
    reopened = await SQLiteStore.open(path)
    try:
        await reopened.recover()
        snapshot = await reopened.snapshot(run_id)
        assert snapshot.run.status == "interrupted"
        assert snapshot.run.code == "interrupted"
        after = [event.model_dump(mode="json") for event in snapshot.events]
        assert after[:len(original)] == original
        assert not any(event.kind.startswith("tool_") for event in snapshot.events)
        assert builder.has_unknown_execution(snapshot.events)
        assert reopened.healthy
    finally:
        await reopened.close()
