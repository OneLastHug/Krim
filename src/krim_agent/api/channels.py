"""Authenticated channel management only; no generic unverified event endpoint.

C0 mounts this router and supplies application.channels. Actual provider
webhooks are S5 adapters: they authenticate raw requests before receive_verified.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, FastAPI, Request
from pydantic import Field

from krim_agent.channels.contracts import EndpointCreate, InstallationCreate
from krim_agent.collaboration.channel_contracts import ChannelCapabilities
from krim_agent.collaboration.contracts import Key, OpaqueId
from krim_agent.contracts import ServiceError, StrictModel

from .sessions import application, principal


class InstallationUpdate(StrictModel):
    request_key: Key
    expected_revision: int = Field(ge=1)
    active: bool
    capabilities: ChannelCapabilities | None = None


class IdentityChallengeRequest(StrictModel):
    external_user_id: OpaqueId


def _channels(request: Request) -> Any:
    current = application(request)
    result = getattr(current, "channels", None)
    collaboration = getattr(current, "collaboration", None)
    if result is None or collaboration is None:
        raise ServiceError("not_found", 404)
    collaboration._live()
    return result


def mount_channels(app: FastAPI) -> None:
    router = APIRouter()
    base = "/v3/channels"

    @router.get(base + "/installations")
    async def installations(workspace_id: str, request: Request) -> Any:
        values = await _channels(request).installations.list(principal(request), workspace_id)
        return {"items": [item.model_dump(mode="json") for item in values]}

    @router.post(base + "/installations", status_code=201)
    async def create(body: InstallationCreate, request: Request) -> Any:
        return (await _channels(request).installations.create(principal(request), body)).model_dump(
            mode="json",
        )

    @router.get(base + "/installations/{installation_id}")
    async def installation(installation_id: str, request: Request) -> Any:
        return (
            await _channels(request).installations.get(
                principal(request),
                installation_id,
            )
        ).model_dump(mode="json")

    @router.put(base + "/installations/{installation_id}")
    async def configure(
        installation_id: str,
        body: InstallationUpdate,
        request: Request,
    ) -> Any:
        return (
            await _channels(request).installations.configure(
                principal(request),
                installation_id,
                request_key=body.request_key,
                expected_revision=body.expected_revision,
                active=body.active,
                capabilities=body.capabilities,
            )
        ).model_dump(mode="json")

    @router.get(base + "/bindings")
    async def bindings(
        workspace_id: str,
        request: Request,
        conversation_id: str | None = None,
        installation_id: str | None = None,
        active_only: bool = True,
    ) -> Any:
        values = await _channels(request).installations.list_bindings(
            principal(request),
            workspace_id,
            conversation_id=conversation_id,
            installation_id=installation_id,
            active_only=active_only,
        )
        return {"items": [item.model_dump(mode="json") for item in values]}

    @router.post(base + "/bindings", status_code=201)
    async def binding(body: EndpointCreate, request: Request) -> Any:
        return (await _channels(request).installations.bind(principal(request), body)).model_dump(
            mode="json",
        )

    @router.delete(base + "/bindings/{binding_id}", status_code=204)
    async def unbind(binding_id: str, expected_revision: int, request: Request) -> None:
        await _channels(request).installations.unbind(
            principal(request),
            binding_id,
            expected_revision=expected_revision,
        )

    @router.post(base + "/installations/{installation_id}/identity-challenges", status_code=201)
    async def identity_challenge(
        installation_id: str,
        body: IdentityChallengeRequest,
        request: Request,
    ) -> Any:
        # The secret token is only returned to the authenticated initiating user.
        return (
            await _channels(request).identities.challenge(
                principal(request),
                installation_id,
                body.external_user_id,
            )
        ).model_dump(mode="json")

    @router.delete(
        base + "/installations/{installation_id}/identities/{external_user_id}", status_code=204
    )
    async def revoke(installation_id: str, external_user_id: str, request: Request) -> None:
        await _channels(request).identities.revoke(
            principal(request),
            installation_id,
            external_user_id,
        )

    app.include_router(router)
