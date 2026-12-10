"""Planner gate, exact call ownership and durable closed-batch proof tests.

No authority mock grants a permission: transaction integration cases are added
in C0's schema28 candidate; these tests exercise the pure rejection boundaries.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from krim_agent.collaboration.execution.work_mode_lifecycle import (
    PlannerFacts,
    _checkpoint_proposal,
    _closed_tool_proof,
    _planner,
    _planner_operation_receipts,
    _proposal_call,
    planning_tool_allowed,
)
from krim_agent.collaboration.work_modes import WorkModeProposal
from krim_agent.contracts import ServiceError, StrictModel, ToolObservation, encoded, fingerprint
from krim_agent.security import LOCAL
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.pipeline import _calling, _producing
from krim_agent.tools.session import SessionToolScope


class Empty(StrictModel):
    pass


async def execute(parameters):
    return {}


def spec(name="read", *, risk="read", capability="read", target=None):
    value = ToolSpec(name="read", parameters=Empty, executor=execute,
                     output_schema={"type": "object"}, version="test/1",
                     implementation_digest="a" * 64, scoped_executor=execute,
                     capability="read", risk="read")
    # Construct a valid native base first; malformed wrapper targets below are
    # intentional rejection fixtures, not permission-granting fake executors.
    object.__setattr__(value, "name", name)
    object.__setattr__(value, "capability", capability)
    object.__setattr__(value, "risk", risk)
    object.__setattr__(value, "binding_target", target)
    return value


def facts(**changes):
    return {
        "delivery_id": "delivery", "source_message_id": "message",
        "source_message_revision": 1, "source_message_fingerprint": "a" * 64,
        "cutoff_seq": 1, "source_projection_hash": "b" * 64, "segment_id": "segment",
        "session_id": "session", "turn_id": "turn", "grant_context_key": "c" * 64,
        "agent_version_fingerprint": "d" * 64, "principal_id": "local",
        "principal_generation": 1, "workspace_id": "local", "project_id": "project",
        "environment_revision": "e" * 64, "expected_selection_revision": 0, **changes,
    }


def test_planner_descriptor_is_versioned_and_rejects_unknown_or_revised_source():
    assert _planner(facts()).format == "peer-work-mode-planning/1"
    for body in (facts(format="other"), facts(source_message_revision=2),
                 facts(gate_version="old"), {**facts(), "root": "/outside"}):
        with pytest.raises(ServiceError, match="facts_corrupt"):
            _planner(body)
    assert PlannerFacts.model_validate(facts()).project_id == "project"


def test_planning_tool_gate_is_explicit_and_checks_wrapped_target():
    assert planning_tool_allowed(spec())
    assert planning_tool_allowed(spec("search", capability="search"))
    assert not planning_tool_allowed(spec("shell", capability="command"))
    assert not planning_tool_allowed(spec("browser_read", capability="read"))
    assert not planning_tool_allowed(spec("read", target=spec("shell", capability="command")))
    assert not planning_tool_allowed(spec("read", capability="command"))


def test_binding_cycle_is_rejected_instead_of_looping():
    value = spec()
    object.__setattr__(value, "binding_target", value)
    with pytest.raises(ServiceError, match="tool_binding_changed"):
        planning_tool_allowed(value)


def request():
    return WorkModeProposal(request_key="proposal", source_message_id="message",
                            expected_selection_revision=0, suggested_mode="isolated",
                            reason="independent edit")


async def test_proposal_call_requires_real_active_producer_call_and_same_arguments():
    scope = SessionToolScope(LOCAL, "local", "session", "turn", "run")
    invocation = Invocation(run_id="run", call_id="call", span_id="span", step_index=1,
                            name="collab_propose_work_mode", tool_hash="a" * 64,
                            arguments_json=encoded(request().model_dump(mode="json")))
    with pytest.raises(ServiceError, match="permission_denied"):
        _proposal_call(scope, request())
    task = asyncio.current_task()
    assert task is not None
    with _producing(object(), "run", task), _calling(invocation):
        assert _proposal_call(scope, request()) == invocation
        with pytest.raises(ServiceError, match="permission_denied"):
            _proposal_call(scope, request().model_copy(update={"request_key": "other"}))
    with _producing(object(), "run", task), _calling(replace(invocation, run_id="foreign")):
        with pytest.raises(ServiceError, match="permission_denied"):
            _proposal_call(scope, request())


def test_quiet_exception_never_excludes_other_operation_or_unknown_receipt():
    invocation = Invocation(run_id="run", call_id="proposal-call", span_id="span", step_index=1,
                            name="collab_propose_work_mode", tool_hash="a" * 64,
                            arguments_json=encoded(request().model_dump(mode="json")))
    identity = {"call_id": invocation.call_id, "request_digest": fingerprint({
        "name": invocation.name, "args": request().model_dump(mode="json"),
        "tool_hash": invocation.tool_hash,
    })}
    own = {"identity": identity, "receipt": {"state": "accepted"}}
    _planner_operation_receipts([own], invocation, closed=False)
    with pytest.raises(ServiceError, match="execution_unknown"):
        _planner_operation_receipts([own], invocation, closed=True)
    own["receipt"] = {"state": "completed", "result_ref": invocation.call_id}
    _planner_operation_receipts([own], invocation, closed=True)
    with pytest.raises(ServiceError, match="execution_unknown"):
        _planner_operation_receipts([
            {**own, "receipt": {"state": "unknown"}},
        ], invocation, closed=False)
    other = {**own, "identity": {**identity, "call_id": "project-mutation"}}
    with pytest.raises(ServiceError, match="workspace_busy"):
        _planner_operation_receipts([own, other], invocation, closed=False)


def proof():
    raw = {"request_key": "proposal", "source_message_id": "message",
           "expected_selection_revision": 0, "suggested_mode": "isolated", "reason": "edit"}
    proposal = {"call_id": "host-call", "provider_call_id": "model-call", "step_index": 1,
                "request": {**raw, "baseline_source": "git_head"}, "arguments": raw,
                "receipt": {"transition_required": True, "selection_revision": 1}}
    observed = ToolObservation(
        call_id="host-call", provider_call_id="model-call", span_id="span", step_index=1,
        name="collab_propose_work_mode", arguments=raw, status="ok", result_available=True,
        executor_started=True, decision="allow", value=proposal["receipt"],
    ).model_dump(mode="json")
    events = [{"seq": 1, "kind": "model_start", "data": {}},
              {"seq": 5, "kind": "tool_end", "data": observed}]
    messages = [SimpleNamespace(tool_calls=[SimpleNamespace(tool_call_id="model-call")],
                                tool_results=[]),
                SimpleNamespace(tool_calls=[], tool_results=[
                    SimpleNamespace(tool_call_id="model-call"),
                ])]
    return events, proposal, messages


def test_checkpoint_must_bind_the_original_host_invocation():
    _, proposal, _ = proof()
    proposal.update({"run_id": "run", "tool_hash": "a" * 64})
    invocation = {"run_id": "run", "call_id": proposal["call_id"],
                  "name": "collab_propose_work_mode", "tool_hash": "a" * 64,
                  "step_index": proposal["step_index"],
                  "arguments_json": encoded(proposal["arguments"])}
    checkpoint = {"entries": {"model-call": {"invocation": invocation}}}
    _checkpoint_proposal(checkpoint, proposal)
    invocation["tool_hash"] = "b" * 64
    with pytest.raises(ServiceError, match="facts_corrupt"):
        _checkpoint_proposal(checkpoint, proposal)


def test_closed_proof_accepts_raw_arguments_without_inventing_omitted_default():
    events, proposal, messages = proof()
    assert _closed_tool_proof(events, proposal, messages) == 5


@pytest.mark.parametrize("field,value", [
    ("call_id", "another"), ("provider_call_id", "another"), ("step_index", 2),
    ("status", "unknown"), ("result_available", False), ("value", {"other": True}),
    ("arguments", {"reason": "other"}),
])
def test_closed_proof_rejects_other_or_unknown_observation(field, value):
    events, proposal, messages = proof()
    events[-1]["data"][field] = value
    with pytest.raises(ServiceError):
        _closed_tool_proof(events, proposal, messages)


def test_closed_proof_rejects_unpaired_tool_and_post_proposal_sampling():
    events, proposal, messages = proof()
    with pytest.raises(ServiceError, match="execution_unknown"):
        _closed_tool_proof(events, proposal, messages[:1])
    events.append({"seq": 6, "kind": "model_start", "data": {}})
    with pytest.raises(ServiceError, match="execution_unknown"):
        _closed_tool_proof(events, proposal, messages)


@pytest.mark.parametrize("kind", ["approval_request", "user_input_request"])
def test_closed_proof_rejects_unresolved_waits(kind):
    events, proposal, messages = proof()
    events.append({"seq": 6, "kind": kind, "data": {"request_id": "pending"}})
    with pytest.raises(ServiceError, match="workspace_busy"):
        _closed_tool_proof(events, proposal, messages)
