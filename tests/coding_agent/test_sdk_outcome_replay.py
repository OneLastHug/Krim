"""Operation-receipt replay on a real SQLiteStore run: an admitted operation
that already persisted its tool_end is repaired or replayed with its original
semantics and never dispatched a second time; an accepted receipt without any
persisted result becomes one stable, correctly paired unknown observation;
forged tool_end arguments or drifted receipt identities are rejected before
any effect; and a same-batch failure plus a still-parked sibling recovers in
one resume without re-executing the failed call. Effects are counted on a real
file; approvals flow through the real park/checkpoint/resume path.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import ai
import pytest
from pydantic import JsonValue

from krim_agent.agent_sdk import SDKAdapter
from krim_agent.contracts import (
    RunRequest,
    ServiceError,
    ToolObservation,
    fingerprint,
    parse_json,
)
from krim_agent.development.contracts import (
    EnvironmentHandle,
    OperationAdmission,
    OperationIdentity,
    OperationReceipt,
    RunOwnership,
)
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import ToolSource, ToolSpec
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.outcomes import VERSION
from krim_agent.tools.registry import ToolRegistry
from tests.coding_agent.sdk_fixtures import Args, Scripted, done, model, turn, write

SCHEMA = {
    "type": "object",
    "properties": {"value": {"type": "integer"}},
    "required": ["value"],
    "additionalProperties": False,
}


class ReceiptFixture:
    """Minimal OperationStore keeping real receipt state across adapter builds."""

    def __init__(self) -> None:
        self.receipts: dict[str, OperationReceipt] = {}

    async def lookup(self, identity: OperationIdentity) -> OperationReceipt | None:
        receipt = self.receipts.get(identity.operation_id)
        if receipt is not None and receipt.identity != identity:
            raise ServiceError("key_conflict")
        return receipt

    async def admit(self, identity: OperationIdentity) -> OperationAdmission:
        found = await self.lookup(identity)
        if found is not None:
            return OperationAdmission(receipt=found, execute=False)
        receipt = OperationReceipt(identity=identity, state="accepted")
        self.receipts[identity.operation_id] = receipt
        return OperationAdmission(receipt=receipt, execute=True)

    async def save_receipt(self, receipt: OperationReceipt) -> None:
        if receipt.identity.operation_id not in self.receipts:
            raise ServiceError("not_found", 404)
        self.receipts[receipt.identity.operation_id] = receipt


class Harness:
    """Real store per phase; durable receipt fixture and effect file across them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(exist_ok=True)
        self.operations = ReceiptFixture()
        self.effect = root / "effect.txt"
        self.run_id: str | None = None
        self.dispatched = 0

    async def phase(
        self, turns: list[Any], *, resume: bool = False, replies: dict[str, bool] | None = None,
    ) -> Any:
        self.dispatched = 0
        store = await SQLiteStore.open(self.root / "runs.sqlite")
        try:
            if resume:
                await store.recover()
            else:
                run, created = await store.begin(
                    RunRequest(text="write one line", request_key="replay-probe"),
                    {"fixture": True},
                )
                assert created
                await store.set_running(run.id)
                self.run_id = run.id
            assert self.run_id is not None
            environment = EnvironmentHandle(
                owner_id="owner", project_id="project", environment_id="environment",
                generation=1, state="ready",
            )
            ownership = RunOwnership(
                owner_id="owner", session_id="session", run_id=self.run_id,
            )

            async def unavailable(_args: Args) -> Any:
                raise AssertionError("must use executor pipeline")

            async def execute(_invocation: Any, args: Args) -> Any:
                self.dispatched += 1
                with self.effect.open("a") as output:
                    output.write(f"{args.value}\n")
                return {"value": args.value}

            async def policy(_invocation: Any) -> str:
                return "ask"

            async def approval_request(invocation: Any, remaining: float | None) -> Any:
                return {
                    "request_id": "request-" + invocation.call_id,
                    "run_id": invocation.run_id, "call_id": invocation.call_id,
                    "step_index": invocation.step_index,
                    "arguments_hash": fingerprint(parse_json(invocation.arguments_json)),
                    "tool_hash": invocation.tool_hash,
                    "arguments": parse_json(invocation.arguments_json),
                    "name": invocation.name, "expires_at": time.time() + 300,
                    "budget_remaining": remaining,
                }

            async def read_result(ref: str) -> Any:
                snapshot = await store.snapshot(self.run_id)
                return next(
                    event.data for event in reversed(snapshot.events)
                    if event.kind == "tool_end" and event.data["call_id"] == ref
                )

            spec = ToolSpec(
                "write", Args, unavailable, SCHEMA, "1", "a" * 64,
                risk="write", external_executor=execute,
                source=ToolSource("mcp", "fixture", "write", "b" * 64),
            )
            adapter = SDKAdapter(
                store=store, operations=self.operations,
                executor=ToolExecutor(ToolRegistry((spec,)), policy), tools=[write],
                environment=environment, ownership=ownership, read_result=read_result,
                approval_request=approval_request,
            )
            provider = Scripted(turns)
            if resume:
                checkpoint, _ = await store.read_checkpoint(self.run_id)
                mapped = {checkpoint["entries"][key]["invocation"]["call_id"]: value
                          for key, value in (replies or {}).items()}
                return await adapter.run(model(provider), resume=True, replies=mapped)
            return await adapter.run(model(provider), [ai.user_message("write one line")])
        finally:
            await store.close()

    async def park(self, *calls: tuple[str, str, Any]) -> Any:
        outcome = await self.phase([turn(*calls)])
        assert outcome.status == "awaiting"
        return outcome

    async def checkpoint_entry(self, call_id: str) -> dict[str, JsonValue]:
        store = await SQLiteStore.open(self.root / "runs.sqlite")
        try:
            checkpoint, _ = await store.read_checkpoint(self.run_id)
        finally:
            await store.close()
        return checkpoint["entries"][call_id]

    async def append_tool_end(self, observation: ToolObservation) -> None:
        store = await SQLiteStore.open(self.root / "runs.sqlite")
        try:
            await store.append(
                self.run_id, "tool_end", observation.model_dump(mode="json"),
            )
        finally:
            await store.close()

    async def tool_end_count(self, call_id: str) -> int:
        store = await SQLiteStore.open(self.root / "runs.sqlite")
        try:
            snapshot = await store.snapshot(self.run_id)
        finally:
            await store.close()
        return len([
            event for event in snapshot.events
            if event.kind == "tool_end" and event.data.get("provider_call_id") == call_id
        ])

    def effect_lines(self) -> list[str]:
        return self.effect.read_text().splitlines() if self.effect.exists() else []


def invocation_of(entry: dict[str, JsonValue]) -> dict[str, Any]:
    return entry["invocation"]  # type: ignore[return-value]


def seeded_observation(
    entry: dict[str, JsonValue], *, status: str, value: JsonValue = None,
    code: str | None = None, started: bool | None = True, available: bool | None = True,
    arguments: JsonValue | None = None,
) -> ToolObservation:
    invocation = invocation_of(entry)
    fields: dict[str, JsonValue] = {
        "call_id": invocation["call_id"],
        "provider_call_id": invocation["provider_call_id"],
        "span_id": invocation["span_id"],
        "step_index": invocation["step_index"],
        "name": invocation["name"],
        "arguments": (json.loads(invocation["arguments_json"])
                      if arguments is None else arguments),
        "status": status, "executor_started": started, "result_available": available,
        "value": value, "code": code, "decision": entry["decision"],
    }
    if status != "ok":
        fields.update({
            "outcome_version": VERSION, "failure_origin": "tool",
            "failure_disposition": "model_continue",
        })
    return ToolObservation.model_validate(fields)


def tool_part(result: Any, call_id: str) -> Any:
    return next(
        part for message in result.messages if message.role == "tool"
        for part in message.tool_results if part.tool_call_id == call_id
    )


def codes_of(error: BaseException) -> list[str]:
    if isinstance(error, BaseExceptionGroup):
        found: list[str] = []
        for item in error.exceptions:
            found.extend(codes_of(item))
        return found
    return [error.code] if isinstance(error, ServiceError) else []


async def test_accepted_with_persisted_ok_tool_end_repairs_without_second_effect(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    await harness.park(("write", "wA", 7))
    entry = await harness.checkpoint_entry("wA")
    identity = OperationIdentity.model_validate(entry["identity"])
    await harness.operations.admit(identity)
    await harness.append_tool_end(seeded_observation(entry, status="ok", value={"value": 7}))
    harness.effect.write_text("7\n")  # the effect that preceded the crash

    result = await harness.phase([done()], resume=True, replies={"wA": True})

    assert result.status == "completed"
    assert harness.dispatched == 0
    assert harness.effect_lines() == ["7"]
    part = tool_part(result, "wA")
    assert part.result["status"] == "ok" and part.result["value"] == {"value": 7}
    receipt = harness.operations.receipts[identity.operation_id]
    assert receipt.state == "completed"
    assert receipt.result_ref == invocation_of(entry)["call_id"]
    assert await harness.tool_end_count("wA") == 1


async def test_accepted_with_persisted_failed_tool_end_replays_the_failure(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    await harness.park(("write", "wA", 7))
    entry = await harness.checkpoint_entry("wA")
    identity = OperationIdentity.model_validate(entry["identity"])
    await harness.operations.admit(identity)
    await harness.append_tool_end(seeded_observation(
        entry, status="failed", code="artifact_conflict", started=None, available=None,
    ))

    result = await harness.phase([done()], resume=True, replies={"wA": True})

    assert result.status == "completed"
    assert harness.dispatched == 0
    assert not harness.effect.exists()
    part = tool_part(result, "wA")
    assert part.result_kind == "error"
    assert part.result["status"] == "failed"
    assert part.result["code"] == "artifact_conflict"
    assert part.result["replay_forbidden"] is True
    receipt = harness.operations.receipts[identity.operation_id]
    assert receipt.state == "unknown"
    assert receipt.result_ref == invocation_of(entry)["call_id"]
    assert receipt.error_code == "artifact_conflict"


async def test_accepted_without_tool_end_returns_one_stable_paired_unknown(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    await harness.park(("write", "wA", 7))
    entry = await harness.checkpoint_entry("wA")
    identity = OperationIdentity.model_validate(entry["identity"])
    await harness.operations.admit(identity)

    result = await harness.phase([done()], resume=True, replies={"wA": True})

    assert result.status == "completed"
    assert harness.dispatched == 0
    assert not harness.effect.exists()
    part = tool_part(result, "wA")
    assert part.result_kind == "error"
    assert part.result["status"] == "unknown"
    assert part.result["code"] == "operation_not_replayed"
    assert part.result["replay_forbidden"] is True
    assert part.result["value"]["operation_id"] == identity.operation_id
    assert await harness.tool_end_count("wA") == 1
    receipt = harness.operations.receipts[identity.operation_id]
    assert receipt.state == "unknown"
    assert receipt.result_ref == invocation_of(entry)["call_id"]


async def test_final_failed_receipt_with_result_ref_replays_original_failure(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    await harness.park(("write", "wA", 7))
    entry = await harness.checkpoint_entry("wA")
    identity = OperationIdentity.model_validate(entry["identity"])
    call_id = invocation_of(entry)["call_id"]
    await harness.append_tool_end(seeded_observation(
        entry, status="failed", code="artifact_conflict", value={"written": ["a"]},
    ))
    harness.operations.receipts[identity.operation_id] = OperationReceipt(
        identity=identity, state="failed", result_ref=call_id,
        error_code="artifact_conflict",
    )

    result = await harness.phase([done()], resume=True, replies={"wA": True})

    assert result.status == "completed"
    assert harness.dispatched == 0
    assert not harness.effect.exists()
    part = tool_part(result, "wA")
    assert part.result_kind == "error"
    assert part.result["status"] == "failed"
    assert part.result["code"] == "artifact_conflict"
    assert part.result["replay_forbidden"] is True
    assert part.result["value"] == {"written": ["a"]}
    receipt = harness.operations.receipts[identity.operation_id]
    assert receipt.state == "failed" and receipt.result_ref == call_id


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("arguments", "facts_corrupt"), ("identity", "key_conflict")],
)
async def test_forged_facts_are_rejected_without_execution(
    tmp_path: Path, kind: str, expected: str,
) -> None:
    harness = Harness(tmp_path)
    await harness.park(("write", "wA", 7))
    entry = await harness.checkpoint_entry("wA")
    identity = OperationIdentity.model_validate(entry["identity"])
    if kind == "arguments":
        await harness.operations.admit(identity)
        await harness.append_tool_end(seeded_observation(
            entry, status="ok", value={"value": 8}, arguments={"value": 8},
        ))
    else:
        harness.operations.receipts[identity.operation_id] = OperationReceipt(
            identity=identity.model_copy(update={"call_id": "other-call"}), state="accepted",
        )

    with pytest.raises((ServiceError, BaseExceptionGroup)) as caught:
        await harness.phase([done()], resume=True, replies={"wA": True})

    assert expected in codes_of(caught.value)
    assert harness.dispatched == 0
    assert not harness.effect.exists()


async def test_same_batch_failed_first_and_parked_second_recovers_once(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    await harness.park(("write", "wA", 7), ("write", "wB", 8))
    entry = await harness.checkpoint_entry("wA")
    identity = OperationIdentity.model_validate(entry["identity"])
    await harness.operations.admit(identity)
    await harness.append_tool_end(seeded_observation(
        entry, status="failed", code="artifact_conflict", started=None, available=None,
    ))

    result = await harness.phase(
        [done()], resume=True, replies={"wA": True, "wB": True},
    )

    assert result.status == "completed"
    assert harness.dispatched == 1  # only wB; the failed wA is never re-dispatched
    assert harness.effect_lines() == ["8"]
    failed = tool_part(result, "wA")
    assert failed.result_kind == "error" and failed.result["code"] == "artifact_conflict"
    done_part = tool_part(result, "wB")
    assert done_part.result["status"] == "ok"
    states = sorted(receipt.state for receipt in harness.operations.receipts.values())
    assert states == ["completed", "unknown"]
    assert len(harness.operations.receipts) == 2
