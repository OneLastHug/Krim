"""v2薄会话API；认证主体由LocalBoundary设置，业务只调用原服务。"""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import cast

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.composition import Application
from krim_agent.contracts import ApprovalReply, RunEvent, ServiceError, encoded
from krim_agent.security import PrincipalContext
from krim_agent.sessions.service import SessionService
from krim_agent.sessions.types import (
    ControlRequest,
    ControlView,
    SessionCreate,
    SessionView,
    TurnRequest,
    TurnView,
)


def principal(request: Request) -> PrincipalContext:
    return cast(PrincipalContext, request.state.principal)


def application(request: Request) -> Application:
    return cast(Application, request.app.state.application)


def service(request: Request) -> SessionService:
    result = application(request).sessions
    if result is None:
        raise ServiceError("schema_upgrade_required")
    return result


def stream_recheck(
    request: Request, workspace_id: str, session_id: str
) -> Callable[[], Awaitable[bool]] | None:
    """托管身份下每次SSE发送/心跳前复核；legacy模式返回None保持原行为。

    复核覆盖密钥轮换/吊销、账号停用与workspace授权（含owner权限：admin
    降member后不能继续他人会话的流）；权限撤销后终止，不只在建立连接
    时认证一次。token只在内存比较，不进入日志。
    """
    identities = getattr(application(request), "identities", None)
    if identities is None or not getattr(identities, "managed", False):
        return None
    authorization = getattr(request.state, "authorization", "")

    async def recheck() -> bool:
        try:
            current = identities.authenticate(authorization)
            # 按会话归属复核当前授权：成员仍在但失去owner/admin视图同样终止。
            await service(request).get(current, workspace_id, session_id)
        except ServiceError:
            return False
        return True

    return recheck


async def run_id(request: Request, workspace_id: str, session_id: str, turn_id: str) -> str:
    turn = await service(request).turn(principal(request), workspace_id, session_id, turn_id)
    if turn.run_id is None:
        raise ServiceError("not_terminal")
    return turn.run_id


def mount_sessions(app: FastAPI) -> None:
    router = APIRouter()

    @router.get("/v2/me")
    async def me(request: Request) -> dict[str, JsonValue]:
        actor = principal(request)
        current = application(request)
        targets = list(current.service.bindings)
        runtime = current.service.model_gateway
        if runtime is not None and runtime.templates and current.model_gateways is not None:
            configured = await current.model_gateways.get(actor.principal_id)
            if any(gateway.models for gateway in configured.gateways):
                targets.extend(key for key in runtime.templates if key not in targets)
        return {
            "principal_id": actor.principal_id,
            "generation": actor.generation,
            "legacy": actor.legacy,
            "target_keys": targets,
            "workspaces": [
                {
                    "workspace_id": m.workspace_id,
                    "role": m.role,
                    "approve": m.approve and m.role != "viewer",
                }
                for m in actor.memberships
            ],
        }

    @router.get("/v2/targets/{target_key}/tools")
    async def tool_catalog(target_key: str, request: Request) -> list[dict[str, JsonValue]]:
        principal(request)
        binding = application(request).service.bindings.get(target_key)
        if binding is None:
            raise ServiceError("not_found", 404)
        binding.assert_current()
        return [dict(spec.descriptor(), fingerprint=spec.fingerprint)
                for spec, _ in binding.loop.executor.registry._frozen]

    base = "/v2/workspaces/{workspace_id}/sessions"

    @router.get(base)
    async def listing(
        workspace_id: str,
        request: Request,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> list[SessionView]:
        return await service(request).list(principal(request), workspace_id, offset, limit)

    @router.post(base, status_code=201)
    async def create(workspace_id: str, body: SessionCreate, request: Request) -> SessionView:
        return await service(request).create(principal(request), workspace_id, body)

    @router.get(base + "/by-key/{key}")
    async def by_key(workspace_id: str, key: str, request: Request) -> SessionView:
        return await service(request).by_key(principal(request), workspace_id, key)

    @router.get(base + "/{session_id}")
    async def get(workspace_id: str, session_id: str, request: Request) -> SessionView:
        return await service(request).get(principal(request), workspace_id, session_id)

    @router.get(base + "/{session_id}/controls/by-key/{key}")
    async def control_by_key(
        workspace_id: str, session_id: str, key: str, request: Request
    ) -> ControlView:
        from krim_agent.storage.sessions import control_by_key as read_control

        await service(request).get(principal(request), workspace_id, session_id)
        return await read_control(application(request).store, session_id, key)

    @router.get(base + "/{session_id}/origin")
    async def origin(workspace_id: str, session_id: str, request: Request) -> dict[str, str]:
        from sqlalchemy import select

        from krim_agent.storage.session_origins import code_sessions
        from krim_agent.storage.sessions import read

        await service(request).get(principal(request), workspace_id, session_id)
        store = application(request).store

        async def load(conn: AsyncConnection) -> str | None:
            from krim_agent.storage.models import sessions

            return await conn.scalar(select(sessions.c.id).where(
                sessions.c.id == session_id, code_sessions(store.schema_version),
            ))

        return {"origin": "code" if await read(store, load) else "collaboration"}

    @router.post(base + "/{session_id}/rename")
    async def rename(
        workspace_id: str, session_id: str, body: ControlRequest, request: Request
    ) -> ControlView:
        return await service(request).control(
            principal(request), workspace_id, session_id, "rename", body
        )

    @router.post(base + "/{session_id}/close")
    async def close(
        workspace_id: str, session_id: str, body: ControlRequest, request: Request
    ) -> ControlView:
        return await service(request).control(
            principal(request), workspace_id, session_id, "close", body
        )

    @router.post(base + "/{session_id}/resume")
    async def resume(
        workspace_id: str, session_id: str, body: ControlRequest, request: Request
    ) -> ControlView:
        return await service(request).control(
            principal(request), workspace_id, session_id, "resume", body
        )

    @router.get(base + "/{session_id}/turns")
    async def history(
        workspace_id: str,
        session_id: str,
        request: Request,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> list[TurnView]:
        return await service(request).turns(
            principal(request), workspace_id, session_id, offset, limit
        )

    @router.post(base + "/{session_id}/turns", status_code=202)
    async def submit(
        workspace_id: str, session_id: str, body: TurnRequest, request: Request
    ) -> TurnView:
        return await service(request).submit(principal(request), workspace_id, session_id, body)

    @router.get(base + "/{session_id}/turns/by-key/{key}")
    async def turn_by_key(
        workspace_id: str, session_id: str, key: str, request: Request
    ) -> TurnView:
        return await service(request).turn_by_key(principal(request), workspace_id, session_id, key)

    @router.get(base + "/{session_id}/turns/{turn_id}")
    async def turn(workspace_id: str, session_id: str, turn_id: str, request: Request) -> TurnView:
        return await service(request).turn(principal(request), workspace_id, session_id, turn_id)

    @router.post(base + "/{session_id}/turns/{turn_id}/cancel")
    async def cancel(
        workspace_id: str, session_id: str, turn_id: str, body: ControlRequest, request: Request
    ) -> ControlView:
        return await service(request).control(
            principal(request), workspace_id, session_id, "cancel_turn", body, turn_id=turn_id
        )

    @router.get(base + "/{session_id}/turns/{turn_id}/events")
    async def events(
        workspace_id: str,
        session_id: str,
        turn_id: str,
        request: Request,
        from_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=64, ge=1, le=64),
    ) -> list[RunEvent]:
        value = await service(request).turn(principal(request), workspace_id, session_id, turn_id)
        if value.run_id is None:
            return []
        return await application(request).service.events(value.run_id, from_seq, limit)

    @router.get(base + "/{session_id}/turns/{turn_id}/result")
    async def result(
        workspace_id: str, session_id: str, turn_id: str, request: Request
    ) -> dict[str, JsonValue]:
        value = await application(request).service.result(
            await run_id(request, workspace_id, session_id, turn_id)
        )
        return cast(dict[str, JsonValue], value.model_dump(mode="json"))

    @router.get(base + "/{session_id}/turns/{turn_id}/trace")
    async def trace(
        workspace_id: str, session_id: str, turn_id: str, request: Request
    ) -> dict[str, JsonValue]:
        value = await application(request).service.trace(
            await run_id(request, workspace_id, session_id, turn_id)
        )
        return {
            "session_id": session_id,
            "turn_id": turn_id,
            "trace": value.model_dump(mode="json"),
        }

    @router.get(base + "/{session_id}/turns/{turn_id}/approvals")
    async def approvals(
        workspace_id: str, session_id: str, turn_id: str, request: Request
    ) -> list[dict[str, JsonValue]]:
        value = await service(request).turn(principal(request), workspace_id, session_id, turn_id)
        if value.run_id is None:
            return []
        return await application(request).service.approvals(value.run_id)

    @router.post(base + "/{session_id}/turns/{turn_id}/approvals/{request_id}")
    async def reply(
        workspace_id: str,
        session_id: str,
        turn_id: str,
        request_id: str,
        body: ApprovalReply,
        request: Request,
    ) -> ControlView:
        session = await service(request).get(
            principal(request), workspace_id, session_id, approve=True
        )
        return await service(request).control(
            principal(request),
            workspace_id,
            session_id,
            "approval",
            ControlRequest(request_key=body.request_key, expected_revision=session.revision),
            turn_id=turn_id,
            approval=body,
            request_id=request_id,
        )

    @router.get(base + "/{session_id}/turns/{turn_id}/stream")
    async def stream(
        workspace_id: str,
        session_id: str,
        turn_id: str,
        request: Request,
        from_seq: int = Query(default=0, ge=0),
    ) -> StreamingResponse:
        runs = application(request).service
        current_id = await run_id(request, workspace_id, session_id, turn_id)
        await runs.events(current_id, from_seq, 1)
        recheck = stream_recheck(request, workspace_id, session_id)

        async def frames() -> AsyncIterator[str]:
            try:
                async for event in runs.stream(current_id, from_seq):
                    if recheck is not None and not await recheck():
                        # 权限撤销/密钥失效：终止流，让客户端以新凭据重连。
                        yield 'event: error\ndata: {"code":"unauthorized"}\n\n'
                        return
                    yield (
                        ": heartbeat\n\n"
                        if event is None
                        else "id: "
                        + str(event.seq)
                        + "\nevent: "
                        + event.kind
                        + "\ndata: "
                        + encoded(event.model_dump(mode="json"))
                        + "\n\n"
                    )
            except Exception:
                yield 'event: error\ndata: {"code":"storage_unavailable"}\n\n'

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    app.include_router(router)
