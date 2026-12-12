"""Durable at-least-once delivery queue with fenced, immutable Turn bindings.

An expired delivery can be reclaimed, but its recorded launch is never cleared.
Reclaiming therefore recovers the same Turn rather than repeating model/tools.
The host must insert the Turn and bind its identity in one database transaction.
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    TERMINAL_DELIVERIES,
    DeliveryClaim,
    DeliveryIntent,
    DeliveryTerminal,
    GrantContext,
    ParticipantRef,
    TurnLaunch,
)
from krim_agent.collaboration.ports import CollaborationAuthorizer
from krim_agent.collaboration.repository import CollaborationRepository
from krim_agent.contracts import ServiceError
from krim_agent.storage.collaboration_models import (
    collab_agents,
    collab_deliveries,
    collab_messages,
)
from krim_agent.storage.models import sessions, turns

if TYPE_CHECKING:
    from krim_agent.storage.sqlite import SQLiteStore

DENIED = frozenset({"permission_denied", "not_found", "closed"})


def delivery_intent(row: Any) -> DeliveryIntent:
    return DeliveryIntent.model_validate({**row["intent"], "status": row["status"]})


class DeliveryService:
    def __init__(self, store: SQLiteStore, authorizer: CollaborationAuthorizer) -> None:
        self.store = store
        self.authorizer = authorizer
        self.repository = CollaborationRepository(store)
        self.terminal_hook: Any = None
        self.control_hook: Any = None

    async def _allowed(self, conn: AsyncConnection, intent: DeliveryIntent) -> bool:
        await self.repository.check_target_in_transaction(conn, intent.grant, intent.target)
        await self.authorizer.recheck(intent.grant, connection=conn)
        await self.authorizer.target(intent.grant, intent.target, operation="wake", connection=conn)
        member = await self.repository.member_in_transaction(
            conn,
            intent.conversation_id,
            ParticipantRef(kind="agent", id=intent.target.agent_id),
        )
        status = await conn.scalar(
            select(collab_agents.c.status).where(
                collab_agents.c.id == intent.target.agent_id,
            )
        )
        return member["status"] == "active" and status == "active"

    async def claim(
        self,
        worker_id: str,
        *,
        now: float,
        lease_seconds: float,
        exclude_delivery_ids: set[str] | frozenset[str] = frozenset(),
    ) -> DeliveryClaim | None:
        if (
            not worker_id
            or len(worker_id) > 128
            or any(not (c.isascii() and (c.isalnum() or c in "_.:-")) for c in worker_id)
            or not math.isfinite(now)
            or now < 0
            or not math.isfinite(lease_seconds)
            or lease_seconds <= 0
            or not math.isfinite(now + lease_seconds)
        ):
            raise ServiceError("invalid_input", 422)

        # Fast work_read pre-check avoids acquiring SQLite write lock when idle (C-P1).
        async def has_candidates(conn: AsyncConnection) -> bool:
            cond = or_(
                collab_deliveries.c.status.in_(("queued", "held")),
                (collab_deliveries.c.status == "running")
                & (collab_deliveries.c.expires_at <= now),
            )
            query = select(collab_deliveries.c.id).where(cond)
            if exclude_delivery_ids:
                query = query.where(collab_deliveries.c.id.not_in(exclude_delivery_ids))
            return (await conn.scalar(query.limit(1))) is not None

        if not await self.store.work_read(has_candidates):
            return None
        selected: DeliveryClaim | None = None

        async def operation(conn: AsyncConnection) -> DeliveryClaim | None:
            nonlocal selected
            # Store serializes writers. The predicate still fences stale row snapshots.
            query = select(collab_deliveries).where(
                or_(
                    collab_deliveries.c.status.in_(("queued", "held")),
                    (collab_deliveries.c.status == "running")
                    & (collab_deliveries.c.expires_at <= now),
                ),
            )
            if exclude_delivery_ids:
                query = query.where(collab_deliveries.c.id.not_in(exclude_delivery_ids))
            rows = (
                (
                    await conn.execute(
                        query.order_by(collab_deliveries.c.created_at, collab_deliveries.c.id)
                    )
                )
                .mappings()
                .all()
            )
            for row in rows:
                intent = delivery_intent(row)
                try:
                    runnable = await self._allowed(conn, intent)
                except ServiceError as error:
                    if error.code not in DENIED:
                        raise
                    await conn.execute(
                        update(collab_deliveries)
                        .where(
                            collab_deliveries.c.id == row["id"],
                            collab_deliveries.c.epoch == row["epoch"],
                        )
                        .values(
                            status="cancelled",
                            worker_id=None,
                            expires_at=None,
                            epoch=row["epoch"] + 1,
                            code=error.code,
                        )
                    )
                    await self.repository.event_in_transaction(
                        conn,
                        row["conversation_id"],
                        "delivery.cancelled",
                        {"delivery_id": row["id"], "code": error.code},
                    )
                    continue
                if not runnable:
                    # Avoid redundant UPDATE writes when already held (C-P1).
                    if row["status"] != "held":
                        await conn.execute(
                            update(collab_deliveries)
                            .where(
                                collab_deliveries.c.id == row["id"],
                                collab_deliveries.c.epoch == row["epoch"],
                            )
                            .values(status="held", worker_id=None, expires_at=None)
                        )
                    continue
                epoch = row["epoch"] + 1
                await conn.execute(
                    update(collab_deliveries)
                    .where(
                        collab_deliveries.c.id == row["id"],
                        collab_deliveries.c.epoch == row["epoch"],
                    )
                    .values(
                        status="running",
                        worker_id=worker_id,
                        epoch=epoch,
                        expires_at=now + lease_seconds,
                    )
                )
                selected = DeliveryClaim(
                    delivery=intent.model_copy(update={"status": "running"}),
                    worker_id=worker_id,
                    epoch=epoch,
                    expires_at=now + lease_seconds,
                )
                await self.repository.event_in_transaction(
                    conn,
                    row["conversation_id"],
                    "delivery.claimed",
                    {"delivery_id": row["id"], "epoch": epoch},
                )
                return selected
            return None

        async def confirm() -> DeliveryClaim | None:
            if selected is None:
                return None

            async def read(conn: AsyncConnection) -> DeliveryClaim | None:
                row = await self._row(conn, selected.delivery.id)
                if (
                    row["worker_id"] == selected.worker_id
                    and row["epoch"] == selected.epoch
                    and row["expires_at"] == selected.expires_at
                    and row["status"] == "running"
                ):
                    return selected
                return None

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def _row(self, conn: AsyncConnection, delivery_id: str) -> Any:
        row = (
            (
                await conn.execute(
                    select(collab_deliveries).where(
                        collab_deliveries.c.id == delivery_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ServiceError("not_found", 404)
        return row

    async def _owned(
        self,
        conn: AsyncConnection,
        claim: DeliveryClaim,
        *,
        check_expiry: bool = True,
    ) -> Any:
        row = await self._row(conn, claim.delivery.id)
        if (
            row["worker_id"] != claim.worker_id
            or row["epoch"] != claim.epoch
            or row["status"] in TERMINAL_DELIVERIES
            or row["expires_at"] != claim.expires_at
            or (check_expiry and row["expires_at"] <= time.time())
        ):
            raise ServiceError("revision_conflict")
        await self._allowed(conn, delivery_intent(row))
        return row

    async def bind_launch_in_transaction(
        self,
        connection: AsyncConnection,
        claim: DeliveryClaim,
        launch: TurnLaunch,
    ) -> TurnLaunch:
        row = await self._owned(connection, claim)
        if launch.delivery_id != row["id"]:
            raise ServiceError("invalid_input", 422)
        if row["launch"] is not None:
            return TurnLaunch.model_validate(row["launch"])
        if not await self._allowed(connection, delivery_intent(row)):
            raise ServiceError("permission_denied", 403)
        turn = (
            (
                await connection.execute(
                    select(turns).where(
                        turns.c.id == launch.turn_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        session = (
            (
                await connection.execute(
                    select(sessions).where(
                        sessions.c.id == launch.session_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        authority = delivery_intent(row).grant
        if (
            turn is None
            or session is None
            or turn["session_id"] != launch.session_id
            or turn["workspace_id"] != authority.workspace_id
            or turn["owner_id"] != authority.owner_id
            or session["workspace_id"] != authority.workspace_id
            or session["owner_id"] != authority.owner_id
            or (launch.run_id is not None and turn["run_id"] != launch.run_id)
        ):
            raise ServiceError("invalid_input", 422)
        linked = await connection.scalar(
            select(collab_deliveries.c.id).where(
                collab_deliveries.c.launch_turn_id == launch.turn_id,
            )
        )
        if linked is not None:
            raise ServiceError("key_conflict")
        await connection.execute(
            update(collab_deliveries)
            .where(
                collab_deliveries.c.id == row["id"],
                collab_deliveries.c.epoch == claim.epoch,
            )
            .values(launch=launch.model_dump(mode="json"), launch_turn_id=launch.turn_id)
        )
        await self.repository.event_in_transaction(
            connection,
            row["conversation_id"],
            "delivery.launched",
            {
                "delivery_id": row["id"],
                "session_id": launch.session_id,
                "turn_id": launch.turn_id,
                "run_id": launch.run_id,
            },
        )
        return launch

    async def launch(self, delivery_id: str) -> TurnLaunch | None:
        """Internal execution lookup. Public access uses authorized delivery views."""

        async def read(conn: AsyncConnection) -> TurnLaunch | None:
            row = await self._row(conn, delivery_id)
            return TurnLaunch.model_validate(row["launch"]) if row["launch"] is not None else None

        return await self.store.work_read(read)

    async def finish(
        self,
        claim: DeliveryClaim,
        status: DeliveryTerminal,
        *,
        code: str | None = None,
        reply_message_id: str | None = None,
    ) -> None:
        if status not in TERMINAL_DELIVERIES or (code is not None and len(code) > 64):
            raise ServiceError("invalid_input", 422)

        async def applied(conn: AsyncConnection) -> bool:
            row = await self._row(conn, claim.delivery.id)
            return bool(
                row["expires_at"] == claim.expires_at
                and row["epoch"] == claim.epoch
                and row["worker_id"] == claim.worker_id
                and row["status"] == status
                and row["code"] == code
                and row["reply_message_id"] == reply_message_id
            )

        async def operation(conn: AsyncConnection) -> None:
            if await applied(conn):
                return
            row = await self._owned(conn, claim)
            if reply_message_id is not None:
                from krim_agent.collaboration.execution import phases

                current_phase = await phases.current(conn, claim.delivery.id)
                expected_run = (current_phase["run_id"] if current_phase is not None else
                                (row["launch"] or {}).get("run_id"))
                reply = (
                    (
                        await conn.execute(
                            select(collab_messages).where(
                                collab_messages.c.id == reply_message_id,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if (
                    reply is None
                    or reply["conversation_id"] != row["conversation_id"]
                    or reply["body"]["topic_id"] != row["intent"]["topic_id"]
                    or reply["body"]["output_audience"] != row["intent"]["grant"]["output_audience"]
                    or (
                        expected_run is not None
                        and reply["body"]["origin"].get("source_run_id") != expected_run
                    )
                    or reply["body"]["sender"]
                    != {
                        "kind": "agent",
                        "id": row["target_agent_id"],
                        "installation_id": None,
                    }
                ):
                    raise ServiceError("invalid_input", 422)
            await conn.execute(
                update(collab_deliveries)
                .where(
                    collab_deliveries.c.id == row["id"],
                    collab_deliveries.c.epoch == claim.epoch,
                )
                .values(status=status, code=code, reply_message_id=reply_message_id)
            )
            await self.repository.event_in_transaction(
                conn,
                row["conversation_id"],
                f"delivery.{status}",
                {"delivery_id": row["id"], "code": code},
            )
            if self.terminal_hook is not None:
                await self.terminal_hook(conn, {**row, "status": status, "code": code})

        async def confirm() -> bool | None:
            return True if await self.store.work_read(applied) else None

        await self.store.work_write(operation, confirm)

    async def release(self, claim: DeliveryClaim, *, held: bool = False) -> None:
        async def operation(conn: AsyncConnection) -> None:
            row = await self._owned(conn, claim)
            await conn.execute(
                update(collab_deliveries)
                .where(
                    collab_deliveries.c.id == row["id"],
                    collab_deliveries.c.epoch == claim.epoch,
                )
                .values(
                    status="held" if held else "queued",
                    worker_id=None,
                    expires_at=None,
                    epoch=claim.epoch + 1,
                )
            )
            await self.repository.event_in_transaction(
                conn,
                row["conversation_id"],
                "delivery.released",
                {"delivery_id": row["id"]},
            )

        async def confirm() -> bool | None:
            async def read(conn: AsyncConnection) -> bool | None:
                row = await self._row(conn, claim.delivery.id)
                return (
                    True
                    if (
                        row["epoch"] == claim.epoch + 1
                        and row["worker_id"] is None
                        and row["status"] == ("held" if held else "queued")
                    )
                    else None
                )

            return await self.store.work_read(read)

        await self.store.work_write(operation, confirm)

    async def renew(self, claim: DeliveryClaim, *, lease_seconds: float) -> DeliveryClaim:
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ServiceError("invalid_input", 422)
        renewed = claim.model_copy(update={"expires_at": time.time() + lease_seconds})

        async def operation(conn: AsyncConnection) -> DeliveryClaim:
            await self._owned(conn, claim)
            await conn.execute(
                update(collab_deliveries)
                .where(
                    collab_deliveries.c.id == claim.delivery.id,
                    collab_deliveries.c.epoch == claim.epoch,
                )
                .values(expires_at=renewed.expires_at)
            )
            if self.store.schema_version >= 25:
                from krim_agent.storage.collaboration_execution_models import execution_threads

                await conn.execute(update(execution_threads).where(
                    execution_threads.c.preparing_delivery_id == claim.delivery.id,
                    execution_threads.c.preparing_epoch == claim.epoch,
                ).values(preparing_until=renewed.expires_at))
            return renewed

        async def confirm() -> DeliveryClaim | None:
            async def read(conn: AsyncConnection) -> DeliveryClaim | None:
                row = await self._row(conn, claim.delivery.id)
                return (
                    renewed
                    if (
                        row["worker_id"] == claim.worker_id
                        and row["epoch"] == claim.epoch
                        and row["expires_at"] == renewed.expires_at
                    )
                    else None
                )

            return await self.store.work_read(read)

        return await self.store.work_write(operation, confirm)

    async def set_waiting(
        self,
        claim: DeliveryClaim,
        status: Literal["waiting_input", "waiting_child", "waiting_resource"],
    ) -> None:
        if status not in {"waiting_input", "waiting_child", "waiting_resource"}:
            raise ServiceError("invalid_input", 422)

        async def operation(conn: AsyncConnection) -> None:
            row = await self._owned(conn, claim)
            if row["launch"] is None:
                raise ServiceError("invalid_input", 422)
            await conn.execute(
                update(collab_deliveries)
                .where(
                    collab_deliveries.c.id == row["id"],
                )
                .values(status=status)
            )
            await self.repository.event_in_transaction(
                conn,
                row["conversation_id"],
                f"delivery.{status}",
                {"delivery_id": row["id"]},
            )

        async def confirm() -> bool | None:
            async def read(conn: AsyncConnection) -> bool | None:
                row = await self._row(conn, claim.delivery.id)
                return (
                    True
                    if (
                        row["epoch"] == claim.epoch
                        and row["worker_id"] == claim.worker_id
                        and row["status"] == status
                    )
                    else None
                )

            return await self.store.work_read(read)

        await self.store.work_write(operation, confirm)

    async def resume(self, delivery_id: str) -> None:
        """Host wake hint for a durable parked Turn; does not create or run a Turn."""

        async def operation(conn: AsyncConnection) -> None:
            row = await self._row(conn, delivery_id)
            if row["status"] not in {"waiting_input", "waiting_child", "waiting_resource"}:
                raise ServiceError("revision_conflict")
            runnable = await self._allowed(conn, delivery_intent(row))
            await conn.execute(
                update(collab_deliveries)
                .where(
                    collab_deliveries.c.id == delivery_id,
                )
                .values(
                    status="queued" if runnable else "held",
                    worker_id=None,
                    expires_at=None,
                    epoch=row["epoch"] + 1,
                )
            )
            await self.repository.event_in_transaction(
                conn,
                row["conversation_id"],
                "delivery.resumed",
                {"delivery_id": delivery_id},
            )

        async def confirm() -> bool | None:
            async def read(conn: AsyncConnection) -> bool | None:
                row = await self._row(conn, delivery_id)
                return (
                    True
                    if row["status"] in {"queued", "held"} and row["worker_id"] is None
                    else None
                )

            return await self.store.work_read(read)

        await self.store.work_write(operation, confirm)

    async def cancel(self, grant: GrantContext, delivery_id: str) -> None:
        async def operation(conn: AsyncConnection) -> None:
            await self.repository.check_grant_in_transaction(conn, grant)
            await self.authorizer.recheck(grant, connection=conn)
            row = await self._row(conn, delivery_id)
            if row["conversation_id"] != grant.output_audience.conversation_id:
                raise ServiceError("permission_denied", 403)
            intent = delivery_intent(row)
            # Group management never confers control of another requester's execution.
            if grant.principal != intent.grant.principal:
                raise ServiceError("permission_denied", 403)
            if grant.requester != intent.grant.requester:
                if self.control_hook is None:
                    raise ServiceError("permission_denied", 403)
                await self.control_hook(conn, grant, intent.grant)
            if row["status"] in TERMINAL_DELIVERIES:
                return
            await conn.execute(
                update(collab_deliveries)
                .where(
                    collab_deliveries.c.id == delivery_id,
                )
                .values(status="cancelled", worker_id=None, expires_at=None, epoch=row["epoch"] + 1)
            )
            await self.repository.event_in_transaction(
                conn,
                row["conversation_id"],
                "delivery.cancelled",
                {"delivery_id": delivery_id},
            )

        async def confirm() -> bool | None:
            async def read(conn: AsyncConnection) -> bool | None:
                await self.repository.check_grant_in_transaction(conn, grant)
                row = await self._row(conn, delivery_id)
                return True if row["status"] == "cancelled" else None

            return await self.store.work_read(read)

        await self.store.work_write(operation, confirm)

    async def list(
        self,
        grant: GrantContext,
        *,
        conversation_id: str,
        after_id: str = "",
        limit: int = 100,
    ) -> tuple[dict[str, Any], ...]:
        if not 1 <= limit <= 200:
            raise ServiceError("invalid_input", 422)

        async def read(conn: AsyncConnection) -> tuple[dict[str, Any], ...]:
            await self.repository.check_grant_in_transaction(conn, grant)
            await self.authorizer.recheck(grant, connection=conn)
            if conversation_id != grant.output_audience.conversation_id:
                raise ServiceError("permission_denied", 403)
            member = await self.repository.member_in_transaction(
                conn, conversation_id, grant.requester
            )
            rows = (
                (
                    await conn.execute(
                        select(collab_deliveries)
                        .join(
                            collab_messages,
                            collab_messages.c.id == collab_deliveries.c.message_id,
                        )
                        .where(
                            collab_deliveries.c.conversation_id == conversation_id,
                            collab_deliveries.c.id > after_id,
                            collab_messages.c.body["output_audience"][
                                "visibility_revision"
                            ].as_integer()
                            >= member["joined_visibility_revision"],
                        )
                        .order_by(collab_deliveries.c.id)
                        .limit(limit)
                    )
                )
                .mappings()
                .all()
            )
            # Public status projection intentionally omits grant snapshots and worker ownership.
            from krim_agent.storage.collaboration_execution_models import execution_continuations

            delivery_ids = [row["id"] for row in rows]
            continuations_by_delivery: dict[str, Any] = {}
            if delivery_ids:
                cont_rows = (await conn.execute(select(execution_continuations).where(
                    execution_continuations.c.delivery_id.in_(delivery_ids),
                ))).mappings().all()
                continuations_by_delivery = {c["delivery_id"]: c for c in cont_rows}
            failed_turn_ids = [
                (continuations_by_delivery.get(row["id"]) or {}).get("next_launch") or row["launch"]
                for row in rows
                if row["status"] in {"failed", "cancelled"}
            ]
            turn_id_list = [
                launch["turn_id"] for launch in failed_turn_ids
                if isinstance(launch, dict) and launch.get("turn_id")
            ]
            runs_by_turn: dict[str, str] = {}
            if turn_id_list:
                from krim_agent.storage.models import turns

                turn_rows = (await conn.execute(select(turns.c.id, turns.c.run_id).where(
                    turns.c.id.in_(turn_id_list),
                ))).mappings().all()
                runs_by_turn = {
                    t["id"]: t["run_id"] for t in turn_rows if t["run_id"] is not None
                }

            projected = []
            for row in rows:
                continuation = continuations_by_delivery.get(row["id"])
                next_launch = continuation["next_launch"] if continuation else None
                failure_stage = None
                if row["status"] in {"failed", "cancelled"}:
                    from krim_agent.storage.models import run_events

                    launch = next_launch or row["launch"]
                    failure_stage = "workspace_binding"
                    if launch is not None:
                        run_id = runs_by_turn.get(launch["turn_id"])
                        failure_stage = "execution_admission"
                        if run_id is not None:
                            last_tool = await conn.scalar(select(run_events.c.data).where(
                                run_events.c.run_id == run_id, run_events.c.kind == "tool_end",
                            ).order_by(run_events.c.seq.desc()).limit(1))
                            if last_tool is not None and last_tool.get("status") != "ok":
                                failure_stage = (
                                    "workspace_preparation"
                                    if last_tool.get("host_operation") == "workspace_prepare"
                                    else "tool_authorization"
                                    if last_tool.get("executor_started") is False
                                    else "tool_execution"
                                )
                            elif await conn.scalar(select(run_events.c.seq).where(
                                run_events.c.run_id == run_id, run_events.c.kind == "model_start",
                            ).limit(1)) is not None:
                                failure_stage = "model_execution"
                if row["code"] == "project_service_running":
                    failure_stage = "resource_conflict"
                projected.append({
                    "id": row["id"], "message_id": row["message_id"],
                    "created_at": row["created_at"],
                    "target": row["intent"]["target"], "status": row["status"],
                    "launch": next_launch or row["launch"],
                    **({"planning_launch": row["launch"]} if next_launch else {}),
                    "code": row["code"], "reply_message_id": row["reply_message_id"],
                    **({"failure_stage": "workspace_planning"
                        if row["code"] == "work_mode_selection_required" else failure_stage}
                       if failure_stage is not None else {}),
                })
            return tuple(projected)

        return await self.store.work_read(read)
