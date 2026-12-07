"""Admit the one fixed read-only artifact consumer using ordinary Sessions."""
from __future__ import annotations

import time
from typing import Any, cast

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import DeliveryClaim, TurnLaunch
from krim_agent.contracts import ServiceError, encoded, fingerprint
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import (
    execution_continuations as continuations,
)
from krim_agent.storage.collaboration_execution_models import execution_segments as segments
from krim_agent.storage.collaboration_execution_models import execution_threads as threads
from krim_agent.storage.models import sessions, turns

from . import phases
from .context_projection import project
from .workspace_consumer import ConsumerRecord


async def bind_workspace_consumer(execution: Any, claim: DeliveryClaim) -> TurnLaunch | None:
    """Reserve, create an inert Session, then atomically submit the fixed phase2 Turn."""
    grant = claim.delivery.grant
    initial_claim = claim
    actor = execution.collaboration.resolve_principal(grant.principal.principal_id)

    async def prepare(conn: AsyncConnection) -> dict[str, Any] | None:
        claim = await execution._binding_claim(conn, initial_claim)
        await execution.deliveries._owned(conn, claim)
        phase = await phases.current(conn, claim.delivery.id)
        if phase is None:
            raise ServiceError("facts_corrupt")
        if phase["phase"] == 2:
            return {"launch": await execution._launch_in_transaction(conn, phase)}
        writer = (await conn.execute(select(turns).where(
            turns.c.id == phase["turn_id"],
        ))).mappings().one()
        if writer["status"] != "completed":
            return None
        row = await execution.reserve_workspace_consumer_in_transaction(conn, claim, writer)
        if row is None:
            return None
        if row["consumer_state"] != "reserved":
            raise ServiceError("revision_conflict")
        record = ConsumerRecord.model_validate(row["consumer_record"])
        segment, version, _ = await execution._authority(conn, phase)
        environment = (await execution._workspace_lifecycle().get_preparation(
            conn, record.source.preparation_id,
        )).intent.environment
        await execution.collaboration.environments.validate_decision(conn, actor, environment)
        thread = (await conn.execute(select(threads).where(
            threads.c.id == segment["thread_id"],
        ))).mappings().one()
        if (thread["preparing_delivery_id"] not in {None, claim.delivery.id}
                and thread["preparing_until"] > time.time()):
            raise ServiceError("capacity", 429)
        current_rows = phases.current_executions
        other = await conn.scalar(select(current_rows.c.delivery_id).join(
            segments, segments.c.id == current_rows.c.segment_id,
        ).where(segments.c.thread_id == thread["id"], current_rows.c.status == "active",
                current_rows.c.delivery_id != claim.delivery.id).limit(1))
        if other is not None or thread["current_segment_id"] != phase["segment_id"]:
            raise ServiceError("revision_conflict")
        segment_id = "consumer-" + fingerprint({"delivery": claim.delivery.id,
                                                "source": record.source_fingerprint})[:48]
        key = fingerprint({"consumer": record.model_dump(mode="json"),
                           "source_context": segment["context_key"]})
        existing = (await conn.execute(select(segments).where(
            segments.c.id == segment_id,
        ))).mappings().one_or_none()
        if existing is None:
            await conn.execute(insert(segments).values(
                id=segment_id, thread_id=thread["id"], generation=thread["generation"] + 1,
                context_key=key, grant=grant.model_dump(mode="json"), agent=segment["agent"],
                created_at=time.time(),
            ))
        elif (existing["context_key"] != key or existing["thread_id"] != thread["id"]
              or existing["workspace"] is not None):
            raise ServiceError("context_binding_changed")
        if row["consumer_segment_id"] not in {None, segment_id}:
            raise ServiceError("facts_corrupt")
        await conn.execute(update(continuations).where(
            continuations.c.delivery_id == claim.delivery.id,
            continuations.c.consumer_state == "reserved",
            continuations.c.consumer_revision == row["consumer_revision"],
        ).values(consumer_segment_id=segment_id, updated_at=time.time()))
        await conn.execute(update(threads).where(threads.c.id == thread["id"]).values(
            preparing_delivery_id=claim.delivery.id, preparing_epoch=claim.epoch,
            preparing_until=claim.expires_at,
        ))
        await execution._check_grant_chain(conn, grant)
        return {"segment_id": segment_id, "thread_id": thread["id"], "version": version,
                "environment": environment, "record": record,
                "cutoff": phase["cutoff_seq"], "source_turn_id": phase["turn_id"]}

    prepared = await execution.store.work_write(prepare, _none)
    if prepared is None:
        return None
    if "launch" in prepared:
        return cast(TurnLaunch, prepared["launch"])
    segment_id = prepared["segment_id"]
    projection = await project(execution.messages, claim, grant, prepared["cutoff"])
    text = projection.text + "\nHost workspace review:\n" + encoded({
        "host_operation": "workspace_consumer",
        "source": prepared["record"].source.model_dump(mode="json"),
        "instructions": "The writer has stopped. Review its artifact using the workspace "
        "status/collect tools. Integration or discard requires its own host action approval. "
        "An accepted action is pending; wait for the host result rather than resubmitting it.",
    })
    settings = execution.application.settings
    if settings.max_input_bytes is not None and len(text.encode()) > settings.max_input_bytes:
        raise ServiceError("input_limit", 422)
    session_service = execution.application.sessions
    if session_service is None:
        raise ServiceError("closed")
    session = await session_service.create(
        actor, grant.workspace_id, SessionCreate(
            request_key="collab-segment-" + segment_id, title=prepared["version"].name,
            project_id=grant.project_id, model_selection=prepared["version"].model_selection,
        ), use_default_project=False, resolved_environment=prepared["environment"],
        origin="collaboration",
    )

    async def admit(conn: AsyncConnection) -> TurnLaunch:
        claim = await execution._binding_claim(conn, initial_claim)
        await execution.deliveries._owned(conn, claim)
        phase = await phases.current(conn, claim.delivery.id)
        if phase is not None and phase["phase"] == 2:
            return cast(TurnLaunch, await execution._launch_in_transaction(conn, phase))
        if phase is None or phase["turn_id"] != prepared["source_turn_id"]:
            raise ServiceError("revision_conflict")
        writer = (await conn.execute(select(turns).where(
            turns.c.id == phase["turn_id"],
        ))).mappings().one()
        row = await execution.reserve_workspace_consumer_in_transaction(conn, claim, writer)
        selection = await execution._workspace_lifecycle().selection(
            conn, grant, claim.delivery.conversation_id, claim.delivery.target.agent_id,
        )
        source = prepared["record"].source
        preparation = await execution._workspace_lifecycle().get_preparation(
            conn, source.preparation_id,
        )
        snapshot = await execution._workspace_snapshot(conn, preparation, grant)
        if ((selection.id if selection is not None else None) != source.selection_id
                or (selection.revision if selection is not None else 0) != source.selection_revision
                or preparation.intent.identity != source.preparation_identity
                or preparation.last_write_revision != source.closed_write_revision
                or snapshot.identity != source.snapshot_identity):
            raise ServiceError("revision_conflict")
        if (row is None or row["consumer_state"] != "reserved"
                or row["consumer_segment_id"] != segment_id
                or row["consumer_record"] != prepared["record"].model_dump(mode="json")):
            raise ServiceError("revision_conflict")
        await execution._project_identity(conn, session.id, grant)
        await execution.collaboration.environments.validate_decision(
            conn, actor, prepared["environment"],
        )
        segment = (await conn.execute(select(segments).where(
            segments.c.id == segment_id,
        ))).mappings().one()
        thread = (await conn.execute(select(threads).where(
            threads.c.id == prepared["thread_id"],
        ))).mappings().one()
        if (segment["workspace"] is not None or segment["session_id"] not in {None, session.id}
                or thread["current_segment_id"] != phase["segment_id"]
                or thread["preparing_delivery_id"] != claim.delivery.id
                or thread["preparing_epoch"] != claim.epoch):
            raise ServiceError("revision_conflict")
        revision = await conn.scalar(select(sessions.c.revision).where(sessions.c.id == session.id))
        if revision is None:
            raise ServiceError("facts_corrupt")
        turn = await session_sql.submit_in_transaction(
            execution.store, conn, session.id,
            TurnRequest(request_key="collab-consumer-" + claim.delivery.id, text=text,
                        expected_revision=revision), settings, actor=actor,
            extension_service=execution.application.extensions,
            account_mcp_service=execution.application.account_mcp,
        )
        launch = TurnLaunch(
            delivery_id=claim.delivery.id, agent_thread_id=prepared["thread_id"],
            context_segment_id=segment_id, session_id=session.id, turn_id=turn.id,
        )
        await conn.execute(update(segments).where(segments.c.id == segment_id).values(
            session_id=session.id,
        ))
        changed = await conn.execute(update(continuations).where(
            continuations.c.delivery_id == claim.delivery.id,
            continuations.c.consumer_state == "reserved",
            continuations.c.consumer_revision == row["consumer_revision"],
            continuations.c.consumer_turn_id.is_(None),
        ).values(consumer_state="admitted", consumer_revision=row["consumer_revision"] + 1,
                 consumer_session_id=session.id, consumer_turn_id=turn.id,
                 consumer_launch=launch.model_dump(mode="json"),
                 consumer_projection_hash=fingerprint(text), updated_at=time.time()))
        if changed.rowcount != 1:
            raise ServiceError("revision_conflict")
        await conn.execute(update(threads).where(threads.c.id == prepared["thread_id"]).values(
            current_segment_id=segment_id, generation=segment["generation"],
            preparing_delivery_id=None, preparing_epoch=None, preparing_until=None,
        ))
        await execution.collaboration.repository.event_in_transaction(
            conn, claim.delivery.conversation_id, "delivery.consumer_admitted",
            {"delivery_id": claim.delivery.id, "source_turn_id": phase["turn_id"],
             "turn_id": turn.id, "segment_id": segment_id},
        )
        await execution._check_grant_chain(conn, grant)
        return launch

    async def confirm() -> TurnLaunch | None:
        async def read(conn: AsyncConnection) -> TurnLaunch | None:
            claim = await execution._binding_claim(conn, initial_claim)
            await execution.deliveries._owned(conn, claim)
            phase = await phases.current(conn, claim.delivery.id)
            if phase is None or phase["phase"] != 2:
                return None
            return cast(TurnLaunch, await execution._launch_in_transaction(conn, phase))
        return cast(TurnLaunch | None, await execution.store.work_read(read))

    async with session_service._input_lock:
        launch = await execution.store.work_write(admit, confirm)
    execution.application.service.slot_changed.set()
    return cast(TurnLaunch, launch)


async def _none() -> None:
    return None
