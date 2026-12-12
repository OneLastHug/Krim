"""Application-owned dispatcher over the existing Session/Run execution loop."""

from __future__ import annotations

import asyncio
import logging
import time
from functools import partial
from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    DeliveryClaim,
    DeliveryIntent,
    DeliveryTerminal,
    GrantContext,
    MessageOrigin,
    MessageRequest,
    TextBlock,
)
from krim_agent.context import builder
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.runtime.lifecycle import attach_lifecycle
from krim_agent.sessions.types import TurnView
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import execution_deliveries as executions
from krim_agent.storage.collaboration_models import (
    collab_conversations,
    collab_deliveries,
    collab_events,
    collab_messages,
)

from . import phases
from .authority import _COMPLETION, CompletionPermit
from .binding import BindingMixin
from .work_mode_lifecycle import WorkModeLifecycleMixin
from .workspace_consumer import WorkspaceConsumerMixin

logger = logging.getLogger(__name__)
_SUPERVISOR_RECHECK_SECONDS = 0.5
_SUPERVISOR_ACTIVE_RECHECK_SECONDS = 2.0


class ExecutionService(WorkspaceConsumerMixin, WorkModeLifecycleMixin, BindingMixin):
    def __init__(self, collaboration: Any) -> None:
        self.collaboration = collaboration
        self.application = collaboration.application
        self.store = collaboration.store
        self.messages = collaboration.messages
        self.deliveries = collaboration.deliveries
        self.deliveries.terminal_hook = self.queue_failure_notice
        self.deliveries.control_hook = self._check_delivery_controller
        self.authorizer = collaboration.authorizer
        # C0 injects the real bootstrap receipt, stop proof and action-run host.
        self.workspace_host: Any | None = None
        self.child_workspaces: Any | None = None
        # 执行环境不再由本服务固定：每个 delivery 经宿主解析器按项目与授权决定。
        self.closed = False
        self.failure: str | None = None
        self.worker_id = "peer-dispatch"
        self.lease_seconds = collaboration.configuration.delivery_lease_seconds
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self._run_wakes: dict[str, asyncio.Event] = {}
        self._non_peer_runs: set[str] = set()
        self._worker: asyncio.Task[None] | None = None
        self._tick = asyncio.Lock()
        self._lifecycle = asyncio.Lock()
        self._close_task: asyncio.Task[None] | None = None
        self.wake = asyncio.Event()

    async def is_peer_run(self, run_id: str) -> bool:
        """Fast check whether a run belongs to collaboration peer execution (C-P5).

        Non-collaboration solo runs are cached in memory after a single check so
        per-step host_boundary/resume hooks avoid repeated SQLite queries.
        """
        if run_id in self._non_peer_runs:
            return False
        if run_id in self._run_wakes:
            return True

        async def read(conn: AsyncConnection) -> bool:
            return await self._execution_for_run(conn, run_id) is not None

        matched = await self.store.work_read(read)
        if not matched:
            if len(self._non_peer_runs) >= 512:
                self._non_peer_runs.clear()
            self._non_peer_runs.add(run_id)
        return matched

    async def start(self) -> None:
        async with self._lifecycle:
            if self.closed:
                raise ServiceError("closed")
            if self._worker is not None:
                return
            attach_lifecycle(self.application.service, self)
            await self.recover()
            self._worker = asyncio.create_task(self._poll(), name="krim-peer-dispatch")

    async def _poll(self) -> None:
        while not self.closed:
            self.wake.clear()
            try:
                # Drain queued deliveries immediately for instant multi-agent fan-out (C-P1).
                while not self.closed and await self.run_once():
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.failure = error.code if isinstance(error, ServiceError) else "execution_error"
                logger.error("Peer dispatch failed: code=%s type=%s", self.failure,
                             type(error).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=2.0)
            except TimeoutError:
                pass

    async def run_once(self) -> bool:
        if self.closed:
            return False
        async with self._tick:
            await self.reconcile_cancellations()
            await self._reconcile_terminals()
            # Waiting on the same thread/project does not consume an execution
            # slot. The transaction in bind() enforces the durable active limit.
            claim = await self.deliveries.claim(
                self.worker_id,
                now=time.time(),
                lease_seconds=self.lease_seconds,
                exclude_delivery_ids=set(self.tasks),
            )
            if claim is None:
                return False
            identity = claim.delivery.id
            if identity in self.tasks:
                return False
            task = asyncio.create_task(self._supervise(claim), name="krim-peer-" + identity)
            self.tasks[identity] = task
            task.add_done_callback(lambda done: self._done(identity, done))
            return True

    def _done(self, identity: str, task: asyncio.Task[None]) -> None:
        if self.tasks.get(identity) is task:
            self.tasks.pop(identity, None)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                self.failure = error.code if isinstance(error, ServiceError) else "execution_error"
                logger.error("Peer execution failed: code=%s type=%s", self.failure,
                             type(error).__name__)
        self.wake.set()

    async def _save_claim(self, claim: DeliveryClaim) -> None:
        async def save(conn: AsyncConnection) -> bool:
            await self.deliveries._owned(conn, claim)
            await conn.execute(update(executions).where(
                executions.c.delivery_id == claim.delivery.id,
                executions.c.status == "active",
            ).values(claim=claim.model_dump(mode="json")))
            return True
        await self.store.work_write(save, lambda: asyncio.sleep(0, result=None))

    async def queue_failure_notice(self, conn: AsyncConnection, row: Any) -> None:
        if row["status"] != "failed" or row["id"].startswith("peer-notice-"):
            return
        intent = DeliveryIntent.model_validate(row["intent"])
        if intent.grant.requester.kind != "agent":
            return
        message = await conn.scalar(select(collab_messages.c.body).where(
            collab_messages.c.id == row["message_id"],
        ))
        if (message is None or message.get("correlation_id")
                != "peer-task:" + str(message["origin"].get("source_run_id"))):
            return
        try:
            await self._check_grant_chain(conn, intent.grant)
            parent = await self._grant_source_claim(conn, intent.grant)
            parent_row = await self.deliveries._row(conn, parent.delivery.id)
            if parent_row["status"] in {"failed", "cancelled"}:
                return
            await self.authorizer.target(
                parent.delivery.grant, parent.delivery.target, operation="wake", connection=conn,
            )
        except ServiceError as error:
            if error.status not in {401, 403, 404, 409}:
                raise
            await self.collaboration.repository.event_in_transaction(
                conn, intent.conversation_id, "delivery.notice_unavailable",
                {"delivery_id": intent.id, "code": error.code},
            )
            return
        identity = "peer-notice-" + fingerprint({
            "parent": parent.delivery.id, "assignment": intent.message_id,
        })[:48]
        if await conn.scalar(select(collab_deliveries.c.id).where(
            collab_deliveries.c.id == identity,
        )) is not None:
            return
        notice = DeliveryIntent(
            id=identity, message_id=intent.message_id,
            conversation_id=parent.delivery.conversation_id, topic_id=parent.delivery.topic_id,
            target=parent.delivery.target, grant=intent.grant, created_at=time.time(),
        )
        active = await self.deliveries._allowed(conn, notice)
        if not active:
            notice = notice.model_copy(update={"status": "held"})
        await conn.execute(insert(collab_deliveries).values(
            id=notice.id, message_id=notice.message_id, conversation_id=notice.conversation_id,
            target_agent_id=notice.target.agent_id, target_version=notice.target.version,
            intent=notice.model_dump(mode="json"), status=notice.status, epoch=0,
            created_at=notice.created_at,
        ))
        cutoff = await conn.scalar(select(collab_conversations.c.message_seq).where(
            collab_conversations.c.id == notice.conversation_id,
        ))
        await self.collaboration.repository.event_in_transaction(
            conn, notice.conversation_id, "delivery.failure_notice",
            {"delivery_id": identity, "parent_delivery_id": parent.delivery.id,
             "parent_message_id": parent.delivery.message_id,
             "child_delivery_id": intent.id, "agent_id": intent.target.agent_id,
             "status": "failed", "code": row["code"], "cutoff_seq": cutoff},
        )

    async def failure_notice_in_transaction(
        self, conn: AsyncConnection, delivery: DeliveryIntent,
    ) -> dict[str, Any] | None:
        if not delivery.id.startswith("peer-notice-"):
            return None
        body = await conn.scalar(select(collab_events.c.body).where(
            collab_events.c.conversation_id == delivery.conversation_id,
            collab_events.c.body["kind"].as_string() == "delivery.failure_notice",
            collab_events.c.body["data"]["delivery_id"].as_string() == delivery.id,
        ))
        if body is None:
            raise ServiceError("permission_denied", 403)
        data = body["data"]
        parent = await self.deliveries._row(conn, data["parent_delivery_id"])
        if parent["status"] in {"failed", "cancelled"}:
            raise ServiceError("cancelled")
        child = await self.deliveries._row(conn, data["child_delivery_id"])
        source = DeliveryIntent.model_validate(parent["intent"])
        child_intent = DeliveryIntent.model_validate(child["intent"])
        origin = await self._grant_source_claim(conn, delivery.grant)
        if (source.message_id != data["parent_message_id"] or source.target != delivery.target
                or child_intent.message_id != delivery.message_id
                or child_intent.grant.context_key() != delivery.grant.context_key()
                or origin.delivery.id != parent["id"]
                or child["status"] != "failed"
                or child["conversation_id"] != delivery.conversation_id
                or parent["conversation_id"] != delivery.conversation_id
                or data["agent_id"] != child["target_agent_id"]
                or data["code"] != child["code"]
                or type(data["cutoff_seq"]) is not int or data["cutoff_seq"] < 1
                or child["intent"]["grant"]["requester"]["id"] != delivery.target.agent_id):
            raise ServiceError("permission_denied", 403)
        results = (await conn.execute(select(
            collab_deliveries.c.id, collab_deliveries.c.target_agent_id,
            collab_deliveries.c.status, collab_deliveries.c.code,
        ).where(
            collab_deliveries.c.message_id == delivery.message_id,
            collab_deliveries.c.target_agent_id != delivery.target.agent_id,
        ).order_by(collab_deliveries.c.created_at).limit(100))).mappings().all()
        data = {**data, "results": [{
            "delivery_id": result["id"], "agent_id": result["target_agent_id"],
            "status": result["status"], "code": result["code"],
        } for result in results]}
        data["cutoff_seq"] = await conn.scalar(select(collab_conversations.c.message_seq).where(
            collab_conversations.c.id == delivery.conversation_id,
        ))
        return dict(data)

    async def _supervise(self, claim: DeliveryClaim) -> None:
        launch = None
        bound_run_id: str | None = None
        wake = asyncio.Event()
        try:
            while not self.closed:
                # A signal arriving during the durable read must survive until
                # the wait. The signal itself never authorizes a transition.
                wake.clear()
                if claim.expires_at - time.time() <= self.lease_seconds / 2:
                    claim = await self.deliveries.renew(claim, lease_seconds=self.lease_seconds)
                    await self._save_claim(claim)
                if launch is None:
                    try:
                        launch = await self.bind(claim)
                        claim = await self._refresh_binding_claim(claim)
                    except ServiceError as error:
                        if error.code != "capacity":
                            raise
                        claim = await self._refresh_binding_claim(claim)
                        await self._wait_for_recheck(wake, claim)
                        continue
                turn = await self._owned_turn(claim, launch.turn_id)
                if turn.run_id is not None and turn.run_id != bound_run_id:
                    if bound_run_id is not None and self._run_wakes.get(bound_run_id) is wake:
                        del self._run_wakes[bound_run_id]
                    bound_run_id = turn.run_id
                    self._run_wakes[bound_run_id] = wake
                    # _bind_run rechecks the lease in its write transaction.
                    await self._bind_run(claim, bound_run_id)
                if turn.status not in {"queued", "running"}:
                    advanced = await self._advance_work_mode(claim, turn)
                    if advanced is not None:
                        claim = await self._refresh_binding_claim(claim)
                        launch = advanced
                        continue
                    if turn.status == "completed" and await self._wants_consumer_phase(claim):
                        from .consumer_binding import bind_workspace_consumer

                        try:
                            advanced = await self._with_preparation_lease(
                                claim, partial(bind_workspace_consumer, self, claim),
                            )
                            claim = await self._refresh_binding_claim(claim)
                        except ServiceError as error:
                            if error.code not in {"workspace_busy", "capacity"}:
                                raise
                            claim = await self._refresh_binding_claim(claim)
                            await self._wait_for_recheck(wake, claim)
                            continue
                        if advanced is not None and advanced.turn_id != turn.id:
                            launch = advanced
                            continue
                    await self._complete(claim, turn)
                    return
                await self._wait_for_recheck(wake, claim, active=bound_run_id is not None)
        except ServiceError as error:
            if error.code in {"permission_denied", "unauthorized", "revision_conflict",
                              "not_found", "cancelled", "closed", "target_binding_changed",
                              "context_binding_changed"}:
                if await self._fence_delivery(claim.delivery.id, error.code, claim=claim):
                    await self._cancel_execution(claim.delivery.id)
                return
            if error.code == "storage_unavailable":
                raise
            # Converge deterministic / environment / post-launch failures into
            # terminal `failed` instead of looping every 30s lease expiry (C-B1, C-B7).
            await self._fail_delivery(claim, error.code)
            return
        except Exception as error:
            logger.error(
                "Peer delivery supervisor crashed: delivery=%s type=%s",
                claim.delivery.id,
                type(error).__name__,
            )
            await self._fail_delivery(claim, "execution_error")
            return
        finally:
            if bound_run_id is not None and self._run_wakes.get(bound_run_id) is wake:
                del self._run_wakes[bound_run_id]

    async def _wants_consumer_phase(self, claim: DeliveryClaim) -> bool:
        """Adaptive mode stays single-Session (no Phase 2); legacy auto/isolated retains it."""
        if getattr(self.collaboration.configuration, "default_work_mode", "auto") != "adaptive":
            return True

        async def read(conn: AsyncConnection) -> bool:
            selection = await self._workspace_lifecycle().selection(
                conn,
                claim.delivery.grant,
                claim.delivery.conversation_id,
                claim.delivery.target.agent_id,
            )
            return selection is not None and selection.request.mode == "auto"

        return await self.store.work_read(read)

    async def _fail_delivery(self, claim: DeliveryClaim, code: str) -> None:
        try:
            await self.deliveries.finish(claim, "failed", code=code)
        except ServiceError:
            await self._fence_delivery(claim.delivery.id, code, claim=claim)
        try:
            async def mark(conn: AsyncConnection) -> bool:
                await conn.execute(
                    update(executions)
                    .where(
                        executions.c.delivery_id == claim.delivery.id,
                        executions.c.status == "active",
                    )
                    .values(status="failed")
                )
                return True

            await self.store.work_write(mark, lambda: asyncio.sleep(0, result=None))
        except Exception:
            pass

    async def _advance_work_mode(self, claim: DeliveryClaim, turn: Any) -> Any:
        from krim_agent.storage.collaboration_execution_models import execution_continuations

        async def read(conn: AsyncConnection) -> Any:
            await self.deliveries._owned(conn, claim)
            current = await phases.current(conn, claim.delivery.id)
            if current is None or current["phase"] != 0 or current["turn_id"] != turn.id:
                return None
            return (await conn.execute(select(execution_continuations).where(
                execution_continuations.c.delivery_id == claim.delivery.id,
            ))).mappings().one_or_none()

        record = await self.store.work_read(read)
        if (record is None or record["state"] in {"planning", "execution"}
                or record["planner"] == {}):
            return None
        if record["state"] != "boundary_closed":
            raise ServiceError(record["code"] or "execution_unknown")
        return await self.bind(claim, continuation=True)

    async def _wait_for_recheck(
        self, wake: asyncio.Event, claim: DeliveryClaim, *, active: bool = False,
    ) -> None:
        # Bound runs have lifecycle signals. Keep a slower fallback for durable
        # changes with no local signal; queued Turns still need admission polling.
        interval = (_SUPERVISOR_ACTIVE_RECHECK_SECONDS if active
                    else _SUPERVISOR_RECHECK_SECONDS)
        until_renewal = claim.expires_at - time.time() - self.lease_seconds / 2
        if until_renewal <= 0:
            return
        try:
            async with asyncio.timeout(min(interval, until_renewal)):
                await wake.wait()
        except TimeoutError:
            pass

    async def _owned_turn(self, claim: DeliveryClaim, turn_id: str) -> TurnView:
        async def read(conn: AsyncConnection) -> TurnView:
            turn = session_sql.turn_view(await session_sql.turn_row(conn, turn_id))
            await self._owned_execution(conn, claim)
            current = await phases.current(conn, claim.delivery.id)
            if current is None or current["turn_id"] != turn_id:
                raise ServiceError("revision_conflict")
            return turn
        return await self.store.work_read(read)

    async def _check_owned(self, claim: DeliveryClaim) -> None:
        async def read(conn: AsyncConnection) -> None:
            await self._owned_execution(conn, claim)
        await self.store.work_read(read)

    async def _owned_execution(self, conn: AsyncConnection, claim: DeliveryClaim) -> Any:
        execution = await phases.current(conn, claim.delivery.id)
        if execution is None:
            raise ServiceError("facts_corrupt")
        saved = DeliveryClaim.model_validate(execution["claim"])
        if saved.epoch != claim.epoch or saved.worker_id != claim.worker_id:
            raise ServiceError("revision_conflict")
        return await self._authority(conn, execution)

    async def _bind_run(self, claim: DeliveryClaim, run_id: str) -> None:
        async def save(conn: AsyncConnection) -> bool:
            await self.deliveries._owned(conn, claim)
            current = await phases.current(conn, claim.delivery.id)
            if current is None:
                raise ServiceError("facts_corrupt")
            await phases.bind_run(conn, current, run_id)
            return True
        await self.store.work_write(save, lambda: asyncio.sleep(0, result=None))

    async def _complete(self, claim: DeliveryClaim, turn: Any) -> None:
        status: DeliveryTerminal = "completed" if turn.status == "completed" else (
            "cancelled" if turn.status == "cancelled" else "failed"
        )
        await self._check_owned(claim)
        code = turn.code
        if status == "completed":
            from krim_agent.storage.collaboration_execution_models import execution_continuations

            async def missing_choice(conn: AsyncConnection) -> bool:
                phase = await phases.current(conn, claim.delivery.id)
                if phase is None or phase["phase"] != 0 or phase["turn_id"] != turn.id:
                    return False
                row = (await conn.execute(select(execution_continuations).where(
                    execution_continuations.c.delivery_id == claim.delivery.id,
                ))).mappings().first()
                return bool(row is not None and row["state"] == "planning"
                            and row["planner"].get("format") == "peer-work-mode-planning/1")

            if await self.store.work_read(missing_choice):
                status, code = "failed", "work_mode_selection_required"
        reply_id = None
        if status == "completed" and turn.run_id is not None:
            # Skip duplicate auto-reply if the agent already posted a reply via collab_send (C-B10).
            already_posted = await self._run_already_published(
                turn.run_id,
                claim.delivery.conversation_id,
                claim.delivery.topic_id,
                addressed_message_id=claim.delivery.message_id,
            )
            snapshot = await self.store.snapshot(turn.run_id)
            transcript = builder.transcript(snapshot)
            text = next((item.content for item in reversed(transcript)
                         if item.role == "assistant" and not item.tool_calls), "")
            if text.strip() and not already_posted:
                if len(text) > 260_000:
                    text = text[:259_960] + "\n\n...(回复超出长度上限已截断)"
                if claim.expires_at - time.time() < 10.0:
                    claim = await self.deliveries.renew(claim, lease_seconds=self.lease_seconds)
                    await self._save_claim(claim)
                current = asyncio.current_task()
                if current is None:
                    raise ServiceError("permission_denied", 403)
                permit = CompletionPermit(
                    self, turn.run_id, claim.delivery.id, claim.epoch, current,
                )
                token = _COMPLETION.set(permit)
                try:
                    grant = await self.peer_grant(turn.run_id)
                    accepted = await self.messages.accept(
                        MessageRequest(
                            request_key="reply-" + claim.delivery.id,
                            conversation_id=claim.delivery.conversation_id,
                            topic_id=claim.delivery.topic_id,
                            content=(TextBlock(text=text),),
                            reply_to=claim.delivery.message_id,
                        ), sender=grant.requester,
                        origin=MessageOrigin(source="agent", source_run_id=turn.run_id),
                        grant=grant,
                    )
                    reply_id = accepted.message.id
                finally:
                    permit.active = False
                    _COMPLETION.reset(token)
        if claim.expires_at - time.time() < 5.0:
            try:
                claim = await self.deliveries.renew(claim, lease_seconds=self.lease_seconds)
                await self._save_claim(claim)
            except ServiceError:
                pass
        await self.deliveries.finish(claim, status, code=code, reply_message_id=reply_id)

        async def save(conn: AsyncConnection) -> bool:
            await conn.execute(update(executions).where(
                executions.c.delivery_id == claim.delivery.id,
            ).values(status=status, reply_message_id=reply_id))
            from krim_agent.storage.collaboration_execution_models import execution_continuations

            await conn.execute(update(execution_continuations).where(
                execution_continuations.c.delivery_id == claim.delivery.id,
                execution_continuations.c.consumer_turn_id == turn.id,
            ).values(consumer_state="completed" if status == "completed" else "blocked",
                     consumer_revision=execution_continuations.c.consumer_revision + 1,
                     updated_at=time.time()))
            return True
        await self.store.work_write(save, lambda: asyncio.sleep(0, result=None))

    async def _fence_delivery(
        self, delivery_id: str, code: str = "cancelled", *, claim: DeliveryClaim | None = None,
    ) -> bool:
        async def fence(conn: AsyncConnection) -> bool:
            row = (await conn.execute(select(collab_deliveries).where(
                collab_deliveries.c.id == delivery_id,
            ))).mappings().one()
            if claim is not None and (
                row["epoch"] != claim.epoch or row["worker_id"] != claim.worker_id
            ):
                return bool(row["status"] == "cancelled")
            if row["status"] not in {"completed", "failed", "cancelled"}:
                await conn.execute(update(collab_deliveries).where(
                    collab_deliveries.c.id == delivery_id,
                ).values(status="cancelled", epoch=row["epoch"] + 1,
                         worker_id=None, expires_at=None, code=code))
                await self.collaboration.repository.event_in_transaction(
                    conn, row["conversation_id"], "delivery.cancelled",
                    {"delivery_id": delivery_id, "code": code},
                )
            return bool(row["status"] not in {"completed", "failed"})
        return await self.store.work_write(fence, lambda: asyncio.sleep(0, result=None))

    async def _cancel_execution(self, delivery_id: str) -> None:
        async def read(conn: AsyncConnection) -> Any:
            return (await conn.execute(select(executions).where(
                executions.c.delivery_id == delivery_id,
            ))).mappings().first()
        execution = await self.store.work_read(read)
        if execution is None or execution["cancel_applied"]:
            return
        if execution["status"] == "completed":
            return
        # Cancel queued input under the same input fence as SessionService. If
        # dispatcher already admitted a Run, join it through real RunService.cancel.
        session_service = self.application.sessions
        if session_service is None:
            raise ServiceError("closed")
        history = await self.store.work_read(lambda conn: phases.history(conn, delivery_id))
        for phase in history:
            async with session_service._input_lock:
                await session_sql.fail_queued(self.store, phase["turn_id"], "cancelled",
                                              status="cancelled")
            turn = await session_sql.get_turn(self.store, phase["turn_id"])
            if turn.run_id is not None:
                await self.application.service.cancel(turn.run_id)
        async def save(conn: AsyncConnection) -> bool:
            from krim_agent.storage.collaboration_execution_models import execution_continuations

            await conn.execute(update(executions).where(
                executions.c.delivery_id == delivery_id,
            ).values(status="cancelled", cancel_applied=1))
            await conn.execute(update(execution_continuations).where(
                execution_continuations.c.delivery_id == delivery_id,
            ).values(state="cancelled", code="cancelled", updated_at=time.time()))
            await conn.execute(update(execution_continuations).where(
                execution_continuations.c.delivery_id == delivery_id,
                execution_continuations.c.consumer_state.is_not(None),
            ).values(consumer_state="cancelled",
                     consumer_revision=execution_continuations.c.consumer_revision + 1))
            return True
        await self.store.work_write(save, lambda: asyncio.sleep(0, result=None))

    async def reconcile_cancellations(self) -> None:
        async def read(conn: AsyncConnection) -> list[str]:
            return list((await conn.execute(select(executions.c.delivery_id).join(
                collab_deliveries, executions.c.delivery_id == collab_deliveries.c.id,
            ).where(executions.c.cancel_applied == 0,
                    collab_deliveries.c.status == "cancelled"))).scalars())
        for identity in await self.store.work_read(read):
            await self._cancel_execution(identity)

    async def _run_already_published(
        self,
        run_id: str,
        conversation_id: str,
        topic_id: str | None,
        *,
        addressed_message_id: str | None = None,
    ) -> bool:
        from krim_agent.storage.collaboration_execution_models import execution_publications

        async def read(conn: AsyncConnection) -> bool:
            rows = (
                await conn.execute(
                    select(execution_publications.c.request).where(
                        execution_publications.c.run_id == run_id,
                    ).limit(20)
                )
            ).scalars().all()
            for req in rows:
                if not isinstance(req, dict):
                    continue
                if (
                    req.get("conversation_id") != conversation_id
                    or req.get("topic_id") != topic_id
                ):
                    continue
                audience = req.get("audience")
                kind = audience.get("kind") if isinstance(audience, dict) else None
                if kind in {None, "none", "all"} or (
                    addressed_message_id is not None
                    and req.get("reply_to") == addressed_message_id
                ):
                    return True
            return False

        return await self.store.work_read(read)

    async def _reconcile_terminals(self) -> None:
        async def has_pending(conn: AsyncConnection) -> bool:
            found = await conn.scalar(
                select(executions.c.delivery_id)
                .join(collab_deliveries, executions.c.delivery_id == collab_deliveries.c.id)
                .where(
                    executions.c.status == "active",
                    collab_deliveries.c.status.in_(("completed", "failed")),
                )
                .limit(1)
            )
            return found is not None

        if not await self.store.work_read(has_pending):
            return

        async def reconcile(conn: AsyncConnection) -> bool:
            rows = (await conn.execute(select(
                executions.c.delivery_id, collab_deliveries.c.status,
                collab_deliveries.c.reply_message_id,
            ).join(collab_deliveries, executions.c.delivery_id == collab_deliveries.c.id).where(
                executions.c.status == "active",
                collab_deliveries.c.status.in_(("completed", "failed")),
            ))).mappings().all()
            for row in rows:
                await conn.execute(update(executions).where(
                    executions.c.delivery_id == row["delivery_id"],
                ).values(status=row["status"], reply_message_id=row["reply_message_id"]))
            return True
        await self.store.work_write(reconcile, lambda: asyncio.sleep(0, result=None))

    async def recover(self) -> None:
        """Reattach supervisors to existing Turns; never replay a model request."""
        await self.reconcile_cancellations()
        await self._reconcile_terminals()

        async def read(conn: AsyncConnection) -> list[Any]:
            return list((await conn.execute(select(executions).where(
                executions.c.status == "active",
            ))).mappings())
        for row in await self.store.work_read(read):
            claim = DeliveryClaim.model_validate(row["claim"])
            if claim.expires_at <= time.time() or row["delivery_id"] in self.tasks:
                # S1 reclaims expired leases. bind() then reuses the same Turn.
                continue
            try:
                await self._check_owned(claim)
            except ServiceError as error:
                if error.code not in {"permission_denied", "unauthorized", "revision_conflict",
                                      "environment_binding_changed", "environment_not_ready",
                                      "environment_not_prepared", "environment_not_configured",
                                      "environment_project_not_ready"}:
                    raise
                if await self._fence_delivery(claim.delivery.id, error.code, claim=claim):
                    await self._cancel_execution(claim.delivery.id)
                continue
            task = asyncio.create_task(self._supervise(claim), name="krim-peer-recover")
            self.tasks[claim.delivery.id] = task
            def finished(done: asyncio.Task[None], identity: str = claim.delivery.id) -> None:
                self._done(identity, done)
            task.add_done_callback(finished)

    async def stop_delivery(self, grant: GrantContext, delivery_id: str) -> None:
        await self.deliveries.cancel(grant, delivery_id)
        await self._cancel_execution(delivery_id)
        self.wake.set()

    async def stop_self(self, run_id: str) -> None:
        async def read(conn: AsyncConnection) -> str:
            execution = await self._execution_for_run(conn, run_id)
            if execution is None:
                raise ServiceError("permission_denied", 403)
            self._producer_fence(run_id, execution["delivery_id"], completion=False)
            return str(execution["delivery_id"])
        identity = await self.store.work_read(read)
        await self._fence_delivery(identity)
        # Joining one's own producer deadlocks; dispatch observes this durable
        # cancellation and invokes external RunService.cancel after tool return.
        self.wake.set()

    def _wake_run(self, run_id: str) -> None:
        wake = self._run_wakes.get(run_id)
        if wake is not None:
            wake.set()
        self.wake.set()

    async def on_settled(self, run_id: str, status: str, code: str | None) -> None:
        await self.settle_workspace_preparation(run_id)
        self._wake_run(run_id)

    async def on_cancelled(self, run_id: str) -> None:
        await self.settle_workspace_preparation(run_id)
        self._wake_run(run_id)

    async def on_stopping(self, run_id: str) -> None:
        self._wake_run(run_id)

    async def close(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        async with self._lifecycle:
            self.closed = True
            worker = self._worker
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        # Persist a fence before cancelling supervisors; cancellation cannot be
        # mistaken for a retriable claim that starts another Turn on restart.
        async def read(conn: AsyncConnection) -> list[str]:
            return list((await conn.execute(select(executions.c.delivery_id).where(
                executions.c.status == "active",
            ))).scalars())
        identities = set(await self.store.work_read(read)) | set(self.tasks)
        for identity in identities:
            await self._fence_delivery(identity)
        tasks = tuple(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for identity in identities:
            await self._cancel_execution(identity)
