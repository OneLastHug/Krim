"""Only explicitly identified host workspace calls stay out of model history."""
from __future__ import annotations

import pytest

from krim_agent.context.builder import _event_index
from krim_agent.contracts import RunEvent, ServiceError, ToolObservation


def event(seq, kind, **data):
    return RunEvent(run_id="run", seq=seq, event_id=str(seq), kind=kind, data=data)


def test_host_workspace_tools_remain_valid_observations_without_model_calls():
    data = ToolObservation(
        call_id="bootstrap-run", span_id="host", step_index=0, name="shell",
        status="ok", result_available=True, executor_started=True, value={"exit_code": 0},
    ).model_dump(mode="json")
    marked = {**data, "host_operation": "workspace_prepare"}
    assert ToolObservation.model_validate(marked).host_operation == "workspace_prepare"
    events = (
        event(1, "tool_start", **marked),
        event(2, "tool_intent", call_id="bootstrap-run", host_operation="workspace_prepare"),
        event(3, "tool_end", **marked),
        event(4, "model_end", step_index=0, tool_calls=[]),
    )
    index = _event_index(events, "run")
    assert len(index.steps) == 1 and index.starts == {} and index.ends == {}


@pytest.mark.parametrize("changes", [
    {"host_operation": None},
    {"host_operation": "workspace_prepare", "call_id": "model-call"},
    {"host_operation": "workspace_prepare", "provider_call_id": "model-call"},
    {"host_operation": "workspace_prepare", "name": "write"},
    {"host_operation": "unknown"},
])
def test_missing_or_forged_host_marker_does_not_hide_invalid_model_ledger(changes):
    data = {"host_operation": "workspace_prepare", "call_id": "bootstrap-run",
            "name": "shell", "step_index": 0, **changes}
    with pytest.raises(ServiceError, match="facts_corrupt"):
        _event_index((event(1, "tool_start", **data),), "run")


def test_host_artifact_action_requires_action_owned_call_namespace():
    assert not _event_index((event(
        1, "tool_intent", host_operation="workspace_action", call_id="op-wsfile-action-1",
    ),), "run").intents
    with pytest.raises(ServiceError, match="facts_corrupt"):
        _event_index((event(
            1, "tool_intent", host_operation="workspace_action", call_id="bootstrap-run",
        ),), "run")
