"""Durable peer threads and authority segments backed by ordinary Sessions."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, cast

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    AgentVersion,
    DeliveryClaim,
    GrantContext,
    TurnLaunch,
    WorkspaceBinding,
    WorkspaceRequest,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.project_access.policy import resolve_project_access
from krim_agent.runtime.contracts import settled
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import (
    execution_deliveries as executions,
)
from krim_agent.storage.collaboration_execution_models import (
    execution_segments as segments,
)
from krim_agent.storage.collaboration_execution_models import (
    execution_threads as threads,
)
from krim_agent.storage.collaboration_models import (
    collab_agent_versions,
    collab_deliveries,
    collab_messages,
)
from krim_agent.storage.models import sessions, turns
from krim_agent.storage.peer_workspace_models import (
    peer_workspace_actions,
    peer_workspace_preparations,
)

from . import phases
from .authority import AuthorityMixin
from .context_projection import project
from .workspace_contracts import PeerWorkspaceIntent, workspace_copy_id

_WRITABLE_TOOLS = frozenset({
    "write",
    "edit",
    "remove",
    "shell",
    "mkdir",
    "sandbox_write",
    "sandbox_remove",
    "sandbox_mkdir",
    "sandbox_shell",
    "apply_patch",
    "delete_file",
})


def _is_writable_peer(version: AgentVersion, selection: Any | None) -> bool:
    """Return True if this peer role can mutate project files or run shell commands."""
    if selection is not None and getattr(selection.request, "access", "write") == "read":
        return False
    if version.tools is None:
        return True
    return any(name in _WRITABLE_TOOLS or name.startswith("mcp_") for name in version.tools)


async def _has_concurrent_writable_peer(
    conn: AsyncConnection, *, claim: DeliveryClaim, project_id: str,
) -> bool:
    """Detect whether another writable peer is concurrently targeting this project.

    Covers two deterministic concurrency cases:
    1. Same human/agent message addresses >=2 writable peers in parallel.
    2. Another writable peer is already actively running on the same project.
    """
    rows = (
        await conn.execute(
            select(
                collab_deliveries.c.id,
                collab_deliveries.c.message_id,
                collab_deliveries.c.target_agent_id,
                collab_deliveries.c.target_version,
                collab_deliveries.c.status,
                collab_deliveries.c.intent,
            ).where(
                collab_deliveries.c.id != claim.delivery.id,
                collab_deliveries.c.status.in_({
                    "queued",
                    "held",
                    "running",
                    "waiting_input",
                    "waiting_child",
                    "waiting_resource",
                }),
            )
        )
    ).mappings().all()
    candidates: list[tuple[str, int]] = []
    for row in rows:
        intent = row["intent"]
        if not isinstance(intent, dict):
            continue
        grant_doc = intent.get("grant")
        if not isinstance(grant_doc, dict) or grant_doc.get("project_id") != project_id:
            continue
        same_message = row["message_id"] == claim.delivery.message_id
        # Mid-flight intervention checks only active/running peers on the project.
        is_active = row["status"] in {
            "running", "waiting_input", "waiting_child", "waiting_resource",
        }
        if not (is_active or same_message):
            continue
        candidates.append((row["target_agent_id"], row["target_version"]))
    if not candidates:
        return False
    seen: set[tuple[str, int]] = set()
    for agent_id, ver_num in candidates:
        if (agent_id, ver_num) in seen:
            continue
        seen.add((agent_id, ver_num))
        ver_body = await conn.scalar(
            select(collab_agent_versions.c.body).where(
                collab_agent_versions.c.agent_id == agent_id,
                collab_agent_versions.c.version == ver_num,
            )
        )
        if ver_body is None:
            continue
        other = AgentVersion.model_validate(ver_body)
        if _is_writable_peer(other, None):
            return True
    return False


class BindingMixin(AuthorityMixin):
    lease_seconds: float

    async def _binding_claim(
        self, conn: AsyncConnection, claim: DeliveryClaim,
    ) -> DeliveryClaim:
        row = await self.deliveries._row(conn, claim.delivery.id)
        if (row["worker_id"] != claim.worker_id or row["epoch"] != claim.epoch
                or row["expires_at"] is None):
            raise ServiceError("revision_conflict")
        current = claim.model_copy(update={"expires_at": row["expires_at"]})
        await self.deliveries._owned(conn, current)
        return current

    async def _refresh_binding_claim(self, claim: DeliveryClaim) -> DeliveryClaim:
        async def read(conn: AsyncConnection) -> DeliveryClaim:
            return await self._binding_claim(conn, claim)
        return cast(DeliveryClaim, await self.store.work_read(read))

    async def bind(
        self, claim: DeliveryClaim, *, continuation: bool = False,
    ) -> TurnLaunch:
        return await self._with_preparation_lease(
            claim, lambda: self._bind(claim, continuation=continuation),
        )

    async def _with_preparation_lease[T](
        self: Any, claim: DeliveryClaim, factory: Callable[[], Awaitable[T]],
    ) -> T:
        await self.store.work_read(lambda conn: self.deliveries._owned(conn, claim))
        stop = asyncio.Event()

        async def keepalive() -> None:
            current = claim
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), self.lease_seconds / 3)
                    return
                except TimeoutError:
                    current = await self.deliveries.renew(
                        current, lease_seconds=self.lease_seconds,
                    )
                    await self._save_claim(current)

        async def execute() -> T:
            return await factory()

        operation = asyncio.create_task(execute())
        renewal = asyncio.create_task(keepalive())
        try:
            done, _pending = await asyncio.wait(
                (operation, renewal), return_when=asyncio.FIRST_COMPLETED,
            )
            if renewal in done:
                renewal.result()
                raise ServiceError("closed")
            return operation.result()
        finally:
            if not operation.done():
                operation.cancel()
            try:
                await settled(asyncio.gather(operation, return_exceptions=True))
            finally:
                stop.set()
                await settled(asyncio.gather(renewal, return_exceptions=True))

    async def _bind(
        self, initial_claim: DeliveryClaim, *, continuation: bool = False,
    ) -> TurnLaunch:
        """Create a Session first, then atomically admit exactly one Turn + launch.

        Session creation has a deterministic key and no executable input. A crash
        before the final transaction leaves at most an empty, recoverable Session.
        """
        claim = initial_claim
        grant = claim.delivery.grant
        await self.authorizer.recheck(grant)
        await self.authorizer.target(grant, claim.delivery.target, operation="wake")
        actor = self.collaboration.resolve_principal(grant.principal.principal_id)
        if actor.principal_id != grant.owner_id:
            # Existing Sessions resolve their owner at execution. Until the host
            # supports a separate frozen execution actor, never substitute owner.
            raise ServiceError("permission_denied", 403)

        gateways = self.application.model_gateways
        model_revision = ((await gateways.get(actor.principal_id)).revision
                          if gateways is not None else None)

        async def prepare(conn: AsyncConnection) -> dict[str, Any]:
            claim = await self._binding_claim(conn, initial_claim)
            await self.deliveries._owned(conn, claim)
            old = await phases.current(conn, claim.delivery.id)
            continuation_row = None
            if old is not None:
                if not continuation or old["phase"] == 1:
                    launch = await self._launch_in_transaction(conn, old)
                    await conn.execute(update(executions).where(
                        executions.c.delivery_id == claim.delivery.id,
                    ).values(claim=claim.model_dump(mode="json")))
                    return {"launch": launch}
                from krim_agent.storage.collaboration_execution_models import (
                    execution_continuations,
                )

                continuation_row = (await conn.execute(select(execution_continuations).where(
                    execution_continuations.c.delivery_id == claim.delivery.id,
                ))).mappings().one_or_none()
                if continuation_row is None or continuation_row["state"] != "boundary_closed":
                    raise ServiceError("workspace_busy")
                verify = getattr(self, "verify_work_mode_continuation_in_transaction", None)
                if verify is None:
                    raise ServiceError("workspace_contract_required")
                old_turn = (await conn.execute(select(turns).where(
                    turns.c.id == old["turn_id"],
                ))).mappings().one()
                await verify(conn, claim, dict(old_turn))
            elif continuation:
                raise ServiceError("facts_corrupt")
            notice: dict[str, Any] | None = None
            if claim.delivery.id.startswith("peer-notice-"):
                notice_reader = getattr(self, "failure_notice_in_transaction", None)
                if notice_reader is None:
                    raise ServiceError("workspace_contract_required")
                notice = await notice_reader(conn, claim.delivery)
                if notice is None or notice.get("delivery_id") != claim.delivery.id:
                    raise ServiceError("permission_denied", 403)
            # 环境与来源授权在同一事务内解析：项目默认/宿主规则决定，角色名称
            # 与产品入口都不参与。环境身份随后进入分段键，变化即新上下文段。
            try:
                environment = await self.collaboration.environments.decide_in_transaction(
                    conn, principal=actor, project_id=grant.project_id, requested=None,
                )
            except ServiceError as error:
                if grant.project_id is None or continuation or error.code not in {
                    "environment_project_not_ready", "environment_not_prepared",
                    "environment_not_ready", "environment_not_configured",
                }:
                    raise
                environment = await self.collaboration.environments.discussion_in_transaction(
                    conn, principal=actor, project_id=grant.project_id, unavailable=error.code,
                )
            if (environment.kind == "none" and environment.unavailable is not None
                    and grant.project_id is not None
                    and environment.identity.get("discussion_only") is not True):
                environment = await self.collaboration.environments.discussion_in_transaction(
                    conn, principal=actor, project_id=grant.project_id,
                    unavailable=environment.unavailable,
                )
            discussion_only = environment.identity.get("discussion_only") is True
            body = await conn.scalar(select(collab_agent_versions.c.body).where(
                collab_agent_versions.c.agent_id == claim.delivery.target.agent_id,
                collab_agent_versions.c.version == claim.delivery.target.version,
            ))
            if body is None:
                raise ServiceError("permission_denied", 403)
            version = AgentVersion.model_validate(body)
            project_revision = None
            project_writable = False
            if grant.project_id is not None:
                access = await resolve_project_access(conn, actor, grant.project_id)
                access.require()
                project_revision = access.revision
                project_writable = access.access == "write"
            selection = await self._workspace_lifecycle().selection(
                conn, grant, claim.delivery.conversation_id, version.agent.agent_id,
            )
            if discussion_only:
                selection = None
            initial_mode = getattr(self, "initial_work_mode_in_transaction", None)
            if not continuation and initial_mode is not None and not discussion_only and not notice:
                selection = await initial_mode(conn, claim, selection)
            requested_mode = (selection.request.mode if selection is not None
                              else self.collaboration.configuration.default_work_mode)
            if (not continuation and not notice and selection is not None
                    and selection.request.selection_source == "agent"):
                incoming = await conn.scalar(select(collab_messages.c.body).where(
                    collab_messages.c.id == claim.delivery.message_id,
                ))
                response = (grant.requester.kind == "agent" and incoming is not None
                            and incoming.get("reply_to") is not None
                            and incoming.get("correlation_id") is None)
                if not response:
                    requested_mode = self.collaboration.configuration.default_work_mode
            planning = (not notice and not discussion_only and not continuation
                        and grant.project_id is not None
                        and grant.requester.kind in {"human", "agent"}
                        and requested_mode == "auto")
            if (not discussion_only and grant.project_id is not None
                    and grant.requester.kind not in {"human", "agent"}
                    and requested_mode == "auto"):
                raise ServiceError("workspace_contract_required")
            writable_peer = project_writable and _is_writable_peer(version, selection)
            adaptive_baseline: str | None = None
            if (
                requested_mode == "adaptive"
                and not notice
                and not discussion_only
                and not continuation
                and grant.project_id is not None
            ):
                if not writable_peer:
                    effective_mode = "shared"
                elif (
                    environment.kind == "development"
                    and self.workspace_host is not None
                    and await _has_concurrent_writable_peer(
                        conn, claim=claim, project_id=grant.project_id,
                    )
                ):
                    effective_mode = "isolated"
                    adaptive_baseline = "git_head"
                else:
                    effective_mode = "shared"
            else:
                effective_mode = (
                    "shared" if planning or discussion_only or notice
                    else selection.request.effective_mode if selection is not None
                    else "isolated" if requested_mode == "isolated" else "shared"
                )
            if effective_mode == "isolated" and (
                environment.kind != "development" or grant.project_id is None
                or self.workspace_host is None
            ):
                raise ServiceError("workspace_contract_required")
            workspace_policy = ({
                "workspace_selection": selection.identity if selection is not None else {
                    "mode": requested_mode, "effective_mode": effective_mode,
                },
            } if selection is not None or effective_mode == "isolated" or planning else {})
            if planning:
                workspace_policy["planning_gate"] = "peer-planning-readonly/1"
            if notice:
                workspace_policy["failure_notice"] = notice["delivery_id"]
            if continuation:
                workspace_policy["continuation"] = claim.delivery.id
            key = fingerprint({
                "collaboration_protocol": "peer-execution/2",
                "project_policy": "explicit-grant-project/1", **workspace_policy,
                "grant": grant.context_key(), "agent": body, "project_revision": project_revision,
                "environment": environment.environment_revision,
                "model_gateway_revision": model_revision,
                "host_model": self.collaboration.environments.host_model_fingerprint(
                    environment.target_key,
                ),
            })
            thread_id = "thread-" + fingerprint({
                "conversation": claim.delivery.conversation_id,
                "topic": claim.delivery.topic_id, "agent": claim.delivery.target.agent_id,
            })[:56]
            thread = (await conn.execute(select(threads).where(
                threads.c.id == thread_id,
            ))).mappings().first()
            if thread is not None:
                reserved = thread["preparing_delivery_id"]
                if (reserved is not None and reserved != claim.delivery.id
                        and thread["preparing_until"] > time.time()):
                    raise ServiceError("capacity", 429)
                current_rows = phases.current_executions
                active = await conn.scalar(select(current_rows.c.delivery_id).join(
                    segments, current_rows.c.segment_id == segments.c.id,
                ).where(
                    segments.c.thread_id == thread_id, current_rows.c.status == "active",
                    *([current_rows.c.delivery_id != claim.delivery.id] if continuation else []),
                ))
                if active is not None:
                    raise ServiceError("capacity", 429)
            if thread is None:
                await conn.execute(insert(threads).values(
                    id=thread_id, conversation_id=claim.delivery.conversation_id,
                    agent_id=claim.delivery.target.agent_id,
                    topic_key=claim.delivery.topic_id or "", generation=1,
                ))
                generation, segment = 1, None
            else:
                generation = thread["generation"]
                segment = (await conn.execute(select(segments).where(
                    segments.c.id == thread["current_segment_id"],
                ))).mappings().first()
                rejoined = False
                if segment is not None:
                    # The one-shot consumer review turn displaces the thread
                    # pointer. Follow-up deliveries rejoin the writer segment only
                    # when the durable consumer→source reservation proves the
                    # mapping and the preparation is still in a recovery state
                    # (failed/unknown, or ready with an active unknown action);
                    # ordinary completed writers keep the new-segment behaviour.
                    recovery = await self._consumer_recovery_segment(
                        conn, segment["id"], thread_id,
                    )
                    if recovery is not None:
                        consumer_row, source = recovery
                        variant = fingerprint({
                            "collaboration_protocol": "peer-execution/2",
                            # Mirror the key composition above; the continuation
                            # entry is the only difference (the writer segment of
                            # a propose→continuation flow froze under it).
                            "project_policy": "explicit-grant-project/1",
                            **workspace_policy, "continuation": consumer_row["delivery_id"],
                            "grant": grant.context_key(), "agent": body,
                            "project_revision": project_revision,
                            "environment": environment.environment_revision,
                            "model_gateway_revision": model_revision,
                            "host_model": self.collaboration.environments.host_model_fingerprint(
                                environment.target_key),
                        })
                        if source["context_key"] in {key, variant}:
                            rejoined, segment = True, source
                changed = (segment is not None and segment["context_key"] != key
                           and not rejoined)
                if segment is not None and not changed:
                    record = await self._workspace_lifecycle().for_segment(conn, segment["id"])
                    if record is not None and record.intent.phase == "retired":
                        changed = True
                    # Failed/unknown copies retain their segment and Session.
                    # A new authorized Turn receives a restricted recovery scope
                    # instead of retrying bootstrap or borrowing the source root.
                if segment is not None and not changed and segment["session_id"] is not None:
                    try:
                        await self._project_identity(conn, segment["session_id"], grant)
                    except ServiceError as error:
                        if error.code not in {
                            "permission_denied", "environment_binding_changed",
                            "environment_not_ready", "environment_not_prepared",
                        }:
                            raise
                        changed = True
                if effective_mode == "isolated":
                    denied = (await conn.execute(select(peer_workspace_preparations).join(
                        segments, peer_workspace_preparations.c.segment_id == segments.c.id,
                    ).where(
                        segments.c.thread_id == thread_id,
                        peer_workspace_preparations.c.selection_revision == (
                            selection.revision if selection is not None else 0
                        ),
                    ).order_by(peer_workspace_preparations.c.created_at.desc()).limit(1))) \
                        .mappings().first()
                    receipt = denied["receipt"] if denied is not None else None
                    if (denied is not None and isinstance(receipt, dict)
                            and receipt.get("format") == "peer-workspace-recovery-retire/1"
                            and receipt.get("classification") == "denied_not_started"
                            and fingerprint(denied["intent"].get("environment", {}))
                            == environment.environment_revision):
                        raise ServiceError("approval_denied", 403)
                if changed:
                    generation += 1
                    segment = None
            if continuation_row is not None and continuation_row["next_segment_id"] is not None:
                segment = (await conn.execute(select(segments).where(
                    segments.c.id == continuation_row["next_segment_id"],
                ))).mappings().one()
                if segment["context_key"] != key or segment["thread_id"] != thread_id:
                    raise ServiceError("context_binding_changed")
                generation = segment["generation"]
            elif continuation:
                segment = None
            if segment is None:
                identity = uuid.uuid4().hex
                await conn.execute(insert(segments).values(
                    id=identity, thread_id=thread_id, generation=generation,
                    context_key=key, grant=grant.model_dump(mode="json"), agent=body,
                    created_at=time.time(),
                ))
                if continuation:
                    await conn.execute(update(execution_continuations).where(
                        execution_continuations.c.delivery_id == claim.delivery.id,
                        execution_continuations.c.next_segment_id.is_(None),
                    ).values(next_segment_id=identity, updated_at=time.time()))
                else:
                    await conn.execute(update(threads).where(threads.c.id == thread_id).values(
                        current_segment_id=identity, generation=generation,
                    ))
            else:
                identity = segment["id"]
            await conn.execute(update(threads).where(threads.c.id == thread_id).values(
                preparing_delivery_id=claim.delivery.id, preparing_epoch=claim.epoch,
                preparing_until=claim.expires_at,
            ))
            cutoff = await conn.scalar(select(collab_messages.c.seq).where(
                collab_messages.c.id == claim.delivery.message_id,
            ))
            if cutoff is None:
                raise ServiceError("facts_corrupt")
            if notice is not None:
                cutoff = notice["cutoff_seq"]
            # Delta context projection: when reusing an existing segment Session,
            # only project messages newer than its last completed delivery cutoff (C-P3).
            prev_cutoff = 0
            if (segment is not None and segment["session_id"] is not None
                    and not continuation and notice is None):
                prior_max = await conn.scalar(select(func.max(executions.c.cutoff_seq)).where(
                    executions.c.segment_id == identity,
                    executions.c.status == "completed",
                ))
                if isinstance(prior_max, int) and 0 < prior_max < cutoff:
                    prev_cutoff = prior_max
            record = await self._workspace_lifecycle().for_segment(conn, identity)
            return {"segment_id": identity, "thread_id": thread_id,
                    "agent": version, "cutoff": cutoff, "after_seq": prev_cutoff,
                    "environment": environment,
                    "selection": selection, "effective_mode": effective_mode,
                    "requested_mode": requested_mode,
                    "adaptive_baseline": adaptive_baseline,
                    "writable_peer": writable_peer,
                    "planning": planning, "generation": generation,
                    "notice": notice,
                    "record": record, "workspace": segment["workspace"] if segment else None}

        async def confirm_prepare() -> None:
            return None

        prepared = await self.store.work_write(prepare, confirm_prepare)
        if "launch" in prepared:
            return cast(TurnLaunch, prepared["launch"])
        try:
            return await self._finish_bind(
                claim=claim, initial_claim=initial_claim, grant=grant, actor=actor,
                prepared=prepared, continuation=continuation,
            )
        except BaseException:
            # Always release preparing_delivery_id on post-prepare bind failure (C-B6).
            async def release_prep(conn: AsyncConnection) -> None:
                await conn.execute(
                    update(threads).where(
                        threads.c.id == prepared["thread_id"],
                        threads.c.preparing_delivery_id == claim.delivery.id,
                        threads.c.preparing_epoch == claim.epoch,
                    ).values(
                        preparing_delivery_id=None,
                        preparing_epoch=None,
                        preparing_until=None,
                    )
                )

            try:
                await self.store.work_write(release_prep, lambda: asyncio.sleep(0, result=None))
            except Exception:
                pass
            raise

    async def _finish_bind(
        self: Any,
        *,
        claim: DeliveryClaim,
        initial_claim: DeliveryClaim,
        grant: GrantContext,
        actor: Any,
        prepared: dict[str, Any],
        continuation: bool,
    ) -> TurnLaunch:
        segment_id, version = prepared["segment_id"], prepared["agent"]
        environment: EnvironmentDecision = prepared["environment"]
        workspace = (WorkspaceBinding.model_validate(prepared["workspace"])
                     if prepared["workspace"] is not None else None)
        intent = None
        selection = prepared["selection"]
        if prepared["effective_mode"] == "isolated":
            record = prepared["record"]
            if record is None:
                sandbox = self.application.sandbox
                if sandbox is None or grant.project_id is None:
                    raise ServiceError("workspace_contract_required")
                copy_id = workspace_copy_id(
                    segment_id=segment_id, grant=grant,
                    selection_revision=selection.revision if selection is not None else 0,
                    environment=environment,
                )
                async def check_baseline() -> None:
                    async def read(conn: AsyncConnection) -> None:
                        claim = await self._binding_claim(conn, initial_claim)
                        await self.deliveries._owned(conn, claim)
                        await self.recheck_capability_source(conn, claim)
                        await self.collaboration.environments.validate_decision(
                            conn, actor, environment,
                        )
                        selected = await self._workspace_lifecycle().selection(
                            conn, grant, claim.delivery.conversation_id, version.agent.agent_id,
                        )
                        if selected != selection:
                            raise ServiceError("revision_conflict")
                    await self.store.work_read(read)

                from krim_agent.collaboration.workspaces.git_snapshot_adapter import (
                    DevelopmentGitSnapshotAdapter,
                )

                await check_baseline()
                chosen_baseline = (
                    prepared["adaptive_baseline"]
                    if prepared.get("adaptive_baseline") is not None
                    else (
                        selection.request.baseline_source
                        if selection is not None and selection.request.baseline_source is not None
                        else "git_head"
                    )
                )
                assignment, baseline = await DevelopmentGitSnapshotAdapter(self).assign(
                    actor=actor, project_id=grant.project_id, environment=environment,
                    initialize_git=(
                        (selection is None or selection.request.access == "write")
                        and all(ceiling is None or bool({"shell", "write"} & set(ceiling))
                                for ceiling in (grant.tools, version.tools))
                    ),
                    check=check_baseline, agent_id=copy_id, input_version=1,
                    baseline_source=chosen_baseline,
                )
                await check_baseline()
                if baseline.truncated:
                    raise ServiceError("workspace_contract_required")
                intent = PeerWorkspaceIntent(
                    preparation_id="prepare-" + segment_id, segment_id=segment_id,
                    agent_id=version.agent.agent_id, workspace_agent_id=copy_id,
                    selection_id=selection.id if selection is not None else None,
                    selection_revision=selection.revision if selection is not None else 0,
                    access=selection.request.access if selection is not None else "write",
                    grant_context_key=grant.context_key(), environment=environment,
                    assignment=assignment, baseline=baseline,
                )
            else:
                intent = record.intent
                workspace = record.binding
        elif (grant.project_id is not None
              and environment.identity.get("discussion_only") is not True):
            decision = await self.collaboration.workspaces.select(
                WorkspaceRequest(
                    request_key="peer-" + segment_id, project_id=grant.project_id,
                    agent_id=version.agent.agent_id, requested_mode="shared",
                    access=(
                        "read" if prepared["planning"] or prepared["notice"]
                        else selection.request.access if selection is not None
                        else ("write" if prepared.get("writable_peer") else "read")
                    ),
                    reason="Peer execution in the authorized conversation project.",
                ), grant=grant, activate=not (prepared["planning"] or prepared["notice"]),
            )
            workspace = decision.binding
            await self.collaboration.workspaces.recheck(workspace, grant=grant)
        projection = await project(
            self.messages, claim, grant, prepared["cutoff"], notice=prepared["notice"],
            after_seq=prepared.get("after_seq", 0),
            max_bytes=self.application.settings.max_input_bytes,
        )
        session_service = self.application.sessions
        if session_service is None:
            raise ServiceError("closed")
        session = await session_service.create(
            actor, grant.workspace_id,
            SessionCreate(
                request_key="collab-segment-" + segment_id,
                title=version.name,
                project_id=grant.project_id, model_selection=version.model_selection,
            ), use_default_project=False, resolved_environment=environment,
            origin="collaboration",
        )
        if (self.application.settings.max_input_bytes is not None
                and len(projection.text.encode()) > self.application.settings.max_input_bytes):
            raise ServiceError("input_limit", 422)

        async def admit(conn: AsyncConnection) -> TurnLaunch:
            claim = await self._binding_claim(conn, initial_claim)
            await self.deliveries._owned(conn, claim)
            await self._check_grant_chain(conn, grant)
            old = await phases.current(conn, claim.delivery.id)
            if old is not None and (not continuation or old["phase"] == 1):
                return await self._launch_in_transaction(conn, old)
            if continuation:
                if old is None:
                    raise ServiceError("facts_corrupt")
                old_turn = (await conn.execute(select(turns).where(
                    turns.c.id == old["turn_id"],
                ))).mappings().one()
                verify = getattr(self, "verify_work_mode_continuation_in_transaction", None)
                if verify is None:
                    raise ServiceError("workspace_contract_required")
                await verify(conn, claim, dict(old_turn))
            await self._project_identity(conn, session.id, grant)
            await self.collaboration.environments.validate_decision(conn, actor, environment)
            selected_now = await self._workspace_lifecycle().selection(
                conn, grant, claim.delivery.conversation_id, version.agent.agent_id,
            )
            if (environment.identity.get("discussion_only") is not True
                    and selected_now != selection):
                raise ServiceError("revision_conflict")
            if intent is not None and prepared["record"] is None:
                await self._workspace_lifecycle().create_preparation(
                    conn, grant, claim.delivery.conversation_id, intent,
                )
            segment = (await conn.execute(select(segments).where(
                segments.c.id == segment_id,
            ))).mappings().one()
            current = await conn.scalar(select(threads.c.current_segment_id).where(
                threads.c.id == prepared["thread_id"],
            ))
            reservation = (await conn.execute(select(threads).where(
                threads.c.id == prepared["thread_id"],
            ))).mappings().one()
            if not continuation and current != segment_id:
                # The displaced thread pointer may only be reclaimed through the
                # same durable consumer→source mapping, re-proven in this
                # transaction (reservation row, source segment, recovery phase).
                recovery = await self._consumer_recovery_segment(
                    conn, current, prepared["thread_id"],
                )
                if recovery is None or recovery[1]["id"] != segment_id:
                    raise ServiceError("revision_conflict")
            if (reservation["preparing_delivery_id"] != claim.delivery.id
                    or reservation["preparing_epoch"] != claim.epoch):
                raise ServiceError("revision_conflict")
            if segment["session_id"] not in {None, session.id}:
                raise ServiceError("facts_corrupt")
            count = await conn.scalar(select(func.count()).select_from(executions).where(
                executions.c.status == "active",
                *([executions.c.delivery_id != claim.delivery.id] if continuation else []),
            ))
            if (count or 0) >= self.collaboration.configuration.max_active_deliveries:
                raise ServiceError("capacity", 429)
            # A different delivery must not overtake an active turn of this peer,
            # even if a permissions change just created a new Session segment.
            current_rows = phases.current_executions
            active = await conn.scalar(select(current_rows.c.delivery_id).join(
                segments, current_rows.c.segment_id == segments.c.id,
            ).where(segments.c.thread_id == prepared["thread_id"],
                    current_rows.c.status == "active",
                    *([current_rows.c.delivery_id != claim.delivery.id] if continuation else [])))
            if active is not None:
                raise ServiceError("capacity", 429)
            if (grant.project_id is not None
                    and getattr(self.application, "collaboration_resources", None) is None):
                # Without the resource host, retain conservative project-wide
                # serialization. An assembled host arbitrates actual effects.
                other = await conn.scalar(select(current_rows.c.delivery_id).join(
                    segments, current_rows.c.segment_id == segments.c.id,
                ).where(current_rows.c.status == "active",
                        segments.c.grant["project_id"].as_string() == grant.project_id,
                        *([current_rows.c.delivery_id != claim.delivery.id]
                          if continuation else [])))
                if other is not None:
                    raise ServiceError("capacity", 429)
            revision = await conn.scalar(select(sessions.c.revision).where(
                sessions.c.id == session.id,
            ))
            if revision is None:
                raise ServiceError("facts_corrupt")
            turn = await session_sql.submit_in_transaction(
                self.store, conn, session.id,
                TurnRequest(request_key=("collab-continuation-" if continuation
                                         else "collab-delivery-") + claim.delivery.id,
                            text=projection.text, expected_revision=revision),
                self.application.settings, actor=actor,
                extension_service=self.application.extensions,
                account_mcp_service=self.application.account_mcp,
            )
            launch = TurnLaunch(
                delivery_id=claim.delivery.id, agent_thread_id=prepared["thread_id"],
                context_segment_id=segment_id, session_id=session.id, turn_id=turn.id,
            )
            await conn.execute(update(segments).where(segments.c.id == segment_id).values(
                session_id=session.id,
                workspace=workspace.model_dump(mode="json") if workspace is not None else None,
            ))
            if not continuation and current != segment_id:
                # Restore the thread pointer displaced by the consumer review
                # segment; later deliveries bind against this segment again.
                await conn.execute(update(threads).where(
                    threads.c.id == prepared["thread_id"],
                ).values(current_segment_id=segment_id))
            if continuation:
                if old is None:
                    raise ServiceError("facts_corrupt")
                from krim_agent.storage.collaboration_execution_models import (
                    execution_continuations,
                )

                changed = await conn.execute(update(execution_continuations).where(
                    execution_continuations.c.delivery_id == claim.delivery.id,
                    execution_continuations.c.state == "boundary_closed",
                    execution_continuations.c.next_turn_id.is_(None),
                    execution_continuations.c.next_segment_id == segment_id,
                ).values(
                    state="continued", revision=execution_continuations.c.revision + 1,
                    next_session_id=session.id, next_turn_id=turn.id,
                    next_launch=launch.model_dump(mode="json"),
                    next_projection_hash=projection.digest, updated_at=time.time(),
                ))
                if changed.rowcount != 1:
                    raise ServiceError("revision_conflict")
                await conn.execute(update(threads).where(
                    threads.c.id == prepared["thread_id"],
                ).values(current_segment_id=segment_id, generation=prepared["generation"]))
                await self.collaboration.repository.event_in_transaction(
                    conn, claim.delivery.conversation_id, "delivery.continued",
                    {"delivery_id": claim.delivery.id, "planner_turn_id": old["turn_id"],
                     "turn_id": turn.id, "segment_id": segment_id},
                )
                bound = launch
            else:
                await conn.execute(insert(executions).values(
                    delivery_id=claim.delivery.id, segment_id=segment_id, turn_id=turn.id,
                    claim=claim.model_dump(mode="json"), cutoff_seq=projection.cutoff_seq,
                    projection_hash=projection.digest, status="active", cancel_applied=0,
                    created_at=time.time(),
                ))
                if prepared["planning"]:
                    record_planner = getattr(self, "record_work_mode_planner_in_transaction", None)
                    if record_planner is None:
                        raise ServiceError("workspace_contract_required")
                    await record_planner(
                        conn, claim, launch,
                        expected_selection_revision=selection.revision if selection else 0,
                        environment_revision=environment.environment_revision,
                        source_projection_hash=projection.digest,
                    )
                bound = await self.deliveries.bind_launch_in_transaction(conn, claim, launch)
            await conn.execute(update(threads).where(
                threads.c.id == prepared["thread_id"],
            ).values(preparing_delivery_id=None, preparing_epoch=None, preparing_until=None))
            return bound

        async def confirm() -> TurnLaunch | None:
            async def read(conn: AsyncConnection) -> TurnLaunch | None:
                row = await phases.current(conn, claim.delivery.id)
                if continuation and (row is None or row["phase"] != 1):
                    return None
                return await self._launch_in_transaction(conn, row) if row is not None else None
            return await self.store.work_read(read)

        # Shares the existing human-input fence; dispatcher cannot run the Turn
        # between its insertion and immutable Delivery binding.
        async with session_service._input_lock:
            launch = await self.store.work_write(admit, confirm)
        self.application.service.slot_changed.set()
        return launch

    async def _consumer_recovery_segment(
        self: Any, conn: AsyncConnection, consumer_segment_id: str | None, thread_id: str,
    ) -> tuple[Any, Any] | None:
        """Resolve a finished consumer review segment back to its writer segment.

        Ownership is proven by durable facts only: the continuation reservation
        keyed by ``consumer_segment_id`` must exist and be admitted, its frozen
        ``ConsumerRecord`` must be self-consistent and target a segment of this
        same thread whose recorded preparation (identity, selection, session,
        grant) matches the frozen source and is still in a recovery state —
        failed/unknown, or ready with an active unknown action (the N05
        disposition case). Ordinary completed writers never rejoin and keep the
        new-segment behaviour.
        """
        from krim_agent.storage.collaboration_execution_models import (
            execution_continuations as continuations,
        )

        from .workspace_consumer import ConsumerRecord

        row = (await conn.execute(select(continuations).where(
            continuations.c.consumer_segment_id == consumer_segment_id,
        ))).mappings().first()
        if (row is None or not isinstance(row["consumer_record"], dict)
                or row["consumer_turn_id"] is None):
            return None
        record = ConsumerRecord.model_validate(row["consumer_record"])
        if record.source_fingerprint != record.source.identity:
            return None
        source = record.source
        segment = (await conn.execute(select(segments).where(
            segments.c.id == source.source_segment_id,
        ))).mappings().first()
        if segment is None or segment["thread_id"] != thread_id:
            return None
        if (segment["id"] == consumer_segment_id
                or segment["session_id"] != source.source_session_id
                or GrantContext.model_validate(segment["grant"]).context_key()
                != source.grant_context_key):
            return None
        # Canonical intent parsing lives on the lifecycle (get_preparation);
        # a strict raw-dict revalidation here could mask facts_corrupt as None.
        preparation = await self._workspace_lifecycle().get_preparation(
            conn, source.preparation_id,
        )
        if (preparation.intent.segment_id != segment["id"]
                or preparation.intent.identity != source.preparation_identity
                or preparation.intent.run_id != source.source_run_id
                or preparation.intent.selection_id != source.selection_id
                or preparation.intent.selection_revision != source.selection_revision):
            return None
        action_owner = (await conn.execute(select(
            peer_workspace_preparations.c.state,
            peer_workspace_preparations.c.active_action_id,
        ).where(peer_workspace_preparations.c.id == source.preparation_id))).one()
        state, active = action_owner
        if state == "ready":
            if active is None:
                return None
            if (await conn.scalar(select(peer_workspace_actions.c.state).where(
                peer_workspace_actions.c.id == active,
            ))) != "unknown":
                return None
        elif state not in {"failed", "unknown"}:
            return None
        return row, segment

    async def _launch_in_transaction(self, conn: AsyncConnection, execution: Any) -> TurnLaunch:
        segment = (await conn.execute(select(segments).where(
            segments.c.id == execution["segment_id"],
        ))).mappings().one()
        source = DeliveryClaim.model_validate(execution["claim"]).delivery.grant
        await self._check_grant_chain(conn, source)
        await self._project_identity(conn, segment["session_id"], source)
        if segment["workspace"] is not None:
            await self.collaboration.workspaces._validated(
                conn, WorkspaceBinding.model_validate(segment["workspace"]), source,
            )
        run_id = await conn.scalar(select(turns.c.run_id).where(
            turns.c.id == execution["turn_id"],
        ))
        return TurnLaunch(
            delivery_id=execution["delivery_id"], agent_thread_id=segment["thread_id"],
            context_segment_id=segment["id"], session_id=segment["session_id"],
            turn_id=execution["turn_id"], run_id=run_id,
        )
