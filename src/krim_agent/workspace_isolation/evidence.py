"""Shared bootstrap evidence verification and patch event decoding contracts."""

from __future__ import annotations

from typing import Any, cast

from krim_agent.contracts import ServiceError, ToolObservation, encoded, fingerprint, parse_json
from krim_agent.development.contracts import OperationReceipt
from krim_agent.workspace_isolation.models import WorkspacePatch

BOOTSTRAP_RESULT_KIND = "bootstrap_result"
BOOTSTRAP_RESULT_FORMAT = "isolated-bootstrap-result/1"


def bootstrap_result_value(output: dict[str, Any]) -> dict[str, Any]:
    return {"state": "exited", "exit_code": 0, "output": output}


def manifest_from_output(output: Any) -> dict[str, Any] | None:
    """Extract the bootstrap's last JSON manifest line from shell output."""
    if not isinstance(output, dict) or not isinstance(output.get("text"), str):
        return None
    for line in reversed(output["text"].splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = parse_json(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("mode") in {"worktree", "copy"}:
            return cast(dict[str, Any], parsed)
    return None


def verified_bootstrap_result(value: Any) -> dict[str, Any]:
    """Exit-0, untruncated, manifest-bearing result of one bootstrap shell."""
    if not isinstance(value, dict):
        raise ServiceError("subagent_capability")
    manifest = manifest_from_output(value.get("output"))
    if (
        value.get("state") != "exited"
        or value.get("exit_code") != 0
        or manifest is None
        or manifest.get("truncated") is True
    ):
        # 副本不完整就不能宣称隔离成功（与 process provider 同一门槛）。
        raise ServiceError("subagent_capability")
    return manifest


def persisted_bootstrap_result(
    events: Any, receipt: OperationReceipt,
) -> dict[str, Any] | None:
    """Return the single full-result event for this bootstrap receipt, if any."""
    found: list[dict[str, Any]] = []
    for event in events:
        if event.kind != BOOTSTRAP_RESULT_KIND:
            continue
        data = event.data
        if not isinstance(data, dict):
            raise ServiceError("facts_corrupt")
        if (
            data.get("operation_id") != receipt.identity.operation_id
            or data.get("call_id") != receipt.identity.call_id
        ):
            raise ServiceError("facts_corrupt")
        found.append(data)
    if not found:
        return None
    first = found[0]
    if any(item != first for item in found[1:]):
        raise ServiceError("facts_corrupt")
    return first


def _initial_bootstrap_end(events: Any, call_id: str) -> Any:
    ends = [
        item
        for item in events
        if item.kind == "tool_end" and item.data.get("call_id") == call_id
    ]
    return ends[-1] if ends else None


def verify_bootstrap_evidence(
    evidence: dict[str, Any], receipt: OperationReceipt, events: Any,
) -> dict[str, Any]:
    """Verify full-result bootstrap evidence against the operation receipt, handle and output."""
    identity = receipt.identity
    if (
        evidence.get("format") != BOOTSTRAP_RESULT_FORMAT
        or evidence.get("operation_id") != identity.operation_id
        or evidence.get("call_id") != identity.call_id
        or evidence.get("request_digest") != identity.request_digest
        or evidence.get("environment") != identity.environment.model_dump(mode="json")
        or evidence.get("ownership") != identity.ownership.model_dump(mode="json")
        or evidence.get("complete") is not True
        or evidence.get("state") != "exited"
        or type(evidence.get("exit_code")) is not int
        or evidence.get("exit_code") != 0
    ):
        raise ServiceError("facts_corrupt")
    process_id = evidence.get("process_id")
    output = evidence.get("output")
    if (
        not isinstance(process_id, str)
        or not process_id
        or not isinstance(output, dict)
        or output.get("eof") is not True
        or output.get("truncated") is not False
        or not isinstance(output.get("text"), str)
    ):
        raise ServiceError("facts_corrupt")
    value = bootstrap_result_value(output)
    manifest = verified_bootstrap_result(value)
    if evidence.get("result_fingerprint") != fingerprint(value):
        raise ServiceError("facts_corrupt")
    end = _initial_bootstrap_end(events, identity.call_id)
    if end is None:
        raise ServiceError("facts_corrupt")
    observed = ToolObservation.model_validate(end.data)
    if (
        observed.call_id != identity.call_id
        or observed.name != "shell"
        or observed.status != "ok"
        or observed.result_available is not True
        or not isinstance(observed.value, dict)
    ):
        raise ServiceError("facts_corrupt")
    handle = observed.value
    if handle.get("state") == "exited":
        # A synchronous shell must match this full result exactly.
        if handle != value:
            raise ServiceError("facts_corrupt")
    elif (
        handle.get("state") not in {"accepted", "running"}
        or handle.get("process_id") != process_id
    ):
        raise ServiceError("facts_corrupt")
    # Bind optional handle identity fields when the real handle carries them;
    # never invent a stronger requirement for a response that omits a field.
    for key in ("environment", "ownership"):
        if key in handle and handle[key] != evidence.get(key):
            raise ServiceError("facts_corrupt")
    return manifest


def patch_from_event(payload: dict[str, Any]) -> WorkspacePatch:
    """Decode a ``WorkspacePatch`` from a durable run event payload."""
    nested = payload.get("patch")
    if isinstance(nested, dict):
        # Versioned SDK events retain the complete patch, including content.
        # Legacy process summaries are still decoded below for recollection.
        return WorkspacePatch.model_validate_json(encoded(nested))
    data = payload
    # process 事件键 patch_fingerprint；WorkspacePatch.model_dump 键 fingerprint。
    fingerprint_value = data.get("patch_fingerprint") or data.get("fingerprint")
    for field in ("baseline_fingerprint", "source_project_id", "directory"):
        if not isinstance(data.get(field), str) or not data[field]:
            raise ServiceError("facts_corrupt")
    if not isinstance(fingerprint_value, str) or not fingerprint_value:
        raise ServiceError("facts_corrupt")
    return WorkspacePatch(
        mode=data.get("mode") or "isolated_write",
        source_project_id=str(data["source_project_id"]),
        workspace_project_id=str(data.get("workspace_project_id") or data["source_project_id"]),
        directory=str(data["directory"]),
        input_version=int(data.get("input_version") or 1),
        baseline_fingerprint=str(data["baseline_fingerprint"]),
        changes=(),
        truncated=bool(data.get("truncated")),
        created_at=float(data.get("created_at") or 0.0),
        fingerprint=fingerprint_value,
    )
