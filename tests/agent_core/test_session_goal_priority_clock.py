"""Goal/user ordering follows durable turn order when the wall clock moves back."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from krim_agent.contracts import ServiceError
from krim_agent.goals.contracts import GoalControlRequest
from krim_agent.security import LOCAL
from krim_agent.sessions.types import TurnRequest
from krim_agent.storage.goal_models import goal_continuations
from tests.agent_core.test_session_goal_scheduler import (
    WAIT_SECONDS,
    WORKSPACE,
    GatedProvider,
    complete_turn,
    create_goal,
    create_session,
    scheduler_application,
    session_turns,
    submit,
    wait_for_internal,
    wait_until,
)


@pytest.mark.asyncio
async def test_new_user_supersedes_old_intent_after_wall_clock_rollback(tmp_path, monkeypatch):
    import krim_agent.goals.service as goal_module

    provider = GatedProvider()
    async with scheduler_application(
        tmp_path / "priority-clock.sqlite", provider=provider, max_active_runs=1,
    ) as (app, _):
        session = await create_session(app, "clock-session")
        origin = await complete_turn(app, session, "clock-origin", "已有目标来源")
        blocker = await create_session(app, "clock-blocker")
        await submit(app, blocker, "clock-hold", "/hold-slot")
        await asyncio.wait_for(provider.hold_started.wait(), WAIT_SECONDS)

        # Keep unrelated clocks untouched. This models an intent persisted before
        # an OS wall-clock correction: later real-user timestamps can be smaller.
        future = origin.created_at + 3600
        with monkeypatch.context() as patch:
            patch.setattr(goal_module, "time", SimpleNamespace(time=lambda: future))
            await create_goal(app, session, origin)
            internal = await wait_for_internal(app, session.id, status="queued")
        assert len(internal) == 1

        async def queued_row(conn):
            return (await conn.execute(select(goal_continuations).where(
                goal_continuations.c.session_id == session.id,
                goal_continuations.c.status == "queued",
            ))).mappings().one()

        before = await app.store.work_read(queued_row)
        user_turn = await submit(app, session, "clock-user", "用户的新指令")
        assert before["created_at"] > user_turn.created_at
        assert internal[0].ordinal < user_turn.ordinal
        latest = await app.goals.latest_continuation(LOCAL, WORKSPACE, session.id)
        assert latest is not None and latest.status == "superseded"
        internal_after = next(
            turn for turn in await session_turns(app, session.id) if turn.id == internal[0].id
        )
        assert internal_after.status == "cancelled"
        assert user_turn.status == "queued"
        assert not provider.internal_started.is_set()

        await app.goals.control(
            LOCAL, WORKSPACE, session.id,
            GoalControlRequest(request_key="clock-pause", expected_revision=1), action="pause",
        )
        provider.release_hold.set()
        blocker_turn = (await session_turns(app, blocker.id))[0]
        await app.sessions.wait(LOCAL, WORKSPACE, blocker.id, blocker_turn.id)
        accepted = await app.sessions.wait(LOCAL, WORKSPACE, session.id, user_turn.id)
        assert accepted.status == "completed"
        assert not provider.internal_started.is_set()


@pytest.mark.asyncio
async def test_new_user_cancels_older_internal_turn_with_future_timestamp(tmp_path, monkeypatch):
    import krim_agent.storage.sessions as session_sql

    provider = GatedProvider()
    async with scheduler_application(
        tmp_path / "turn-clock.sqlite", provider=provider, max_active_runs=1,
    ) as (app, _):
        session = await create_session(app, "turn-clock-session")
        origin = await complete_turn(app, session, "turn-clock-origin", "已有目标来源")
        blocker = await create_session(app, "turn-clock-blocker")
        await submit(app, blocker, "turn-clock-hold", "/hold-slot")
        await asyncio.wait_for(provider.hold_started.wait(), WAIT_SECONDS)

        # The intent remains on the real clock; only its later internal Turn row
        # uses the pre-correction wall clock. Its ordinal remains before the user.
        with monkeypatch.context() as patch:
            patch.setattr(
                session_sql, "time", SimpleNamespace(time=lambda: origin.created_at + 3600),
            )
            await create_goal(app, session, origin)
            internal = await wait_for_internal(app, session.id, status="queued")
        user_turn = await submit(app, session, "turn-clock-user", "用户的新指令")
        assert internal[0].created_at > user_turn.created_at
        assert internal[0].ordinal < user_turn.ordinal
        latest = await app.goals.latest_continuation(LOCAL, WORKSPACE, session.id)
        assert latest is not None and latest.status == "superseded"
        current = next(turn for turn in await session_turns(app, session.id)
                       if turn.id == internal[0].id)
        assert current.status == "cancelled"
        assert user_turn.status == "queued"
        assert not provider.internal_started.is_set()
        await app.goals.control(
            LOCAL, WORKSPACE, session.id,
            GoalControlRequest(request_key="turn-clock-pause", expected_revision=1), action="pause",
        )


@pytest.mark.asyncio
async def test_old_user_replay_preserves_newer_resume_intent(tmp_path):
    provider = GatedProvider()
    async with scheduler_application(
        tmp_path / "resume-replay.sqlite", provider=provider, max_active_runs=1,
    ) as (app, _):
        session = await create_session(app, "resume-replay-session")
        origin = await complete_turn(app, session, "resume-replay-origin", "已有目标来源")
        blocker = await create_session(app, "resume-replay-blocker")
        await submit(app, blocker, "resume-replay-hold", "/hold-slot")
        await asyncio.wait_for(provider.hold_started.wait(), WAIT_SECONDS)
        await create_goal(app, session, origin)
        old_internal = await wait_for_internal(app, session.id, status="queued")
        await app.goals.control(
            LOCAL, WORKSPACE, session.id,
            GoalControlRequest(request_key="resume-replay-pause", expected_revision=1),
            action="pause",
        )

        async def old_cancelled():
            return next((turn for turn in await session_turns(app, session.id)
                         if turn.id == old_internal[0].id and turn.status == "cancelled"), None)

        await wait_until(old_cancelled)
        await app.goals.control(
            LOCAL, WORKSPACE, session.id,
            GoalControlRequest(request_key="resume-replay-resume", expected_revision=2),
            action="resume",
        )
        resumed = await app.goals.latest_continuation(LOCAL, WORKSPACE, session.id)
        assert resumed is not None and resumed.status == "queued"
        replay = await app.sessions.submit(
            LOCAL, WORKSPACE, session.id,
            TurnRequest(request_key=origin.request_key, text=origin.text,
                        expected_revision=origin.accepted_revision),
        )
        assert replay.id == origin.id and replay.status == "completed"
        after = await app.goals.latest_continuation(LOCAL, WORKSPACE, session.id)
        assert after is not None and after.continue_key == resumed.continue_key
        assert after.status == "queued"
        await app.goals.control(
            LOCAL, WORKSPACE, session.id,
            GoalControlRequest(request_key="resume-replay-finish", expected_revision=3),
            action="pause",
        )


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.asyncio
async def test_user_supersedes_committed_intent_before_internal_enqueue(
    tmp_path, monkeypatch, rollback,
):
    import krim_agent.goals.service as goal_module

    provider = GatedProvider()
    async with scheduler_application(
        tmp_path / "before-enqueue.sqlite", provider=provider, max_active_runs=1,
    ) as (app, _):
        session = await create_session(app, "before-enqueue-session")
        origin = await complete_turn(app, session, "before-enqueue-origin", "已有目标来源")
        blocker = await create_session(app, "before-enqueue-blocker")
        await submit(app, blocker, "before-enqueue-hold", "/hold-slot")
        await asyncio.wait_for(provider.hold_started.wait(), WAIT_SECONDS)
        enqueue_started, release_enqueue, enqueue_done = (
            asyncio.Event(), asyncio.Event(), asyncio.Event()
        )
        original_enqueue = app.sessions.enqueue
        rejected = []

        async def hold_enqueue(request):
            enqueue_started.set()
            await release_enqueue.wait()
            try:
                await original_enqueue(request)
            except ServiceError as error:
                rejected.append(error.code)
                raise
            finally:
                enqueue_done.set()

        monkeypatch.setattr(app.sessions, "enqueue", hold_enqueue)
        try:
            with monkeypatch.context() as patch:
                if rollback:
                    patch.setattr(
                        goal_module, "time", SimpleNamespace(time=lambda: origin.created_at + 3600),
                    )
                await create_goal(app, session, origin)
                await asyncio.wait_for(enqueue_started.wait(), WAIT_SECONDS)
            before = await app.goals.latest_continuation(LOCAL, WORKSPACE, session.id)
            assert before is not None and before.status == "queued"
            assert len(await session_turns(app, session.id)) == 1
            user_turn = await submit(app, session, "before-enqueue-user", "用户的新指令")
            latest = await app.goals.latest_continuation(LOCAL, WORKSPACE, session.id)
            assert latest is not None and latest.status == "superseded"
            assert user_turn.status == "queued"
        finally:
            release_enqueue.set()
        await asyncio.wait_for(enqueue_done.wait(), WAIT_SECONDS)
        assert rejected == ["input_revision_conflict"]
        assert len(await session_turns(app, session.id)) == 2
        assert not provider.internal_started.is_set()
        await app.goals.control(
            LOCAL, WORKSPACE, session.id,
            GoalControlRequest(request_key="before-enqueue-pause", expected_revision=1),
            action="pause",
        )


@pytest.mark.parametrize("later_source", [False, True])
@pytest.mark.asyncio
async def test_old_user_replay_preserves_automatic_intent_before_enqueue(
    tmp_path, monkeypatch, later_source,
):
    import krim_agent.goals.service as goal_module

    provider = GatedProvider()
    async with scheduler_application(
        tmp_path / "automatic-replay.sqlite", provider=provider,
    ) as (app, _):
        session = await create_session(app, "automatic-replay-session")
        origin = await complete_turn(app, session, "automatic-replay-origin", "已有目标来源")
        source = origin
        if later_source:
            source = await complete_turn(app, session, "automatic-replay-later", "后来完成的一轮")
        enqueue_started, release_enqueue, enqueue_done = (
            asyncio.Event(), asyncio.Event(), asyncio.Event()
        )
        original_enqueue = app.sessions.enqueue
        requests = []

        async def hold_enqueue(request):
            requests.append(request)
            enqueue_started.set()
            await release_enqueue.wait()
            try:
                await original_enqueue(request)
            finally:
                enqueue_done.set()

        monkeypatch.setattr(app.sessions, "enqueue", hold_enqueue)
        try:
            # A newer automatic intent can have an older wall-clock value. Its
            # source ordinal, rather than created_at, protects it from old replay.
            with monkeypatch.context() as patch:
                patch.setattr(
                    goal_module, "time", SimpleNamespace(time=lambda: origin.created_at - 3600),
                )
                await create_goal(app, session, origin)
                await asyncio.wait_for(enqueue_started.wait(), WAIT_SECONDS)
            assert len(requests) == 1 and requests[0].source_turn_id == source.id
            before = await app.goals.latest_continuation(LOCAL, WORKSPACE, session.id)
            assert before is not None and before.status == "queued"
            assert before.created_at < origin.created_at
            replay = await app.sessions.submit(
                LOCAL, WORKSPACE, session.id,
                TurnRequest(request_key=origin.request_key, text=origin.text,
                            expected_revision=origin.accepted_revision),
            )
            assert replay.id == origin.id and replay.status == "completed"
            after = await app.goals.latest_continuation(LOCAL, WORKSPACE, session.id)
            assert after is not None and after.continue_key == before.continue_key
            assert after.status == "queued"
        finally:
            release_enqueue.set()
        await asyncio.wait_for(enqueue_done.wait(), WAIT_SECONDS)
        internal = await wait_for_internal(app, session.id)
        assert len(internal) == 1
        assert internal[0].request_key == requests[0].turn_request_key
        await app.goals.control(
            LOCAL, WORKSPACE, session.id,
            GoalControlRequest(request_key="automatic-replay-pause", expected_revision=1),
            action="pause",
        )
