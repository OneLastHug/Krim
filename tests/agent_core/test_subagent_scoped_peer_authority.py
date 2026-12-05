"""A real peer segment never lends its child history across a revoked reader grant."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from sqlalchemy import update

from krim_agent.api.server import create_app
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.composition import open_application
from krim_agent.subagents.configuration import SubagentsConfiguration
from tests.agent_core.test_collaboration_execution import install, seed, send
from tests.agent_core.test_subagent_api import seed_tree
from tests.agent_core.test_subagent_scoped_history import started
from tests.support.fake_provider import FakeProvider


@pytest.mark.asyncio
async def test_peer_reader_grant_revocation_closes_old_and_new_history_routes(tmp_path: Path):
    import time

    from krim_agent.storage.collaboration_models import collab_grants

    app = await open_application(
        tmp_path / "peer-reader.sqlite",
        provider=FakeProvider(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
        subagent_configuration=SubagentsConfiguration(enabled=True),
    )
    try:
        execution = await install(app)
        grant = await seed(app, names=("alpha",), may_delegate=True)
        await send(app, grant, targets=("alpha",))
        claim = await execution.deliveries.claim("g4-reader", now=time.time(), lease_seconds=90)
        launch = await execution.bind(claim)
        # No model execution is needed for this read boundary; a real Session/segment/grant exists.
        tree, member, task, _ = await seed_tree(app, launch.session_id)
        run = await started(app, tree, member, task["task_id"], "peer-reader-child")
        from krim_agent.security import LOCAL
        from krim_agent.subagents.scoped import ScopedSubagents

        await ScopedSubagents(
            app, LOCAL, "local", launch.session_id, member["agent"]["agent_id"]
        ).scope()
        web = create_app(application=app)
        async with (
            web.router.lifespan_context(web),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1"
            ) as client,
        ):
            base = f"/v2/workspaces/local/sessions/{launch.session_id}/subagents/"
            base += member["agent"]["agent_id"]
            response = await client.get(base + "/history/runs")
            assert response.status_code == 200, response.text
            assert response.json()["scope"]["peer_session_id"] == launch.session_id

            async def revoke(conn):
                await conn.execute(
                    update(collab_grants)
                    .where(
                        collab_grants.c.id == grant.grant_id,
                    )
                    .values(revoked=True)
                )

            await app.store.work_write(revoke, lambda: asyncio.sleep(0, result=None))
            for suffix in ("", "/history/runs", f"/runs/{run}/trace", f"/runs/{run}/events"):
                denied = await client.get(base + suffix)
                assert denied.status_code in {403, 409}, denied.text
                assert denied.json()["error"]["code"] in {"permission_denied", "unauthorized"}
    finally:
        await app.close()
