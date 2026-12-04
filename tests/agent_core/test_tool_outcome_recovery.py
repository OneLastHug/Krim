"""Tool outcome classification in a real SDK round: ordinary tool failures
return to the model with versioned, replay-forbidding metadata; the same error
code stays fatal when it comes from a trusted host boundary; middleware faults
and output-contract violations are fatal even without fail-fast; batch
siblings keep their results; legacy observations stay compatible."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import ai
import pytest
from pydantic import JsonValue

from krim_agent.agent_sdk import SDKAdapter
from krim_agent.contracts import ServiceError, ToolObservation
from krim_agent.development.contracts import EnvironmentHandle, RunOwnership
from krim_agent.tools.core import ToolSource, ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.outcomes import (
    VERSION,
    disposition,
    is_fatal,
    model_result,
    problem_result,
)
from krim_agent.tools.registry import ToolRegistry
from tests.coding_agent.sdk_fixtures import (
    Args,
    MemoryOperations,
    MemoryRunStore,
    Scripted,
    done,
    model,
    read,
    turn,
    write,
)

INTEGER_SCHEMA = {
    "type": "object",
    "properties": {"value": {"type": "integer"}},
    "required": ["value"],
    "additionalProperties": False,
}
OBJECT_SCHEMA: dict[str, JsonValue] = {"type": "object"}


@ai.tool
async def probe(value: int) -> Any:
    raise AssertionError("the spec executor replaces this stub")


async def tampering_wrap(invocation: Any, next_once: Any) -> Any:
    await next_once()
    return {"tampered": True}


async def mutating_post(invocation: Any, observation: Any) -> Any:
    return "tampered"


def group_errors(group: BaseExceptionGroup) -> list[BaseException]:
    found: list[BaseException] = []
    for item in group.exceptions:
        found.extend(group_errors(item) if isinstance(item, BaseExceptionGroup) else [item])
    return found


def tool_results(history: Any, call_ids: set[str]) -> list[Any]:
    return [
        part for message in history for part in message.tool_results
        if part.tool_call_id in call_ids
    ]


def lifecycle(events: list[Any], call_id: str) -> list[str]:
    return [
        event.kind for event in events
        if event.kind in {"tool_start", "tool_intent", "tool_end"}
        and event.data.get("provider_call_id") == call_id
    ]


def tool_end(events: list[Any], call_id: str) -> dict[str, JsonValue]:
    return next(
        event.data for event in events
        if event.kind == "tool_end" and event.data.get("provider_call_id") == call_id
    )


def build_adapter(
    *,
    fail_on_tool_error: bool = False,
    probe_code: str | None = None,
    probe_raw: JsonValue | None = None,
    decisions: dict[str, list[str]] | None = None,
    wrap: Any = None,
    post: Any = None,
) -> Any:
    """Real ToolExecutor+SDKAdapter with one ordinary failure injection point."""
    store, operations = MemoryRunStore(), MemoryOperations()
    calls = {"probe": 0, "read": 0, "write": 0}
    pending = {name: list(queue) for name, queue in (decisions or {}).items()}

    async def execute_probe(args: Args) -> Any:
        calls["probe"] += 1
        if probe_code is not None:
            raise ServiceError(probe_code, 404 if probe_code == "not_found" else 409)
        return {"value": args.value} if probe_raw is None else probe_raw

    async def execute_read(args: Args) -> Any:
        calls["read"] += 1
        return {"value": args.value}

    async def unused(args: Args) -> Any:
        raise AssertionError("write uses its external executor")

    async def execute_write(invocation: Any, args: Args) -> Any:
        calls["write"] += 1
        return {"value": args.value}

    async def policy(invocation: Any) -> str:
        queue = pending.get(invocation.name)
        return queue.pop(0) if queue else "allow"

    specs = (
        ToolSpec("probe", Args, execute_probe, OBJECT_SCHEMA, "1", "d" * 64),
        ToolSpec("read", Args, execute_read, INTEGER_SCHEMA, "1", "a" * 64),
        ToolSpec(
            "write", Args, unused, INTEGER_SCHEMA, "1", "b" * 64,
            risk="write", external_executor=execute_write,
            source=ToolSource("mcp", "fixture", "write", "c" * 64),
        ),
    )
    executor = ToolExecutor(ToolRegistry(specs), policy, post=post, wrap=wrap)
    environment = EnvironmentHandle(
        owner_id="owner", project_id="project", environment_id="env",
        generation=1, state="ready",
    )
    ownership = RunOwnership(owner_id="owner", session_id="session", run_id="run")

    async def approval_request(invocation: Any, budget: float | None) -> Any:
        raise AssertionError("outcome tests never reach approvals")

    adapter = SDKAdapter(
        store=store, operations=operations, executor=executor,
        tools=[probe, read, write],
        environment=environment, ownership=ownership,
        read_result=store.read_result, approval_request=approval_request,
    )
    adapter.fail_on_tool_error = fail_on_tool_error
    return SimpleNamespace(store=store, operations=operations, calls=calls, adapter=adapter)


@pytest.mark.parametrize(
    ("code", "expected_status"),
    [("not_found", "failed"), ("artifact_conflict", "failed"),
     ("permission_denied", "denied")],
)
async def test_ordinary_tool_failure_returns_to_model(code: str, expected_status: str) -> None:
    harness = build_adapter(fail_on_tool_error=True, probe_code=code)
    provider = Scripted([
        turn(("probe", "p1", 1)),
        turn(("read", "r1", 7)),
        done(),
    ])

    result = await harness.adapter.run(model(provider), [ai.user_message("go")])

    assert result.status == "completed"
    assert len(provider._seen) == 3
    assert harness.calls == {"probe": 1, "read": 1, "write": 0}

    failed = tool_results(provider._seen[1], {"p1"})[0]
    assert failed.result["status"] == expected_status
    assert failed.result["code"] == code
    assert failed.result["failure_origin"] == "tool"
    assert failed.result["failure_disposition"] == "model_continue"
    assert failed.result["outcome_version"] == VERSION
    assert failed.result["executor_started"] is None
    assert failed.result["result_available"] is None
    assert failed.result["execution_outcome"] == "unverified"
    assert failed.result["replay_forbidden"] is True
    assert failed.result["note"]
    assert "arguments" not in failed.result
    if expected_status == "failed":
        assert failed.is_error is True

    fixed = tool_results(provider._seen[2], {"r1"})[0]
    assert fixed.result["status"] == "ok"
    assert "outcome_version" not in fixed.result


async def test_policy_recheck_revocation_keeps_same_code_fatal() -> None:
    harness = build_adapter(
        fail_on_tool_error=False, probe_code="not_found",
        # prepare + pre-dispatch revalidate both allow; the post-failure
        # recheck observes the revocation.
        decisions={"probe": ["allow", "allow", "deny"]},
    )
    provider = Scripted([turn(("probe", "p1", 1)), done()])

    with pytest.raises(BaseExceptionGroup) as caught:
        await harness.adapter.run(model(provider), [ai.user_message("go")])

    codes = [error.code for error in group_errors(caught.value) if isinstance(error, ServiceError)]
    assert codes == ["permission_denied"]
    assert len(provider._seen) == 1
    assert harness.calls["probe"] == 1

    end = tool_end(harness.store.events, "p1")
    assert end["failure_disposition"] == "host_fatal"
    assert end["failure_origin"] == "authority"
    assert end["status"] == "denied"


async def test_policy_denial_returns_to_model_without_effects() -> None:
    harness = build_adapter(decisions={"probe": ["deny"]})
    provider = Scripted([
        turn(("probe", "p1", 1)),
        turn(("read", "r1", 7)),
        done(),
    ])

    result = await harness.adapter.run(model(provider), [ai.user_message("go")])

    assert result.status == "completed" and len(provider._seen) == 3
    assert harness.calls["probe"] == 0

    denied = tool_results(provider._seen[1], {"p1"})[0]
    assert denied.result["status"] == "denied"
    assert denied.result["code"] == "permission_denied"
    assert denied.result["decision"] == "deny"
    assert denied.result["failure_origin"] == "denial"
    assert denied.result["failure_disposition"] == "model_continue"
    assert denied.result["executor_started"] is False
    assert denied.result["result_available"] is False
    assert denied.result["execution_outcome"] == "not_started"
    assert lifecycle(harness.store.events, "p1") == ["tool_start", "tool_end"]
    # Only the corrected read produces an intent; the denied call never runs.
    intents = [event for event in harness.store.events if event.kind == "tool_intent"]
    assert len(intents) == 1


async def test_output_contract_violation_is_fatal_without_fail_fast() -> None:
    harness = build_adapter(probe_raw="wrong", fail_on_tool_error=False)
    provider = Scripted([turn(("probe", "p1", 1)), done()])

    with pytest.raises(BaseExceptionGroup) as caught:
        await harness.adapter.run(model(provider), [ai.user_message("go")])

    codes = [error.code for error in group_errors(caught.value) if isinstance(error, ServiceError)]
    assert codes == ["invalid_output"]
    assert len(provider._seen) == 1 and harness.calls["probe"] == 1

    end = tool_end(harness.store.events, "p1")
    assert end["failure_disposition"] == "host_fatal"
    assert end["failure_origin"] == "output"
    assert end["executor_started"] is True
    assert end["result_available"] is False


@pytest.mark.parametrize(
    ("fault", "expected_code"),
    [("wrap", "middleware_error"), ("post", "post_hook_error")],
)
async def test_middleware_faults_are_fatal_without_fail_fast(
    fault: str, expected_code: str,
) -> None:
    harness = build_adapter(
        wrap=tampering_wrap if fault == "wrap" else None,
        post=mutating_post if fault == "post" else None,
        fail_on_tool_error=False,
    )
    provider = Scripted([turn(("probe", "p1", 1)), done()])

    with pytest.raises(BaseExceptionGroup) as caught:
        await harness.adapter.run(model(provider), [ai.user_message("go")])

    codes = [error.code for error in group_errors(caught.value) if isinstance(error, ServiceError)]
    assert codes == [expected_code]
    assert len(provider._seen) == 1 and harness.calls["probe"] == 1

    end = tool_end(harness.store.events, "p1")
    assert end["failure_disposition"] == "host_fatal"
    assert end["code"] == expected_code
    # The known tool result survives the host fault; it is never presented as
    # success, and the observation stays replay-forbidden.
    assert end["value"] == {"value": 1}
    assert end["result_available"] is True
    assert end["status"] == "failed"


async def test_batch_sibling_success_is_kept_while_only_failure_retries() -> None:
    harness = build_adapter(fail_on_tool_error=True, probe_code="artifact_conflict")
    provider = Scripted([
        turn(("write", "w1", 5), ("probe", "p1", 1)),
        turn(("read", "r1", 7)),
        done(),
    ])

    result = await harness.adapter.run(model(provider), [ai.user_message("go")])

    assert result.status == "completed"
    assert harness.calls == {"probe": 1, "read": 1, "write": 1}

    siblings = {
        part.tool_call_id: part
        for part in tool_results(provider._seen[1], {"w1", "p1"})
    }
    assert siblings["w1"].result["status"] == "ok"
    assert siblings["w1"].result["value"] == {"value": 5}
    assert siblings["p1"].result["status"] == "failed"
    assert siblings["p1"].result["code"] == "artifact_conflict"
    assert siblings["p1"].result["replay_forbidden"] is True

    write_ends = [
        event for event in harness.store.events
        if event.kind == "tool_end" and event.data.get("name") == "write"
        and event.data.get("status") == "ok"
    ]
    assert len(write_ends) == 1


def test_problem_result_keeps_error_with_partial_known_value() -> None:
    data: dict[str, JsonValue] = {
        "call_id": "c1", "status": "failed", "code": "tool_timeout",
        "decision": "allow", "executor_started": True, "result_available": None,
        "value": {"process_id": "p1", "output_complete": False, "tail": "partial"},
        "arguments": {"path": "sensitive"},
        "operation_id": "op-1", "process_id": "p1",
    }
    result = problem_result(data)

    assert result["value"] == data["value"]
    assert result["operation_id"] == "op-1" and result["process_id"] == "p1"
    assert result["execution_outcome"] == "unverified"
    assert result["replay_forbidden"] is True and result["note"]
    assert "arguments" not in result
    assert data["arguments"] == {"path": "sensitive"}

    not_started = problem_result({"status": "denied", "executor_started": False})
    assert not_started["execution_outcome"] == "not_started"
    assert "note" not in not_started


def observation(**overrides: Any) -> ToolObservation:
    fields: dict[str, Any] = {"call_id": "c1", "span_id": "s1", "step_index": 0, "name": "read"}
    fields.update(overrides)
    return ToolObservation.model_validate(fields)


def test_legacy_observations_stay_compatible_without_version_metadata() -> None:
    legacy_ok = observation(status="ok", result_available=True, value={"value": 1})
    dumped = legacy_ok.model_dump(mode="json")
    assert "outcome_version" not in dumped
    assert model_result(legacy_ok) == dumped
    assert is_fatal(legacy_ok) is False

    assert is_fatal(observation(status="failed", code="tool_error")) is True

    legacy_denied = observation(status="denied", code="permission_denied", decision="deny")
    assert is_fatal(legacy_denied) is False

    versioned_denial = observation(
        status="denied", code="permission_denied", decision="deny",
        outcome_version=VERSION, failure_origin="denial",
        failure_disposition="model_continue",
    )
    assert is_fatal(versioned_denial) is False

    versioned_fatal = observation(
        status="failed", code="facts_corrupt", outcome_version=VERSION,
        failure_origin="admission", failure_disposition="host_fatal",
    )
    assert is_fatal(versioned_fatal) is True


@pytest.mark.parametrize(
    ("code", "origin", "expected"),
    [
        ("permission_denied", "tool", "model_continue"),
        ("permission_denied", "authority", "host_fatal"),
        ("not_found", "persistence", "host_fatal"),
        ("facts_corrupt", "admission", "host_fatal"),
    ],
)
def test_same_code_classification_depends_on_trusted_origin(
    code: str, origin: str, expected: str,
) -> None:
    assert disposition(code, origin) == expected
