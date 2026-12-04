"""Environment preferences and real capability views; no provisioning side effects."""
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncConnection

from krim_agent.contracts import ServiceError, StrictModel
from krim_agent.execution_environments.contracts import EnvironmentMode
from krim_agent.execution_environments.views import session_capabilities
from krim_agent.storage import execution_environments as sql
from krim_agent.storage.sessions import read

from .sessions import application, principal


class EnvironmentPreferenceBody(StrictModel):
    mode: EnvironmentMode
    expected_revision: int = Field(ge=0)


def mount_execution_environments(app: FastAPI) -> None:
    router = APIRouter(prefix="/v2/workspaces/{workspace_id}")

    @router.get("/projects/{project_id}/execution-environment")
    async def project_environment(
        request: Request, workspace_id: str, project_id: str,
    ) -> dict[str, Any]:
        current, actor = application(request), principal(request)
        actor.member(workspace_id)

        async def load(conn: AsyncConnection) -> dict[str, Any]:
            project = await sql.project_row(conn, actor, project_id)
            if project["workspace_id"] != workspace_id:
                raise ServiceError("not_found", 404)
            preference = await sql.read_preference(conn, project_id)
            return asdict(preference) if preference else {
                "project_id": project_id, "mode": "auto", "revision": 0, "updated_at": 0.0,
            }

        result = await read(current.store, load)
        try:
            if current.environments is None:
                raise ServiceError("environment_not_configured", 503)
            decision = await current.environments.decide(
                principal=actor, project_id=project_id, requested=None,
            )
            result["resolved"] = decision.model_dump(mode="json")
            result["unavailable_reason"] = decision.unavailable
        except ServiceError as error:
            result["resolved"] = None
            result["unavailable_reason"] = error.code
        return result

    @router.put("/projects/{project_id}/execution-environment")
    async def set_project_environment(request: Request, workspace_id: str, project_id: str,
                                      body: EnvironmentPreferenceBody) -> dict[str, Any]:
        current, actor = application(request), principal(request)
        actor.member(workspace_id, write=True)

        async def authorize(conn: AsyncConnection) -> None:
            project = await sql.project_row(conn, actor, project_id)
            if project["workspace_id"] != workspace_id:
                raise ServiceError("not_found", 404)
        await read(current.store, authorize)
        # Persist the explicit choice even if not prepared yet. GET explains
        # what needs preparation; execution refuses rather than falling back.
        result = await sql.set_preference(
            current.store, principal=actor, project_id=project_id,
            mode=body.mode, expected_revision=body.expected_revision,
        )
        return asdict(result)

    @router.get("/sessions/{session_id}/execution-environment")
    async def session_environment(request: Request, workspace_id: str, session_id: str,
                                  run_id: str | None = None) -> dict[str, Any]:
        return await session_capabilities(
            application(request), principal(request), workspace_id, session_id, run_id,
        )

    app.include_router(router)
