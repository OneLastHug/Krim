"""Small channel persistence helpers; no implicit transaction or authority."""

from __future__ import annotations

from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.contracts import ServiceError
from krim_agent.storage.channel_models import channel_mutations

from .contracts import EndpointBinding, InstallationRecord


def installation_view(row: Any) -> InstallationRecord:
    return InstallationRecord.model_validate(
        {
            "installation": {
                "id": row["id"],
                "provider": row["provider"],
                "tenant_id": row["tenant_id"],
                "account_id": row["account_id"],
                "revision": row["revision"],
            },
            "workspace_id": row["workspace_id"],
            "owner_id": row["owner_id"],
            "active": bool(row["active"]),
            "credential_ref": row["credential_ref"],
            "credential_revision": row["credential_revision"],
            "capabilities": row["capabilities"],
        }
    )


def endpoint_view(row: Any) -> EndpointBinding:
    return EndpointBinding.model_validate(
        {
            "id": row["id"],
            "endpoint": {
                "installation_id": row["installation_id"],
                "room_id": row["room_id"],
                "thread_id": row["thread_id"] or None,
                "kind": row["kind"],
            },
            "conversation_id": row["conversation_id"],
            "topic_id": row["topic_id"],
            "revision": row["revision"],
            "visibility_revision": row["visibility_revision"],
            "inbound": bool(row["inbound"]),
            "outbound": bool(row["outbound"]),
            "active": bool(row["active"]),
        }
    )


async def replay(
    connection: AsyncConnection,
    owner: str,
    request_key: str,
    digest: str,
) -> dict[str, Any] | None:
    row = (
        (
            await connection.execute(
                select(channel_mutations).where(
                    channel_mutations.c.owner_id == owner,
                    channel_mutations.c.request_key == request_key,
                )
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    if row["request_hash"] != digest:
        raise ServiceError("key_conflict", 409)
    return dict(row["result"])


async def remember(
    connection: AsyncConnection,
    owner: str,
    request_key: str,
    digest: str,
    result: dict[str, Any],
) -> None:
    await connection.execute(
        insert(channel_mutations).values(
            owner_id=owner,
            request_key=request_key,
            request_hash=digest,
            result=result,
        )
    )


def lease_inputs(worker: str, now: float, seconds: float) -> None:
    import math

    if (
        not worker
        or len(worker) > 128
        or not math.isfinite(now)
        or now < 0
        or not math.isfinite(seconds)
        or seconds <= 0
        or seconds > 300
    ):
        raise ServiceError("invalid_input", 422)
