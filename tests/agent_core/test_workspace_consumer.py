"""Pure consumer source/gate/wait rejection boundaries; no permissive authority fixture."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from krim_agent.collaboration.execution.workspace_consumer import (
    ConsumerRecord,
    ConsumerSource,
    _accepted_action_results,
    _action_checkpoint,
    _paired_boundary,
    _record,
    consumer_tool_allowed,
    pending_consumer_waits,
)
from krim_agent.contracts import ServiceError, StrictModel, ToolObservation, encoded
from krim_agent.tools.core import ToolSpec


class Empty(StrictModel):
    pass


async def execute(parameters):
    return {}


def native_spec(name="collab_read", capability="session_read", risk="read"):
    value = ToolSpec("collab_read", Empty, execute, {"type": "object"}, "test/1", "a" * 64,
                     scoped_executor=execute, capability="session_read")
    object.__setattr__(value, "name", name)
    object.__setattr__(value, "capability", capability)
    object.__setattr__(value, "risk", risk)
    return value


def source(**changes):
    return ConsumerSource.model_validate({
        "delivery_id": "delivery", "conversation_id": "room", "agent_id": "alpha",
        "source_phase": 1, "source_segment_id": "writer-segment",
        "source_session_id": "writer-session", "source_turn_id": "writer-turn",
        "source_run_id": "writer-run", "preparation_id": "preparation",
        "preparation_identity": "a" * 64, "binding_fingerprint": "b" * 64,
        "snapshot_identity": "c" * 64, "grant_context_key": "d" * 64,
        "environment_revision": "e" * 64, "closed_write_revision": 1,
        "selection_id": "selection", "selection_revision": 1, **changes,
    })


def test_consumer_record_binds_immutable_source_and_rejects_modified_reference():
    value = source()
    record = ConsumerRecord(source=value, source_fingerprint=value.identity)
    assert _record(record.model_dump(mode="json")) == record
    altered = record.model_dump(mode="json")
    altered["source"]["preparation_id"] = "other-copy"
    with pytest.raises(ServiceError, match="facts_corrupt"):
        _record(altered)


@pytest.mark.parametrize("name", [
    "collab_work_mode_status", "collab_workspace_status", "collab_workspace_collect",
    "collab_workspace_action", "collab_workspace_integrate", "collab_workspace_discard", "ask_user",
])
def test_consumer_allows_only_its_session_review_tools(name):
    assert consumer_tool_allowed(native_spec(name))


@pytest.mark.parametrize("name", [
    "read", "write", "shell", "git_status", "browser_read", "preview_start", "spawn_agent",
    "send_message", "collab_send", "collab_propose_work_mode",
])
def test_consumer_has_no_shared_or_old_copy_project_surface(name):
    assert not consumer_tool_allowed(native_spec(name, capability="read"))


def test_consumer_checks_wrapped_target_and_cycle():
    value = native_spec("collab_workspace_action")
    object.__setattr__(value, "binding_target", native_spec("shell", capability="command"))
    assert not consumer_tool_allowed(value)
    object.__setattr__(value, "binding_target", value)
    with pytest.raises(ServiceError, match="tool_binding_changed"):
        consumer_tool_allowed(value)


def wait(wait_id="wait", action_id="action"):
    return {"format": "peer-workspace-action-wait/1", "wait_id": wait_id,
            "action_id": action_id}


def test_wait_reconciliation_uses_exact_reference_without_creating_action():
    events = [{"kind": "workspace_action_wait", "data": wait()}]
    assert pending_consumer_waits(events) == (wait(),)
    events.append({"kind": "workspace_action_wait_resolved", "data": {
        "wait_id": "other", "action_id": "action",
    }})
    assert pending_consumer_waits(events) == (wait(),)
    events.append({"kind": "workspace_action_wait_resolved", "data": {
        "wait_id": "wait", "action_id": "action",
    }})
    assert pending_consumer_waits(events) == ()


def test_resolved_wait_cannot_answer_a_different_action():
    with pytest.raises(ServiceError, match="facts_corrupt"):
        pending_consumer_waits([
            {"kind": "workspace_action_wait", "data": wait()},
            {"kind": "workspace_action_wait_resolved", "data": {
                "wait_id": "wait", "action_id": "foreign-action",
            }},
        ])


def test_contradictory_wait_reference_is_corrupt():
    with pytest.raises(ServiceError, match="facts_corrupt"):
        pending_consumer_waits([
            {"kind": "workspace_action_wait", "data": wait()},
            {"kind": "workspace_action_wait", "data": wait(action_id="other")},
        ])


def action_observation(**changes):
    return ToolObservation.model_validate({
        "call_id": "call", "provider_call_id": "provider-call", "span_id": "span",
        "step_index": 1, "name": "collab_workspace_integrate", "status": "ok",
        "arguments": {"delivery_id": "delivery", "request_key": "original"},
        "result_available": True, "executor_started": True, "decision": "allow",
        "value": {"id": "action", "state": "accepted", "request": {"request_key": "original"}},
        **changes,
    })


def test_action_observation_deduplicates_same_action_and_preserves_unknown():
    observation = action_observation()
    event = {"kind": "tool_end", "data": observation.model_dump(mode="json")}
    assert _accepted_action_results([event, event], set()) == (observation,)
    assert _accepted_action_results([event], {"action"}) == ()
    unknown = action_observation(value={"id": "action", "state": "unknown",
                                       "request": {"request_key": "original"}})
    assert _accepted_action_results([
        {"kind": "tool_end", "data": unknown.model_dump(mode="json")},
    ], set())[0].value["state"] == "unknown"


def test_contradictory_same_action_receipts_are_not_replayed():
    first = action_observation()
    second = action_observation(value={"id": "action", "state": "accepted",
                                      "request": {"request_key": "changed"}})
    with pytest.raises(ServiceError, match="facts_corrupt"):
        _accepted_action_results([
            {"kind": "tool_end", "data": first.model_dump(mode="json")},
            {"kind": "tool_end", "data": second.model_dump(mode="json")},
        ], set())


def test_action_checkpoint_binds_actual_tool_call():
    observation = action_observation()
    invocation = {"call_id": observation.call_id, "provider_call_id": observation.provider_call_id,
                  "name": observation.name, "step_index": observation.step_index,
                  "arguments_json": encoded(observation.arguments)}
    saved = {"entries": {observation.provider_call_id: {"invocation": invocation}}}
    _action_checkpoint(saved, observation)
    invocation["call_id"] = "other"
    with pytest.raises(ServiceError, match="facts_corrupt"):
        _action_checkpoint(saved, observation)


def test_wait_cannot_park_mid_tool_batch():
    assistant = SimpleNamespace(tool_calls=[SimpleNamespace(tool_call_id="call")], tool_results=[])
    with pytest.raises(ServiceError, match="execution_unknown"):
        _paired_boundary([assistant])
    tool = SimpleNamespace(tool_calls=[], tool_results=[SimpleNamespace(tool_call_id="call")])
    _paired_boundary([assistant, tool])
