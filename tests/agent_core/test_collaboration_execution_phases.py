"""A work-mode continuation preserves the original Turn/Run mapping."""

from __future__ import annotations

import asyncio
import time

from sqlalchemy import insert, select

from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.execution import phases
from krim_agent.composition import open_application
from krim_agent.providers.types import ModelText
from krim_agent.security import LOCAL
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage.collaboration_execution_models import (
    execution_continuations,
    execution_deliveries,
    execution_segments,
)
from tests.agent_core.test_collaboration_execution_application import (
    seed,
    send,
    terminal_deliveries,
)


async def test_two_phase_mapping_preserves_planner_and_selects_exact_current(tmp_path):
    class Model:
        async def stream(self, messages, tools):
            yield ModelText(text="done")

        async def close(self):
            return None

    app = await open_application(
        tmp_path / "phases.sqlite", provider=Model(),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    )
    try:
        grant = await seed(app, names=("alpha",))
        accepted = await send(app, grant, "original", targets=("alpha",))
        delivery = (await terminal_deliveries(app, 1))[0]
        identity = accepted.deliveries[0].id
        before = await app.store.work_read(lambda conn: phases.current(conn, identity))
        assert before["phase"] == 0 and before["is_current"]
        original = {key: before[key] for key in ("segment_id", "turn_id", "run_id")}
        session = await app.sessions.create(
            LOCAL, "local", SessionCreate(request_key="execution-session"),
        )
        turn = await app.sessions.submit(LOCAL, "local", session.id, TurnRequest(
            text="execution input", request_key="execution-input", expected_revision=0,
        ))
        async with asyncio.timeout(30):
            while True:
                current = await app.sessions.turn(LOCAL, "local", session.id, turn.id)
                if current.status not in {"queued", "running"}:
                    break
                await asyncio.sleep(0.02)

        async def add(conn):
            old_segment = (await conn.execute(select(execution_segments).where(
                execution_segments.c.id == original["segment_id"],
            ))).mappings().one()
            await conn.execute(insert(execution_segments).values(
                id="execution-segment", thread_id=old_segment["thread_id"], generation=2,
                context_key="b" * 64, grant=old_segment["grant"], agent=old_segment["agent"],
                workspace=None, session_id=session.id, created_at=time.time(),
            ))
            await conn.execute(insert(execution_continuations).values(
                delivery_id=identity, revision=3, state="continued", planner={"format": "test"},
                proposal={"mode": "shared"}, request_key="choice", request_hash="c" * 64,
                boundary={"format": "test"}, next_segment_id="execution-segment",
                next_session_id=session.id, next_turn_id=turn.id, next_run_id=current.run_id,
                next_launch={"turn_id": turn.id}, next_projection_hash="d" * 64,
                created_at=time.time(), updated_at=time.time(),
            ))

        await app.store.work_write(add, lambda: _none())
        history = await app.store.work_read(lambda conn: phases.history(conn, identity))
        assert len(history) == 2
        assert {key: history[0][key] for key in original} == original
        assert history[0]["is_current"] is False
        selected = await app.store.work_read(lambda conn: phases.current(conn, identity))
        assert selected["phase"] == 1 and selected["turn_id"] == turn.id
        old = await app.store.work_read(lambda conn: phases.by_run(conn, original["run_id"]))
        assert old["phase"] == 0
        assert await app.store.work_read(
            lambda conn: phases.by_run(conn, original["run_id"], current=True),
        ) is None
        new = await app.store.work_read(lambda conn: phases.by_run(conn, current.run_id))
        assert new["phase"] == 1 and new["is_current"]

        async def original_row(conn):
            return (await conn.execute(select(execution_deliveries).where(
                execution_deliveries.c.delivery_id == identity,
            ))).mappings().one()

        frozen = await app.store.work_read(original_row)
        assert {key: frozen[key] for key in original} == original
        assert delivery["launch"]["turn_id"] == original["turn_id"]
    finally:
        await app.close()


async def _none():
    return None
