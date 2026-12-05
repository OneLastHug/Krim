"""Scoped mutations preserve original receipts without reusing stale execution handles."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, update
from test_subagent_api import client_for, seed_tree
from test_subagent_scoped_history import started

from krim_agent.contracts import ServiceError
from krim_agent.interaction.contracts import AnswerRequest, CancelRequest
from krim_agent.security import LOCAL, Membership, PrincipalContext
from krim_agent.sessions.types import SessionCreate
from krim_agent.storage.interaction_models import interaction_requests
from krim_agent.storage.models import runs
from krim_agent.subagents.scoped import ScopedSubagents
from krim_agent.subagents.scoped_control import (
    ChildAnswer,
    ChildCancel,
    answer_child,
    cancel_child,
)
from krim_agent.subagents.storage import SubagentStore
from krim_agent.subagents.types import SettleResult


async def none() -> None:
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ("answer", "cancel"))
async def test_interaction_guard_replay_checks_call_and_authority_after_completion(
    tmp_path: Path,
    action: str,
) -> None:
    async with client_for(tmp_path / (action + ".sqlite")) as (app, _):
        session = await app.sessions.create(
            LOCAL,
            "local",
            SessionCreate(
                request_key="scoped-replay-" + action,
                title="replay",
                target_key="target-http",
            ),
        )
        tree, member, task, _ = await seed_tree(app, session.id)
        run = await started(app, tree, member, task["task_id"], "replay-" + action)
        request_id = str(uuid.uuid4())

        async def park(conn):
            await conn.execute(update(runs).where(runs.c.id == run).values(status="awaiting"))
            await conn.execute(
                insert(interaction_requests).values(
                    id=request_id,
                    session_id=session.id,
                    workspace_id="local",
                    owner_id="local",
                    turn_id="owner-turn",
                    run_id=run,
                    request_key="question-" + action,
                    kind="user_input",
                    status="pending",
                    revision=1,
                    mode_revision=0,
                    payload={"questions": []},
                    response=None,
                    created_at=time.time(),
                    updated_at=time.time(),
                )
            )

        await app.store.work_write(park, none)
        await app.store.append(
            run,
            "user_input_request",
            {
                "request_id": request_id,
                "call_id": "exact-call",
                "name": "ask_user",
            },
        )
        reader = ScopedSubagents(app, LOCAL, "local", session.id, member["agent"]["agent_id"])
        scope = await reader.scope(run)
        common = {
            "fence": scope["fence"],
            "activation_id": scope["activation_id"],
            "task_id": scope["task_id"],
            "call_id": "exact-call",
        }
        body = (
            ChildAnswer(**common, reply=AnswerRequest(request_key="reply", expected_revision=1))
            if action == "answer"
            else ChildCancel(
                **common,
                reply=CancelRequest(request_key="reply", expected_revision=1),
            )
        )
        captured = []

        # Recording transport only: asserts the exact callable contract. Real ledger/resume
        # behavior is verified by C0's public integration suite, not replaced by this probe.
        async def capture(*args, guard):
            captured.append(guard)
            return {"status": "captured"}

        original = app.interactions
        app.interactions = SimpleNamespace(answer_scoped=capture, cancel_scoped=capture)
        try:
            settle = answer_child if action == "answer" else cancel_child
            await settle(reader, run, request_id, body)
            guard = captured[-1]
            await app.store.work_read(lambda conn: guard(conn, replay=False))
            await SubagentStore(app.store).settle_result(
                SettleResult(
                    task_id=task["task_id"],
                    stop_reason="completed",
                    output={"text": "done"},
                )
            )
            await app.store.work_read(lambda conn: guard(conn, replay=True))
            with pytest.raises(ServiceError):
                await app.store.work_read(lambda conn: guard(conn, replay=False))
            # A changed call must still fail in the receipt-only branch.
            wrong = body.model_copy(update={"call_id": "wrong-call"})
            await settle(reader, run, request_id, wrong)
            with pytest.raises(ServiceError, match="input_revision_conflict"):
                await app.store.work_read(lambda conn: captured[-1](conn, replay=True))
            actor = PrincipalContext(
                "local", 1, (Membership(workspace_id="local", approve=False),), True
            )
            unapproved = ScopedSubagents(
                app, actor, "local", session.id, member["agent"]["agent_id"]
            )
            with pytest.raises(ServiceError, match="permission_denied"):
                await settle(unapproved, run, request_id, body)
        finally:
            app.interactions = original
