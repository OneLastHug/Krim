"""Exact generated task IDs reach the transactional guard on COMMIT confirmation."""
from __future__ import annotations

import pytest
from sqlalchemy import func, select
from test_subagent_storage import build_tree, spawn_child

from krim_agent.contracts import ServiceError
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.storage.subagent_models import subagent_messages, subagent_tasks
from krim_agent.subagents.types import SendMessage, SettleResult


async def test_generated_followup_task_is_confirmed_with_exact_id(tmp_path, monkeypatch):
    store = await SQLiteStore.open(tmp_path / "confirm.sqlite")
    try:
        sub, tree, root, _, _ = await build_tree(store)
        reserved, spawned = await spawn_child(sub, tree["tree_id"], root, "lead/child", "child")
        await sub.settle_result(SettleResult(
            task_id=spawned["task_id"], stop_reason="completed", output={"text": "done"},
        ))
        target = reserved["agent"]["agent_id"]
        calls = []

        async def check(conn, *, replay=False, task_id=None):
            calls.append((replay, task_id))
            if task_id is not None:
                row = (await conn.execute(select(subagent_tasks).where(
                    subagent_tasks.c.id == task_id,
                ))).mappings().one()
                assert row["agent_id"] == target and row["tree_id"] == tree["tree_id"]
                assert row["run_id"] is None
                assert row["input"] == {"text": "follow up"}

        original = sub._submit

        async def lost_response(operation, confirm):
            result = await original(operation, confirm)
            confirmed = await confirm()
            assert confirmed is not None and confirmed["task_id"] == result["task_id"]
            return confirmed

        monkeypatch.setattr(sub, "_submit", lost_response)
        request = SendMessage(
            tree_id=tree["tree_id"], target_id=target, sender_id=root,
            kind="task", wake="queue_only", body={"text": "follow up"}, send_key="followup",
        )
        first = await sub.accept_message(request, task_guard=check)
        assert (True, first["task_id"]) in calls
        before = list(calls)
        second = await sub.accept_message(request, task_guard=check)
        assert second["task_id"] == first["task_id"] and second["created"] is False
        assert calls[len(before):] == [(True, first["task_id"]), (True, first["task_id"])]
        async def count(conn):
            return await conn.scalar(select(func.count()).select_from(subagent_messages).where(
                subagent_messages.c.target_id == target,
            ))
        assert await store.work_read(count) == 2  # initial task plus exactly one follow-up
        with pytest.raises(ServiceError, match="key_conflict"):
            await sub.accept_message(request.model_copy(update={"body": {"text": "changed"}}),
                                     task_guard=check)
    finally:
        await store.close()
