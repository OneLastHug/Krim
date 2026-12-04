"""A peer's managed copy ID needs an explicit real-peer completion verifier."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from test_collaboration_workspace_resolution import isolated, setup

from krim_agent.contracts import ServiceError
from krim_agent.storage.collaboration_resource_models import collaboration_workspace_bindings


async def test_separate_copy_id_requires_peer_verifier(tmp_path):
    async with setup(tmp_path) as (store, service, host, grant, project):
        assignment, baseline = isolated(project, agent="peer-copy-unique")
        host.receipts.add("copy-ready")
        with pytest.raises(ServiceError, match="workspace_contract_required"):
            await service.register_isolated(
                agent_id="real-peer", grant=grant, assignment=assignment, baseline=baseline,
                operation_id="copy-ready",
            )
        assert await store.work_read(lambda conn: conn.scalar(
            select(collaboration_workspace_bindings.c.binding_id),
        )) is None


async def test_peer_completion_verifier_receives_real_peer_and_copy(tmp_path):
    async with setup(tmp_path) as (store, service, host, grant, project):
        assignment, baseline = isolated(project, agent="peer-copy-unique")
        host.receipts.add("copy-ready")
        seen = []

        async def verify(actual_grant, agent_id, actual_assignment, actual_baseline, op, conn):
            await host.verify(actual_grant, actual_assignment, actual_baseline, op, conn)
            if agent_id != "real-peer" or actual_assignment.agent_id != "peer-copy-unique":
                raise ServiceError("permission_denied", 403)
            seen.append((agent_id, actual_assignment, actual_baseline, op))

        service.verify_peer_isolated = verify
        binding = await service.register_isolated(
            agent_id="real-peer", grant=grant, assignment=assignment, baseline=baseline,
            operation_id="copy-ready",
        )
        row = await store.work_read(lambda conn: conn.execute(
            select(collaboration_workspace_bindings).where(
                collaboration_workspace_bindings.c.binding_id == binding.binding_id,
            ),
        ))
        saved = row.mappings().one()
        assert saved["agent_id"] == "real-peer"
        assert saved["assignment"]["agent_id"] == "peer-copy-unique"
        assert seen == [("real-peer", assignment, baseline, "copy-ready")]
        assert (await service.location(binding, grant=grant)).assignment == assignment


async def test_another_real_peer_cannot_register_an_approved_copy(tmp_path):
    async with setup(tmp_path) as (store, service, host, grant, project):
        assignment, baseline = isolated(project, agent="peer-copy-unique")
        host.receipts.add("copy-ready")

        async def verify(actual_grant, agent_id, actual_assignment, actual_baseline, op, conn):
            await host.verify(actual_grant, actual_assignment, actual_baseline, op, conn)
            if agent_id != "real-peer":
                raise ServiceError("permission_denied", 403)

        service.verify_peer_isolated = verify
        with pytest.raises(ServiceError, match="permission_denied"):
            await service.register_isolated(
                agent_id="other-peer", grant=grant, assignment=assignment, baseline=baseline,
                operation_id="copy-ready",
            )
        assert await store.work_read(lambda conn: conn.scalar(
            select(collaboration_workspace_bindings.c.binding_id),
        )) is None
