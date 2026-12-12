"""S1 HTTP routes with explicit injection or request-time host resolution.

There is deliberately no grant issuance endpoint, sender field, producing run,
origin or output endpoint list in client bodies. Trace links reuse existing APIs.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, field_validator

from krim_agent.collaboration.agents import AgentConfiguration, AgentService
from krim_agent.collaboration.contracts import (
    AudienceRequest,
    ContentBlock,
    GrantContext,
    Key,
    MessageOrigin,
    MessageRequest,
    ParticipantRef,
)
from krim_agent.collaboration.conversations import ConversationCreate, ConversationService
from krim_agent.collaboration.deliveries import DeliveryService
from krim_agent.collaboration.messages import MessageEdit, MessageService
from krim_agent.collaboration.work_modes import selection_request_payload
from krim_agent.contracts import ServiceError, StrictModel, encoded
from krim_agent.security import PrincipalContext

from .sessions import principal

GrantResolver = Callable[
    [PrincipalContext, str, str, Literal["read", "message", "control"]],
    Awaitable[GrantContext],
]


@dataclass(frozen=True)
class CollaborationDomain:
    agents: AgentService
    conversations: ConversationService
    messages: MessageService
    deliveries: DeliveryService


class AgentCreateBody(StrictModel):
    agent_id: Key | None = None
    configuration: AgentConfiguration


class AgentUpdateBody(StrictModel):
    expected_version: int = Field(ge=1)
    configuration: AgentConfiguration


class AgentStatusBody(StrictModel):
    expected_version: int = Field(ge=1)
    status: Literal["active", "paused", "archived"]


class ConversationCreateBody(StrictModel):
    conversation_id: Key | None = None
    conversation: ConversationCreate


class ConversationUpdateBody(StrictModel):
    title: str = Field(min_length=1, max_length=256)
    expected_revision: int = Field(ge=1)


class MemberBody(StrictModel):
    participant: ParticipantRef
    expected_revision: int = Field(ge=1)
    status: Literal["active", "paused", "left"] = "active"
    share_history: bool | None = None


class ConversationProjectBody(StrictModel):
    project_id: Key
    expected_revision: int = Field(ge=1)
    request_key: Key


class TopicBody(StrictModel):
    title: str = Field(min_length=1, max_length=256)
    topic_id: Key | None = None


class PeerWorkspaceSelectionBody(StrictModel):
    request_key: Key
    expected_revision: int = Field(ge=0)
    mode: Literal["adaptive", "auto", "shared", "isolated"]
    suggested_mode: Literal["shared", "isolated"] = "shared"
    stable_input: bool = False
    access: Literal["read", "write"] = "write"
    reason: str = Field(min_length=1, max_length=2048)
    baseline_source: Literal["git_head", "working_tree"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    source_message_id: Key | None = Field(default=None, exclude_if=lambda value: value is None)


class PeerWorkspaceCollectBody(StrictModel):
    request_key: Key
    expected_preparation_revision: int = Field(ge=1)


class PeerWorkspaceActionBody(StrictModel):
    request_key: Key
    artifact_id: Key
    expected_patch_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_write_revision: int = Field(ge=0)


class MessageBody(StrictModel):
    request_key: Key
    topic_id: Key | None = None
    content: tuple[ContentBlock, ...] = Field(min_length=1, max_length=128)
    audience: AudienceRequest = Field(default_factory=AudienceRequest)
    reply_to: Key | None = None

    @field_validator("content", mode="before")
    @classmethod
    def tuple_content(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


def mount_collaboration(
    app: FastAPI,
    domain: CollaborationDomain | None = None,
    *,
    resolve_grant: GrantResolver | None = None,
) -> None:
    router = APIRouter(prefix="/v2/workspaces/{workspace_id}/collaboration")

    def collaboration(request: Request) -> Any:
        application = getattr(request.app.state, "application", None)
        value = getattr(application, "collaboration", None)
        if value is None:
            raise ServiceError("not_found", 404)
        return value

    def current(request: Request) -> CollaborationDomain:
        if domain is not None:
            return domain
        value = getattr(collaboration(request), "domain", None)
        if value is None:
            raise ServiceError("not_found", 404)
        return cast(CollaborationDomain, value)

    def resolver(request: Request) -> GrantResolver:
        if resolve_grant is not None:
            return resolve_grant
        value = getattr(collaboration(request), "resolve_human_grant", None)
        if value is None:
            raise ServiceError("not_found", 404)
        return cast(GrantResolver, value)

    async def grant_for(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        operation: Literal["read", "message", "control"],
    ) -> GrantContext:
        # Resolve only when a request arrives, after a delayed lifespan startup.
        current(request)
        resolve = resolver(request)
        actor = principal(request)
        actor.member(workspace_id, write=operation != "read")
        grant = await resolve(actor, workspace_id, conversation_id, operation)
        if (
            grant.workspace_id != workspace_id
            or grant.principal.principal_id != actor.principal_id
            or grant.principal.generation != actor.generation
            or grant.requester != ParticipantRef(kind="human", id=actor.principal_id)
            or grant.output_audience.conversation_id != conversation_id
        ):
            raise ServiceError("permission_denied", 403)
        return grant

    @router.post("/agents")
    async def create_agent(request: Request, workspace_id: str, body: AgentCreateBody) -> Any:
        return await current(request).agents.create(
            principal(request), workspace_id, body.configuration, agent_id=body.agent_id
        )

    @router.get("/agents")
    async def list_agents(
        request: Request,
        workspace_id: str,
        after_id: str = "",
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Any:
        return await current(request).agents.list(
            principal(request), workspace_id, after_id=after_id, limit=limit
        )

    @router.get("/agents/{agent_id}")
    async def get_agent(
        request: Request,
        workspace_id: str,
        agent_id: str,
        version: int | None = Query(default=None, ge=1),
    ) -> Any:
        return await current(request).agents.get(
            principal(request), workspace_id, agent_id, version=version
        )

    @router.put("/agents/{agent_id}")
    async def configure_agent(
        request: Request,
        workspace_id: str,
        agent_id: str,
        body: AgentUpdateBody,
    ) -> Any:
        return await current(request).agents.configure(
            principal(request),
            workspace_id,
            agent_id,
            body.configuration,
            expected_version=body.expected_version,
        )

    @router.put("/agents/{agent_id}/status")
    async def set_agent_status(
        request: Request,
        workspace_id: str,
        agent_id: str,
        body: AgentStatusBody,
    ) -> Any:
        return await current(request).agents.set_status(
            principal(request),
            workspace_id,
            agent_id,
            body.status,
            expected_version=body.expected_version,
        )

    @router.delete("/agents/{agent_id}")
    async def delete_agent(
        request: Request,
        workspace_id: str,
        agent_id: str,
        expected_version: int | None = Query(default=None, ge=1),
    ) -> Any:
        actor = principal(request)
        agents = current(request).agents
        view = await agents.get(actor, workspace_id, agent_id)
        version = (
            expected_version
            if expected_version is not None
            else view.configuration.agent.version
        )
        if view.status == "archived" and view.configuration.agent.version == version:
            return view
        return await agents.set_status(
            actor,
            workspace_id,
            agent_id,
            "archived",
            expected_version=version,
        )

    @router.get("/subagent-profiles")
    async def list_subagent_profiles(request: Request, workspace_id: str) -> Any:
        actor = principal(request)
        actor.member(workspace_id)
        application = getattr(request.app.state, "application", None)
        subagents = getattr(application, "subagents", None)
        config = getattr(subagents, "configuration", None)
        if config is None:
            return {"enabled": False, "default_profile": None, "items": []}
        items = [
            {
                "name": name,
                "model": profile.model,
                "provider": profile.provider,
                "workspace": profile.workspace,
                "max_depth": profile.max_depth,
                "tools": list(profile.tools) if profile.tools is not None else None,
                "structured_output": profile.structured_output,
            }
            for name, profile in sorted(config.profiles.items())
        ]
        return {
            "enabled": bool(config.enabled),
            "default_profile": config.default_profile,
            "items": items,
        }

    @router.post("/conversations")
    async def create_conversation(
        request: Request,
        workspace_id: str,
        body: ConversationCreateBody,
    ) -> Any:
        return await current(request).conversations.create(
            principal(request),
            workspace_id,
            body.conversation,
            conversation_id=body.conversation_id,
        )

    @router.get("/conversations")
    async def list_conversations(
        request: Request,
        workspace_id: str,
        after_id: str = "",
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Any:
        return await current(request).conversations.list(
            principal(request), workspace_id, after_id=after_id, limit=limit
        )

    @router.get("/conversations/summaries")
    async def list_conversation_summaries(
        request: Request,
        workspace_id: str,
        after_id: str = "",
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Any:
        items = await current(request).conversations.summaries(
            principal(request), workspace_id, after_id=after_id, limit=limit
        )
        return {"items": [item.model_dump(mode="json") for item in items]}

    @router.get("/conversations/{conversation_id}")
    async def get_conversation(request: Request, workspace_id: str, conversation_id: str) -> Any:
        return await current(request).conversations.get(
            principal(request), workspace_id, conversation_id
        )

    @router.patch("/conversations/{conversation_id}")
    async def update_conversation(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        body: ConversationUpdateBody,
    ) -> Any:
        return await current(request).conversations.rename(
            principal(request),
            workspace_id,
            conversation_id,
            body.title,
            expected_revision=body.expected_revision,
        )

    @router.get("/conversations/{conversation_id}/profiles")
    async def get_profiles(request: Request, workspace_id: str, conversation_id: str) -> Any:
        items = await current(request).conversations.profiles(
            principal(request), workspace_id, conversation_id
        )
        return {
            "conversation_id": conversation_id,
            "items": [item.model_dump(mode="json") for item in items],
        }

    @router.put("/conversations/{conversation_id}/project")
    async def set_conversation_project(
        request: Request, workspace_id: str, conversation_id: str,
        body: ConversationProjectBody,
    ) -> Any:
        return await current(request).conversations.set_project(
            principal(request), workspace_id, conversation_id, body.project_id,
            expected_revision=body.expected_revision, request_key=body.request_key,
        )

    @router.get("/conversations/{conversation_id}/members")
    async def get_members(request: Request, workspace_id: str, conversation_id: str) -> Any:
        return await current(request).conversations.members(
            principal(request), workspace_id, conversation_id
        )

    @router.put("/conversations/{conversation_id}/members")
    async def change_member(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        body: MemberBody,
    ) -> Any:
        return await current(request).conversations.set_member(
            principal(request),
            workspace_id,
            conversation_id,
            body.participant,
            expected_revision=body.expected_revision,
            status=body.status,
            share_history=body.share_history,
        )

    @router.get("/conversations/{conversation_id}/topics")
    async def list_topics(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Any:
        items = await current(request).conversations.list_topics(
            principal(request), workspace_id, conversation_id, limit=limit,
        )
        return {"items": list(items)}

    @router.post("/conversations/{conversation_id}/topics")
    async def create_topic(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        body: TopicBody,
    ) -> Any:
        topic_id = await current(request).conversations.create_topic(
            principal(request),
            workspace_id,
            conversation_id,
            body.title,
            topic_id=body.topic_id,
        )
        return {"topic_id": topic_id}

    @router.post("/conversations/{conversation_id}/messages")
    async def send_message(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        body: MessageBody,
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "message")
        result = await current(request).messages.accept(
            MessageRequest(conversation_id=conversation_id, **body.model_dump(mode="python")),
            sender=grant.requester,
            origin=MessageOrigin(source="krim"),
            grant=grant,
        )
        # Grant snapshots belong to the host. Public acceptance exposes status and links only.
        return {
            "message": result.message.model_dump(mode="json"),
            "replayed": result.replayed,
            "deliveries": [
                {"id": d.id, "target": d.target.model_dump(mode="json"), "status": d.status}
                for d in result.deliveries
            ],
        }

    @router.get("/conversations/{conversation_id}/messages")
    async def get_messages(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        after_seq: int = Query(default=0, ge=0),
        through_seq: int = Query(default=9007199254740991, ge=0),
        limit: int = Query(default=100, ge=1, le=200),
        topic_id: str | None = None,
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await current(request).messages.messages(
            grant,
            conversation_id=conversation_id,
            after_seq=after_seq,
            through_seq=through_seq,
            limit=limit,
            topic_id=topic_id,
        )

    @router.put("/conversations/{conversation_id}/messages/{message_id}")
    async def edit_message(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        message_id: str,
        body: MessageEdit,
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "message")
        return await current(request).messages.edit(
            message_id, body, sender=grant.requester, grant=grant
        )

    @router.get("/conversations/{conversation_id}/events")
    async def get_events(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        after_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await current(request).messages.events(
            grant, conversation_id=conversation_id, after_seq=after_seq, limit=limit
        )

    @router.get("/conversations/{conversation_id}/events/stream")
    async def stream_events(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        after_seq: int = Query(default=0, ge=0),
        heartbeat_seconds: float = Query(default=15.0, ge=1.0, le=60.0),
        follow: bool = Query(default=True),
    ) -> StreamingResponse:
        active_domain = current(request)
        grant = await grant_for(request, workspace_id, conversation_id, "read")

        async def frames() -> AsyncIterator[str]:
            cursor = after_seq
            last_heartbeat = time.monotonic()
            recheck_at = last_heartbeat + 5.0
            current_grant = grant
            try:
                while True:
                    if await request.is_disconnected():
                        return
                    now = time.monotonic()
                    if now >= recheck_at:
                        try:
                            current_grant = await grant_for(
                                request, workspace_id, conversation_id, "read",
                            )
                        except ServiceError as err:
                            yield (
                                "event: error\ndata: "
                                + encoded({"code": err.code})
                                + "\n\n"
                            )
                            return
                        recheck_at = now + 5.0
                    batch = await active_domain.messages.events(
                        current_grant,
                        conversation_id=conversation_id,
                        after_seq=cursor,
                        limit=200,
                    )
                    if batch:
                        for event in batch:
                            cursor = max(cursor, event.seq)
                            yield (
                                f"id: {event.seq}\n"
                                f"event: {event.kind}\n"
                                f"data: {encoded(event.model_dump(mode='json'))}\n\n"
                            )
                        last_heartbeat = time.monotonic()
                        continue
                    if not follow:
                        return
                    now = time.monotonic()
                    if now - last_heartbeat >= heartbeat_seconds:
                        yield ": heartbeat\n\n"
                        last_heartbeat = now
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                raise
            except ServiceError as err:
                yield "event: error\ndata: " + encoded({"code": err.code}) + "\n\n"
            except Exception:
                yield 'event: error\ndata: {"code":"storage_unavailable"}\n\n'

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @router.get("/conversations/{conversation_id}/deliveries")
    async def get_deliveries(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        after_id: str = "",
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await current(request).deliveries.list(
            grant, conversation_id=conversation_id, after_id=after_id, limit=limit
        )

    @router.post("/conversations/{conversation_id}/deliveries/{delivery_id}/cancel")
    async def cancel_delivery(
        request: Request,
        workspace_id: str,
        conversation_id: str,
        delivery_id: str,
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "control")
        exec_svc = getattr(collaboration(request), "execution", None)
        if exec_svc is not None and hasattr(exec_svc, "stop_delivery"):
            await exec_svc.stop_delivery(grant, delivery_id)
        else:
            await current(request).deliveries.cancel(grant, delivery_id)
        return {"cancelled": True}

    def execution_service(request: Request) -> Any:
        service = getattr(collaboration(request), "execution", None)
        if service is None:
            raise ServiceError("not_found", 404)
        return service

    @router.get("/conversations/{conversation_id}/agents/{agent_id}/workspace")
    async def get_peer_workspace(
        request: Request, workspace_id: str, conversation_id: str, agent_id: str,
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await execution_service(request).workspace_overview(
            grant, conversation_id, agent_id,
        )

    @router.put("/conversations/{conversation_id}/agents/{agent_id}/workspace")
    async def set_peer_workspace(
        request: Request, workspace_id: str, conversation_id: str, agent_id: str,
        body: PeerWorkspaceSelectionBody,
    ) -> Any:
        from krim_agent.collaboration.execution.workspace_contracts import (
            PeerWorkspaceSelectionRequest,
        )

        grant = await grant_for(request, workspace_id, conversation_id, "control")
        execution = execution_service(request)
        payload = selection_request_payload(body.model_dump(mode="json"))
        if any(key not in PeerWorkspaceSelectionRequest.model_fields for key in payload):
            raise ServiceError("workspace_contract_required")
        selection = PeerWorkspaceSelectionRequest.model_validate(payload)
        return await execution.set_workspace_selection(
            grant, conversation_id, agent_id, selection,
        )

    @router.post("/conversations/{conversation_id}/executions/{delivery_id}/workspace/collect")
    async def collect_peer_workspace(
        request: Request, workspace_id: str, conversation_id: str, delivery_id: str,
        body: PeerWorkspaceCollectBody,
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "control")
        return await execution_service(request).collect_workspace_artifact(
            grant, delivery_id, request_key=body.request_key,
            expected_preparation_revision=body.expected_preparation_revision,
        )

    async def submit_workspace_action(
        request: Request, workspace_id: str, conversation_id: str, delivery_id: str,
        body: PeerWorkspaceActionBody, kind: Literal["integrate", "discard"],
    ) -> Any:
        from krim_agent.collaboration.execution.workspace_contracts import (
            PeerWorkspaceActionRequest,
        )

        grant = await grant_for(request, workspace_id, conversation_id, "control")
        return await execution_service(request).artifact_operation(
            grant, delivery_id, PeerWorkspaceActionRequest(kind=kind, **body.model_dump()),
        )

    @router.post(
        "/conversations/{conversation_id}/executions/{delivery_id}/workspace/integrate",
        status_code=202,
    )
    async def integrate_peer_workspace(
        request: Request, workspace_id: str, conversation_id: str, delivery_id: str,
        body: PeerWorkspaceActionBody,
    ) -> Any:
        return await submit_workspace_action(
            request, workspace_id, conversation_id, delivery_id, body, "integrate",
        )

    @router.post(
        "/conversations/{conversation_id}/executions/{delivery_id}/workspace/discard",
        status_code=202,
    )
    async def discard_peer_workspace(
        request: Request, workspace_id: str, conversation_id: str, delivery_id: str,
        body: PeerWorkspaceActionBody,
    ) -> Any:
        return await submit_workspace_action(
            request, workspace_id, conversation_id, delivery_id, body, "discard",
        )

    @router.get("/conversations/{conversation_id}/workspace-actions/{action_id}")
    async def get_peer_workspace_action(
        request: Request, workspace_id: str, conversation_id: str, action_id: str,
    ) -> Any:
        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await execution_service(request).workspace_action(grant, action_id)

    @router.get("/conversations/{conversation_id}/agents/{agent_id}/workspace-review")
    async def get_peer_workspace_review(
        request: Request, workspace_id: str, conversation_id: str, agent_id: str,
        delivery_id: Key | None = None,
    ) -> Any:
        from krim_agent.collaboration.execution.workspace_review import workspace_review

        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await workspace_review(
            execution_service(request), grant, conversation_id, agent_id, delivery_id,
        )

    @router.get("/conversations/{conversation_id}/agents/{agent_id}/previews")
    async def get_peer_previews(
        request: Request, workspace_id: str, conversation_id: str, agent_id: str,
        delivery_id: Key, run_id: Key,
    ) -> Any:
        from krim_agent.collaboration.execution.workspace_review import execution_previews

        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await execution_previews(
            execution_service(request), grant, conversation_id, agent_id, delivery_id, run_id,
        )

    @router.get(
        "/conversations/{conversation_id}/executions/{delivery_id}"
        "/workspace/artifacts/{artifact_id}",
    )
    async def get_peer_workspace_artifact(
        request: Request, workspace_id: str, conversation_id: str,
        delivery_id: str, artifact_id: str,
    ) -> Any:
        from krim_agent.collaboration.execution.workspace_review import artifact_detail

        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await artifact_detail(
            execution_service(request), grant, conversation_id, delivery_id, artifact_id,
        )

    @router.get(
        "/conversations/{conversation_id}/executions/{delivery_id}"
        "/workspace/artifacts/{artifact_id}/file",
    )
    async def get_peer_workspace_artifact_file(
        request: Request, workspace_id: str, conversation_id: str,
        delivery_id: str, artifact_id: str,
        path: str = Query(min_length=1, max_length=512),
        side: Literal["source", "copy"] = "source",
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=65536, ge=1, le=65536),
    ) -> Any:
        from krim_agent.collaboration.execution.workspace_review import artifact_file

        grant = await grant_for(request, workspace_id, conversation_id, "read")
        return await artifact_file(
            execution_service(request), grant, conversation_id, delivery_id, artifact_id,
            path=path, side=side, offset=offset, limit=limit,
        )

    app.include_router(router)
