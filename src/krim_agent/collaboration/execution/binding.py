"""Durable peer threads and authority segments backed by ordinary Sessions."""

from __future__ import annotations

import time
import uuid
from typing import Any, cast

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.collaboration.contracts import (
    AgentVersion,
    DeliveryClaim,
    TurnLaunch,
    WorkspaceBinding,
    WorkspaceRequest,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.project_access.policy import resolve_project_access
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
from krim_agent.storage.collaboration_models import collab_agent_versions, collab_messages
from krim_agent.storage.models import sessions, turns
from krim_agent.storage.peer_workspace_models import peer_workspace_preparations
from krim_agent.subagents.workspace import WorkspaceIsolation

from .authority import AuthorityMixin
from .context_projection import project
from .workspace import PeerBaselineReader
from .workspace_contracts import PeerWorkspaceIntent, workspace_copy_id


class BindingMixin(AuthorityMixin):
    async def bind(self, claim: DeliveryClaim) -> TurnLaunch:
        """Create a Session first, then atomically admit exactly one Turn + launch.

        Session creation has a deterministic key and no executable input. A crash
        before the final transaction leaves at most an empty, recoverable Session.
        """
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
            await self.deliveries._owned(conn, claim)
            old = (await conn.execute(select(executions).where(
                executions.c.delivery_id == claim.delivery.id,
            ))).mappings().first()
            if old is not None:
                launch = await self._launch_in_transaction(conn, old)
                await conn.execute(update(executions).where(
                    executions.c.delivery_id == claim.delivery.id,
                ).values(claim=claim.model_dump(mode="json")))
                return {"launch": launch}
            # 环境与来源授权在同一事务内解析：项目默认/宿主规则决定，角色名称
            # 与产品入口都不参与。环境身份随后进入分段键，变化即新上下文段。
            environment = await self.collaboration.environments.decide_in_transaction(
                conn, principal=actor, project_id=grant.project_id, requested=None,
            )
            body = await conn.scalar(select(collab_agent_versions.c.body).where(
                collab_agent_versions.c.agent_id == claim.delivery.target.agent_id,
                collab_agent_versions.c.version == claim.delivery.target.version,
            ))
            if body is None:
                raise ServiceError("permission_denied", 403)
            version = AgentVersion.model_validate(body)
            project_revision = None
            if grant.project_id is not None:
                access = await resolve_project_access(conn, actor, grant.project_id)
                access.require()
                project_revision = access.revision
            selection = await self._workspace_lifecycle().selection(
                conn, grant, claim.delivery.conversation_id, version.agent.agent_id,
            )
            requested_mode = (selection.request.mode if selection is not None
                              else self.collaboration.configuration.default_work_mode)
            effective_mode = (selection.request.effective_mode if selection is not None
                              else "isolated" if requested_mode == "isolated" else "shared")
            if effective_mode == "isolated" and (
                environment.kind != "development" or grant.project_id is None
                or self.workspace_host is None
            ):
                raise ServiceError("workspace_contract_required")
            workspace_policy = ({
                "workspace_selection": selection.identity if selection is not None else {
                    "mode": requested_mode, "effective_mode": effective_mode,
                },
            } if selection is not None or effective_mode == "isolated" else {})
            key = fingerprint({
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
                active = await conn.scalar(select(executions.c.delivery_id).join(
                    segments, executions.c.segment_id == segments.c.id,
                ).where(segments.c.thread_id == thread_id, executions.c.status == "active"))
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
                changed = segment is not None and segment["context_key"] != key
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
            if segment is None:
                identity = uuid.uuid4().hex
                await conn.execute(insert(segments).values(
                    id=identity, thread_id=thread_id, generation=generation,
                    context_key=key, grant=grant.model_dump(mode="json"), agent=body,
                    created_at=time.time(),
                ))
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
            record = await self._workspace_lifecycle().for_segment(conn, identity)
            return {"segment_id": identity, "thread_id": thread_id,
                    "agent": version, "cutoff": cutoff, "environment": environment,
                    "selection": selection, "effective_mode": effective_mode,
                    "record": record, "workspace": segment["workspace"] if segment else None}

        async def confirm_prepare() -> None:
            return None

        prepared = await self.store.work_write(prepare, confirm_prepare)
        if "launch" in prepared:
            return cast(TurnLaunch, prepared["launch"])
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
                        await self.deliveries._owned(conn, claim)
                        await self.recheck_capability_source(conn, claim)
                    await self.store.work_read(read)

                await check_baseline()
                assignment, baseline = await WorkspaceIsolation(
                    PeerBaselineReader(
                        sandbox, actor, project_id=grant.project_id, check=check_baseline,
                    ),
                ).assign("isolated_write", source_project_id=grant.project_id,
                         agent_id=copy_id, input_version=1)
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
        elif grant.project_id is not None:
            decision = await self.collaboration.workspaces.select(
                WorkspaceRequest(
                    request_key="peer-" + segment_id, project_id=grant.project_id,
                    agent_id=version.agent.agent_id, requested_mode="shared",
                    access=selection.request.access if selection is not None else "read",
                    reason="Peer execution in the authorized conversation project.",
                ), grant=grant,
            )
            workspace = decision.binding
            await self.collaboration.workspaces.recheck(workspace, grant=grant)
        projection = await project(self.messages, claim, grant, prepared["cutoff"])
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
        )
        if (self.application.settings.max_input_bytes is not None
                and len(projection.text.encode()) > self.application.settings.max_input_bytes):
            raise ServiceError("input_limit", 422)

        async def admit(conn: AsyncConnection) -> TurnLaunch:
            await self.deliveries._owned(conn, claim)
            await self._check_grant_chain(conn, grant)
            old = (await conn.execute(select(executions).where(
                executions.c.delivery_id == claim.delivery.id,
            ))).mappings().first()
            if old is not None:
                return await self._launch_in_transaction(conn, old)
            await self._project_identity(conn, session.id, grant)
            await self.collaboration.environments.validate_decision(conn, actor, environment)
            selected_now = await self._workspace_lifecycle().selection(
                conn, grant, claim.delivery.conversation_id, version.agent.agent_id,
            )
            if selected_now != selection:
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
            if (current != segment_id
                    or reservation["preparing_delivery_id"] != claim.delivery.id
                    or reservation["preparing_epoch"] != claim.epoch):
                raise ServiceError("revision_conflict")
            if segment["session_id"] not in {None, session.id}:
                raise ServiceError("facts_corrupt")
            count = await conn.scalar(select(func.count()).select_from(executions).where(
                executions.c.status == "active",
            ))
            if (count or 0) >= self.collaboration.configuration.max_active_deliveries:
                raise ServiceError("capacity", 429)
            # A different delivery must not overtake an active turn of this peer,
            # even if a permissions change just created a new Session segment.
            active = await conn.scalar(select(executions.c.delivery_id).join(
                segments, executions.c.segment_id == segments.c.id,
            ).where(segments.c.thread_id == prepared["thread_id"],
                    executions.c.status == "active"))
            if active is not None:
                raise ServiceError("capacity", 429)
            if (grant.project_id is not None
                    and getattr(self.application, "collaboration_resources", None) is None):
                # Without the resource host, retain conservative project-wide
                # serialization. An assembled host arbitrates actual effects.
                other = await conn.scalar(select(executions.c.delivery_id).join(
                    segments, executions.c.segment_id == segments.c.id,
                ).where(executions.c.status == "active",
                        segments.c.grant["project_id"].as_string() == grant.project_id))
                if other is not None:
                    raise ServiceError("capacity", 429)
            revision = await conn.scalar(select(sessions.c.revision).where(
                sessions.c.id == session.id,
            ))
            if revision is None:
                raise ServiceError("facts_corrupt")
            turn = await session_sql.submit_in_transaction(
                self.store, conn, session.id,
                TurnRequest(request_key="collab-delivery-" + claim.delivery.id,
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
            await conn.execute(insert(executions).values(
                delivery_id=claim.delivery.id, segment_id=segment_id, turn_id=turn.id,
                claim=claim.model_dump(mode="json"), cutoff_seq=projection.cutoff_seq,
                projection_hash=projection.digest, status="active", cancel_applied=0,
                created_at=time.time(),
            ))
            bound = await self.deliveries.bind_launch_in_transaction(conn, claim, launch)
            await conn.execute(update(threads).where(
                threads.c.id == prepared["thread_id"],
            ).values(preparing_delivery_id=None, preparing_epoch=None, preparing_until=None))
            return bound

        async def confirm() -> TurnLaunch | None:
            async def read(conn: AsyncConnection) -> TurnLaunch | None:
                row = (await conn.execute(select(executions).where(
                    executions.c.delivery_id == claim.delivery.id,
                ))).mappings().first()
                return await self._launch_in_transaction(conn, row) if row is not None else None
            return await self.store.work_read(read)

        # Shares the existing human-input fence; dispatcher cannot run the Turn
        # between its insertion and immutable Delivery binding.
        async with session_service._input_lock:
            launch = await self.store.work_write(admit, confirm)
        self.application.service.slot_changed.set()
        return launch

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
