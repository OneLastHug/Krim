"""Project a command receipt together with the existing bounded first log page."""

from collections.abc import Awaitable, Callable
from typing import cast

from pydantic import JsonValue

from krim_agent.contracts import ServiceError
from krim_agent.development.contracts import CommandRequest, OutputPage, ProcessHandle


def service_lifetime(request: CommandRequest) -> dict[str, JsonValue]:
    return {
        "timeout_seconds": request.timeout_seconds,
        "startup_wait_seconds": request.wait_seconds,
        "expires_automatically": request.timeout_seconds is not None,
        "next_action": (
            "This service has an explicit hard timeout from launch; expiry kills the whole "
            "execution and invalidates its preview. Preview registration does not extend it. "
            "Use wait_seconds for startup waiting. Keep a finite bound when using secret_refs."
            if request.timeout_seconds is not None else
            "This service has no command timeout. Register its process with preview_register, "
            "use preview_status until ready, and open it through the product preview button. "
            "Stop it explicitly when it is no longer needed."
        ),
    }


async def shell_receipt(
    handle: ProcessHandle,
    read_output: Callable[[ProcessHandle, int], Awaitable[OutputPage]],
) -> dict[str, JsonValue]:
    result = cast(dict[str, JsonValue], handle.model_dump(mode="json"))
    try:
        page = await read_output(handle, 0)
        if page.process_id != handle.process_id or page.cursor != 0:
            raise ValueError("output binding changed")
    except Exception as error:
        # Log availability is not command success. Preserve the durable process
        # state and never include exception strings (which may contain secrets).
        result["output"] = None
        result["output_error"] = {
            "code": error.code if isinstance(error, ServiceError) else "output_unavailable",
            "cursor": 0,
            "next_action": "read_output",
        }
    else:
        result["output"] = page.model_dump(mode="json")
    return result
