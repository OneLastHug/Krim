"""Host-issued tool outcomes; continuing a model never permits effect replay."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import JsonValue

from krim_agent.contracts import ServiceError, ToolObservation

FailureOrigin = Literal[
    "admission", "denial", "tool", "timeout", "cancelled", "authority",
    "resource", "middleware", "output", "observation", "persistence",
]
Disposition = Literal["model_continue", "host_fatal"]
VERSION: Literal["tool-outcome/1"] = "tool-outcome/1"


class HostToolError(ServiceError):
    """A trusted service boundary failed, rather than a tool argument or task."""

    def __init__(self, code: str, status: int = 409, *, origin: FailureOrigin = "authority"):
        super().__init__(code, status)
        self.origin = origin


# These failures remain fatal even if a service raises them from inside its
# executor. Same-code permission_denied is deliberately NOT classified here:
# trusted authority boundaries and live policy rechecks distinguish its source.
_HOST_CODES = frozenset({
    "unauthorized", "storage_unavailable", "closed", "run_closed", "run_timeout",
    "target_binding_changed", "context_binding_changed", "tool_binding_changed",
    "environment_binding_changed", "facts_corrupt", "middleware_error",
    "pre_hook_error", "post_hook_error", "wrap_reentry", "invalid_output",
    "database_invalid", "database_busy", "readonly", "schema_upgrade_required",
    "session_closed", "session_in_trash", "target_retired", "execution_retired", "cancelled",
})


def disposition(code: str | None, origin: FailureOrigin) -> Disposition:
    if origin in {"authority", "middleware", "output", "persistence", "cancelled", "observation"}:
        return "host_fatal"
    return "host_fatal" if code in _HOST_CODES else "model_continue"


def is_fatal(observation: ToolObservation) -> bool:
    if observation.outcome_version == VERSION:
        if observation.failure_origin is None:
            raise ServiceError("facts_corrupt")
        expected = disposition(observation.code, observation.failure_origin)
        if expected != observation.failure_disposition:
            raise ServiceError("facts_corrupt")
        return expected == "host_fatal"
    # Historical records have no trusted classification. Never infer permission
    # to continue from arbitrary old error JSON.
    return observation.status not in {"ok", "denied"}


def problem_result(data: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """One projection for live SDK results and new event-backed history.

    A known tool failure can still have unknown effects. Neither a complete
    log nor a terminal process is evidence that the requested task succeeded.
    """
    result = {key: value for key, value in data.items()
              if key not in {"arguments", "host_operation"}}
    started = data.get("executor_started")
    result["execution_outcome"] = "not_started" if started is False else "unverified"
    result["replay_forbidden"] = True
    if started is not False:
        result["note"] = "检查原操作、进程或当前文件；不得重放结果未确认的调用。"
    return result


def model_result(observation: ToolObservation) -> dict[str, JsonValue]:
    data = observation.model_dump(mode="json")
    if observation.status != "ok" and observation.outcome_version == VERSION:
        return problem_result(data)
    return data
