"""Revision-2 scoped history uses real storage and HTTP, including ownership failures."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update
from test_subagent_api import WORKSPACE, client_for, seed_tree

from krim_agent.contracts import RunRequest
from krim_agent.security import LOCAL
from krim_agent.sessions.types import SessionCreate
from krim_agent.storage.subagent_models import subagent_activations, subagent_trees
from krim_agent.subagents.scoped import ScopedSubagents, decode_cursor, encode_cursor
from krim_agent.subagents.scoped_control import ChildHandle, exact_write
from krim_agent.subagents.storage import SubagentStore
from krim_agent.subagents.types import SendMessage, SettleResult, StartTask


async def started(app: Any, tree: Any, reserved: Any, task_id: str, key: str) -> str:
    result = await SubagentStore(app.store).start_task(
        StartTask(
            agent_id=reserved["agent"]["agent_id"],
            task_id=task_id,
            activation_id=reserved["activation"]["activation_id"],
            request=RunRequest(text=key, request_key="ac-child." + key),
            target={"tree_id": tree["tree_id"]},
        )
    )
    return result["run_id"]


@pytest.mark.asyncio
async def test_scoped_history_two_runs_pages_and_precise_trace(tmp_path: Path) -> None:
    async with client_for(tmp_path / "history.sqlite") as (app, client):
        session = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="scoped-history",
                title="history",
                target_key="target-http",
            ),
        )
        tree, member, task, _ = await seed_tree(app, session.id)
        agent_id = member["agent"]["agent_id"]
        base = f"/v2/workspaces/local/sessions/{session.id}/subagents/{agent_id}"
        first_run = await started(app, tree, member, task["task_id"], "scoped-first")
        await app.store.append(first_run, "text", {"text": "first-run-only"})
        repo = SubagentStore(app.store)
        await repo.settle_result(
            SettleResult(task_id=task["task_id"], stop_reason="completed", output={"text": "done"})
        )
        receipt = await repo.accept_message(
            SendMessage(
                tree_id=tree["tree_id"],
                target_id=agent_id,
                kind="task",
                body={"text": "second task"},
                send_key="scoped-second-task",
            )
        )
        second_run = await started(app, tree, member, receipt["task_id"], "scoped-second")
        await app.store.append(second_run, "text", {"text": "second-run-only"})
        page = await client.get(base + "/history/runs", params={"limit": 1})
        assert page.status_code == 200, page.text
        first = page.json()
        assert [row["run_id"] for row in first["runs"]] == [first_run]
        assert first["scope"]["session_id"] == session.id
        assert first["scope"]["principal_id"] == LOCAL.principal_id
        assert first["scope"]["range"] == "session"
        assert first["next_cursor"]
        more = await client.get(
            base + "/history/runs", params={"limit": 1, "cursor": first["next_cursor"]}
        )
        assert [row["run_id"] for row in more.json()["runs"]] == [second_run]
        assert more.json()["next_cursor"] is None
        tasks = await client.get(base + "/history/tasks", params={"limit": 1})
        assert tasks.json()["tasks"][0]["ordinal"] == 1
        assert tasks.json()["next_cursor"]
        bad_kind = await client.get(
            base + "/history/tasks", params={"cursor": first["next_cursor"]}
        )
        assert bad_kind.status_code == 422
        old = await client.get(base + f"/runs/{first_run}")
        assert old.status_code == 200, old.text
        assert old.json()["scope"]["capabilities"] == {
            "read": True,
            "write": False,
            "approve": False,
        }
        events = await client.get(base + f"/runs/{first_run}/events", params={"limit": 1})
        assert events.status_code == 200, events.text
        assert events.json()["next_cursor"]
        tail = await client.get(
            base + f"/runs/{first_run}/events",
            params={"cursor": events.json()["next_cursor"], "limit": 64},
        )
        assert any(event["data"].get("text") == "first-run-only" for event in tail.json()["events"])
        wrong_cursor = await client.get(
            base + f"/runs/{second_run}/events", params={"cursor": events.json()["next_cursor"]}
        )
        assert wrong_cursor.status_code == 422
        trace = await client.get(base + f"/runs/{first_run}/trace")
        assert trace.status_code == 200, trace.text
        assert trace.json()["scope"]["run_id"] == first_run
        assert first["runs"][0]["trace_id"] != more.json()["runs"][0]["trace_id"]


@pytest.mark.asyncio
async def test_scope_rejects_cross_session_member_and_run(tmp_path: Path) -> None:
    async with client_for(tmp_path / "forged.sqlite") as (app, client):
        one = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="scoped-one",
                title="one",
                target_key="target-http",
            ),
        )
        two = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="scoped-two",
                title="two",
                target_key="target-http",
            ),
        )
        tree1, member1, task1, _ = await seed_tree(app, one.id)
        tree2, member2, task2, _ = await seed_tree(app, two.id)
        run1 = await started(app, tree1, member1, task1["task_id"], "forged-one")
        run2 = await started(app, tree2, member2, task2["task_id"], "forged-two")
        aid1, aid2 = member1["agent"]["agent_id"], member2["agent"]["agent_id"]
        base = f"/v2/workspaces/local/sessions/{one.id}/subagents"
        for suffix in (
            f"/{aid2}/scope",
            f"/{aid1}/runs/{run2}/events",
            f"/{aid1}/runs/{run2}/trace",
            f"/{aid2}/runs/{run1}",
        ):
            response = await client.get(base + suffix)
            assert response.status_code == 404, response.text
        turn_filter = await client.get(
            base + f"/{aid1}/history/runs", params={"root_turn_id": "not-this-turn"}
        )
        assert turn_filter.status_code == 404


@pytest.mark.asyncio
async def test_stale_activation_fence_is_checked_inside_effect_transaction(tmp_path: Path) -> None:
    async with client_for(tmp_path / "fence.sqlite") as (app, _):
        session = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="scoped-fence",
                title="fence",
                target_key="target-http",
            ),
        )
        tree, member, task, _ = await seed_tree(app, session.id)
        reader = ScopedSubagents(app, LOCAL, "local", session.id, member["agent"]["agent_id"])
        scope = await reader.scope()
        handle = ChildHandle(
            fence=scope["fence"], activation_id=scope["activation_id"], task_id=scope["task_id"]
        )
        effects: list[str] = []

        async def attempt(guard: Any) -> Any:
            async def drift(conn: Any) -> None:
                await conn.execute(
                    update(subagent_trees)
                    .where(
                        subagent_trees.c.id == tree["tree_id"],
                    )
                    .values(revision=subagent_trees.c.revision + 1)
                )

            await app.store.work_write(drift, lambda: _none())

            async def commit(conn: Any) -> None:
                await guard(conn)
                effects.append("must-not-happen")

            return await app.store.work_write(commit, lambda: _none())

        from krim_agent.contracts import ServiceError

        with pytest.raises(ServiceError, match="input_revision_conflict"):
            await exact_write(reader, handle, attempt)
        assert effects == []
        fresh = await reader.scope()
        assert fresh["fence"] != scope["fence"]

        async def close_activation(conn: Any) -> None:
            await conn.execute(
                update(subagent_activations)
                .where(
                    subagent_activations.c.id == handle.activation_id,
                )
                .values(status="released")
            )

        await app.store.work_write(close_activation, lambda: _none())
        with pytest.raises(ServiceError):
            await app.store.work_read(
                lambda conn: reader.check(
                    conn,
                    expected_fence=handle.fence,
                    operation="write",
                    current=True,
                )
            )


@pytest.mark.asyncio
async def test_root_turn_history_survives_tree_rebinding(tmp_path: Path) -> None:
    import time
    import uuid

    from sqlalchemy import insert

    from krim_agent.storage.models import turns
    from krim_agent.storage.subagent_models import subagent_child_runs

    async with client_for(tmp_path / "turn-history.sqlite") as (app, client):
        session = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="scoped-turn-history",
                title="turns",
                target_key="target-http",
            ),
        )
        tree, member, task, _ = await seed_tree(app, session.id)
        run = await started(app, tree, member, task["task_id"], "turn-original")
        old_turn, new_turn = str(uuid.uuid4()), str(uuid.uuid4())

        async def bind(conn: Any) -> None:
            for ordinal, identity in enumerate((old_turn, new_turn), 1):
                await conn.execute(
                    insert(turns).values(
                        id=identity,
                        session_id=session.id,
                        workspace_id="local",
                        owner_id="local",
                        request_key="turn-" + identity,
                        request_hash="0" * 64,
                        text="seed",
                        status="completed",
                        ordinal=ordinal,
                        accepted_revision=ordinal,
                        run_id=None,
                        projection_version="1",
                        created_at=time.time(),
                    )
                )
            await conn.execute(
                update(subagent_child_runs)
                .where(
                    subagent_child_runs.c.run_id == run,
                )
                .values(owner_turn_id=old_turn)
            )
            await conn.execute(
                update(subagent_trees)
                .where(
                    subagent_trees.c.id == tree["tree_id"],
                )
                .values(root_turn_id=new_turn)
            )

        await app.store.work_write(bind, lambda: _none())
        base = f"/v2/workspaces/local/sessions/{session.id}/subagents"
        members = await client.get(base + "/scope/members", params={"root_turn_id": old_turn})
        assert members.status_code == 200, members.text
        assert [row["agent_id"] for row in members.json()["subagents"]] == [
            member["agent"]["agent_id"]
        ]
        agent = base + "/" + member["agent"]["agent_id"]
        history = await client.get(agent + "/history/runs", params={"root_turn_id": old_turn})
        assert history.status_code == 200, history.text
        assert [row["run_id"] for row in history.json()["runs"]] == [run]
        assert history.json()["scope"]["root_turn_id"] == old_turn
        assert history.json()["scope"]["tree_root_turn_id"] == new_turn
        new_members = await client.get(base + "/scope/members", params={"root_turn_id": new_turn})
        assert new_members.status_code == 200
        assert new_members.json()["subagents"] == []


@pytest.mark.asyncio
async def test_read_rechecks_actor_after_data_load(tmp_path: Path, monkeypatch: Any) -> None:
    from krim_agent.contracts import ServiceError

    async with client_for(tmp_path / "revoke.sqlite") as (app, client):
        session = await app.sessions.create(
            LOCAL,
            WORKSPACE,
            SessionCreate(
                request_key="scoped-revoke",
                title="revoke",
                target_key="target-http",
            ),
        )
        tree, member, task, _ = await seed_tree(app, session.id)
        run = await started(app, tree, member, task["task_id"], "revoke-run")
        reader = ScopedSubagents(app, LOCAL, "local", session.id, member["agent"]["agent_id"])
        original = app.sessions._live_principal
        denied = False

        def live(actor: Any) -> Any:
            if denied:
                raise ServiceError("permission_denied", 403)
            return original(actor)

        monkeypatch.setattr(app.sessions, "_live_principal", live)

        async def revoke_after_load() -> Any:
            nonlocal denied
            value = await app.service.trace(run)
            denied = True
            return value

        with pytest.raises(ServiceError, match="permission_denied"):
            await reader.run_value(run, revoke_after_load)
        base = (
            f"/v2/workspaces/local/sessions/{session.id}/subagents/" + member["agent"]["agent_id"]
        )
        for suffix in ("", "/history/runs", f"/runs/{run}/trace"):
            response = await client.get(base + suffix)
            assert response.status_code == 403


async def _none() -> None:
    return None


def test_cursor_rejects_partition_and_malformed_values() -> None:
    from krim_agent.contracts import ServiceError

    token = encode_cursor("scope-a", "runs", [1.0, "run-a"])
    assert decode_cursor(token, "scope-a", "runs") == [1.0, "run-a"]
    for invalid in ("!", "e30", "x" * 2049):
        with pytest.raises(ServiceError):
            decode_cursor(invalid, "scope-a", "runs")
    with pytest.raises(ServiceError):
        decode_cursor(token, "scope-b", "runs")
