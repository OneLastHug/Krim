"""Repeated collections retain independent immutable request-key identities."""
from test_peer_workspace_lifecycle import lifecycle_database, ready_lifecycle


async def test_collect_same_patch_with_new_key_preserves_both_artifacts(tmp_path):
    async with lifecycle_database(tmp_path) as engine, engine.begin() as conn:
        lifecycle, _, _, _, _, _, artifact_ops = await ready_lifecycle(tmp_path, conn)
        await lifecycle.mark_write(conn, "prepare")
        patch = await artifact_ops.collect()
        arguments = {"source_run_id": "root-run", "expected_write_revision": 1, "patch": patch}
        first = await lifecycle.save_artifact(conn, "prepare", request_key="first", **arguments)
        replay = await lifecycle.save_artifact(conn, "prepare", request_key="first", **arguments)
        assert replay == first
        second = await lifecycle.save_artifact(conn, "prepare", request_key="second", **arguments)
        assert second.id != first.id
        assert second.patch == first.patch
        assert await lifecycle.save_artifact(
            conn, "prepare", request_key="second", **arguments,
        ) == second
        from sqlalchemy import select

        from krim_agent.storage.peer_workspace_models import peer_workspace_artifacts

        ids = set((await conn.execute(select(peer_workspace_artifacts.c.id))).scalars())
        assert ids == {first.id, second.id}
