"""G4 real SDK/SQLite/HTTP controls; no replacement cancellation or approval ports."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr
from sqlalchemy import select

from krim_agent.api.server import create_app
from krim_agent.composition import open_application
from krim_agent.config import Settings
from krim_agent.contracts import TERMINAL, ApprovalReply
from krim_agent.providers.types import ModelText, ModelToolCall
from krim_agent.security import AccessPolicy, Credential, Membership
from krim_agent.storage.subagent_models import subagent_child_runs, subagent_messages
from krim_agent.subagents.configuration import SubagentProfileConfiguration, SubagentsConfiguration
from krim_agent.tools.core import ToolSpec
from krim_agent.tools.registry import ToolRegistry
from tests.agent_core.test_subagent_collaboration import (
    ReadProbe,
    Scripted,
    Step,
    first_turn,
    message_inputs,
)


class LiveScripted(Scripted):
    """Test-only gates outlive HTTP/SQLite I/O; production deadlines are untouched."""

    async def stream(self, messages: Any, tools: Any) -> Any:
        index = self.requests
        self.requests += 1
        history = list(messages)
        self.histories.append(history)
        step = (
            self.steps[index]
            if index < len(self.steps)
            else Step(
                deltas=(ModelText(text=self.fallback),),
            )
        )
        if step.entered is not None:
            step.entered.set()
        for gate in step.wait:
            await asyncio.wait_for(gate.wait(), 75)
        if step.raises is not None:
            raise step.raises
        for delta in step.deltas:
            yield delta


async def wait_for(check: Any, *, seconds: float = 30) -> Any:
    """Poll persisted outcomes; sampling order itself is controlled with Events."""
    async with asyncio.timeout(seconds):
        while True:
            value = await check()
            if value:
                return value
            await asyncio.sleep(0.02)


async def child_at(app: Any, session_id: str, suffix: str) -> dict[str, Any] | None:
    async def read(conn: Any) -> list[str]:
        return list(
            (
                await conn.execute(
                    select(subagent_child_runs.c.agent_id).where(
                        subagent_child_runs.c.owner_session_id == session_id,
                    )
                )
            ).scalars()
        )

    for identity in await app.store.work_read(read):
        member = await app.subagents.repository.get_agent(identity)
        if member["path"].endswith("/" + suffix):
            return member
    return None


async def terminal_task(app: Any, task_id: str) -> Any:
    task = await app.subagents.repository.task(task_id)
    return (
        task
        if task["status"]
        not in {
            "accepted",
            "running",
            "waiting_input",
            "awaiting_approval",
        }
        else None
    )


def handle(scope: dict[str, Any]) -> dict[str, Any]:
    return {key: scope[key] for key in ("fence", "activation_id", "task_id")}


@asynccontextmanager
async def client_for(app: Any):
    web = create_app(application=app)
    async with (
        web.router.lifespan_context(web),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1"
        ) as client,
    ):
        yield client


def roots_hold(gate: asyncio.Event, entered: asyncio.Event, *children: tuple[str, str]) -> Scripted:
    return LiveScripted(
        [
            Step(
                deltas=tuple(
                    ModelToolCall(
                        id="spawn-" + name,
                        name="spawn_agent",
                        arguments={"task": "task-" + name, "name": name, "profile": profile},
                    )
                    for name, profile in children
                )
            ),
            Step(entered=entered, wait=(gate,), deltas=(ModelText(text="root released"),)),
        ],
        fallback="root complete",
    )


async def open_live(
    path: Path,
    root: Any,
    routes: dict[str, Any],
    *,
    profiles: dict[str, SubagentProfileConfiguration] | None = None,
    registry: ToolRegistry | None = None,
    policy: Any = None,
    access: AccessPolicy | None = None,
) -> Any:
    async def allow(invocation: Any) -> str:
        return "allow"

    return await open_application(
        path,
        settings=Settings(
            database=path, run_timeout=90, tool_timeout=30, max_active_runs=10, max_steps=32
        ),
        provider=root,
        registry=registry if registry is not None else ToolRegistry(()),
        policy=policy if policy is not None else allow,
        access_policy=access,
        subagent_configuration=SubagentsConfiguration(
            enabled=True,
            profiles=profiles
            or {
                "worker": SubagentProfileConfiguration(model="worker"),
            },
            default_profile="worker",
            max_depth=3,
            max_resident_agents=8,
            max_requests_per_tree=40,
        ),
        model_routes=routes,
    )


async def test_scoped_http_guidance_once_then_old_activation_rejected(tmp_path: Path) -> None:
    root_gate, root_entered = asyncio.Event(), asyncio.Event()
    worker_gate, worker_entered, worker_second = (asyncio.Event() for _ in range(3))
    worker = LiveScripted(
        [
            Step(
                entered=worker_entered,
                wait=(worker_gate,),
                deltas=(
                    ModelToolCall(
                        id="guidance-boundary", name="read_probe", arguments={"path": "boundary"}
                    ),
                ),
            ),
            Step(entered=worker_second, deltas=(ModelText(text="guided result"),)),
            Step(deltas=(ModelText(text="explicit follow-up"),)),
        ],
        fallback="worker done",
    )
    root = roots_hold(root_gate, root_entered, ("helper", "worker"))

    async def probe(args: ReadProbe):
        return {"path": args.path}

    registry = ToolRegistry(
        (
            ToolSpec(
                "read_probe",
                ReadProbe,
                probe,
                {"type": "object"},
                "live-guidance/1",
                hashlib.sha256(b"g4-live-guidance-boundary").hexdigest(),
            ),
        )
    )
    app = await open_live(tmp_path / "guidance.sqlite", root, {"worker": worker}, registry=registry)
    try:
        session, turn = await first_turn(app, "delegate guidance", "g4-guidance")
        await asyncio.wait_for(asyncio.gather(root_entered.wait(), worker_entered.wait()), 30)
        member = await wait_for(lambda: child_at(app, session.id, "helper"))
        aid, old_activation = member["agent_id"], member["activation"]["activation_id"]
        task_id, run_id = member["current_task_id"], member["task"]["run_id"]
        base = f"/v2/workspaces/local/sessions/{session.id}/subagents/{aid}"
        params = {"root_turn_id": turn.id, "run_id": run_id}
        async with client_for(app) as client:
            response = await client.get(base + "/scope", params=params)
            assert response.status_code == 200, response.text
            body = {
                **handle(response.json()),
                "request_key": "one-guidance",
                "text": "keep this exact instruction once",
                "wake": "queue_only",
            }
            url = base + "/scoped/messages"
            first = await client.post(url, params=params, json=body)
            again = await client.post(url, params=params, json=body)
            assert first.status_code == again.status_code == 202, (first.text, again.text)
            assert first.json()["message_id"] == again.json()["message_id"]

            async def mailbox(conn: Any) -> list[Any]:
                return list(
                    (
                        await conn.execute(
                            select(subagent_messages.c.body).where(
                                subagent_messages.c.target_id == aid,
                            )
                        )
                    ).scalars()
                )

            rows = await app.store.work_read(mailbox)
            assert sum(row.get("text") == body["text"] for row in rows) == 1
            worker_gate.set()
            await asyncio.wait_for(worker_second.wait(), 30)
            await wait_for(lambda: terminal_task(app, task_id))
            assert (
                sum(
                    item["body"].get("text") == body["text"]
                    for history in worker.histories
                    for item in message_inputs(history)
                )
                == 1
            )
            cleanup = await app.subagents.dispose(old_activation)
            assert cleanup["released"] is True, cleanup
            # Explicit follow-up uses the existing owner message API and restores a new instance.
            follow = await client.post(
                base + "/messages",
                json={
                    "request_key": "explicit-followup",
                    "text": "do follow-up",
                    "new_task": True,
                },
            )
            assert follow.status_code == 202, follow.text
            current = await app.subagents.repository.get_agent(aid)
            assert current["activation"]["activation_id"] != old_activation
            denied = await client.post(
                url, params=params, json={**body, "request_key": "late-old-guidance"}
            )
            assert denied.status_code == 409, denied.text
            assert denied.json()["error"]["code"] in {
                "input_revision_conflict",
                "subagent_activation_closed",
                "subagent_task_closed",
            }
        root_gate.set()
    finally:
        root_gate.set()
        worker_gate.set()
        await asyncio.wait_for(app.close(), 30)


async def test_scoped_http_child_approval_requires_approve_and_resumes_same_run(
    tmp_path: Path,
) -> None:
    root_gate, root_entered = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def probe(args: ReadProbe):
        calls.append(args.path)
        return {"content": "approved evidence"}

    registry = ToolRegistry(
        (
            ToolSpec(
                "read_probe",
                ReadProbe,
                probe,
                {"type": "object"},
                "live/1",
                hashlib.sha256(b"g4-live-approved-probe").hexdigest(),
            ),
        )
    )

    async def policy(invocation):
        return "ask" if invocation.name == "read_probe" else "allow"

    worker = LiveScripted(
        [
            Step(
                deltas=(
                    ModelToolCall(
                        id="child-sensitive-call",
                        name="read_probe",
                        arguments={"path": "evidence"},
                    ),
                )
            )
        ],
        fallback="approved child complete",
    )
    root = roots_hold(root_gate, root_entered, ("approver", "worker"))
    access = AccessPolicy(
        credentials=(
            Credential(
                principal_id="local",
                token=SecretStr("test-approve"),
                generation=1,
                legacy=True,
                memberships=(Membership(workspace_id="local", role="admin"),),
            ),
        )
    )
    app = await open_live(
        tmp_path / "approval.sqlite",
        root,
        {"worker": worker},
        registry=registry,
        policy=policy,
        access=access,
    )
    try:
        session, _ = await first_turn(app, "delegate approval", "g4-approval")
        await asyncio.wait_for(root_entered.wait(), 30)
        member = await wait_for(lambda: child_at(app, session.id, "approver"))
        run_id = member["task"]["run_id"]

        async def approval():
            pending = await app.service.approvals(run_id)
            return (
                pending
                if (await app.service.get(run_id)).status == "awaiting" and pending
                else None
            )

        pending = (await wait_for(approval))[0]
        base = f"/v2/workspaces/local/sessions/{session.id}/subagents/{member['agent_id']}"
        async with client_for(app) as client:
            headers = {"authorization": "Bearer test-approve"}
            scope_response = await client.get(
                base + "/scope", params={"run_id": run_id}, headers=headers
            )
            assert scope_response.status_code == 200, scope_response.text
            body = {
                **handle(scope_response.json()),
                "reply": ApprovalReply(
                    request_key="exact-approval",
                    call_id=pending["call_id"],
                    tool_hash=pending["tool_hash"],
                    arguments_hash=pending["arguments_hash"],
                    allow=True,
                ).model_dump(mode="json"),
            }
            url = base + f"/runs/{run_id}/approvals/{pending['request_id']}"
            # Replace only HTTP credentials, not the backend's authorization checks.
            app.access_policy = AccessPolicy(
                credentials=(
                    Credential(
                        principal_id="local",
                        token=SecretStr("test-no-approve"),
                        generation=1,
                        memberships=(
                            Membership(workspace_id="local", role="admin", approve=False),
                        ),
                    ),
                )
            )
            denied = await client.post(
                url, json=body, headers={"authorization": "Bearer test-no-approve"}
            )
            assert denied.status_code == 403, denied.text
            assert calls == []
            app.access_policy = access
            accepted = await client.post(url, json=body, headers=headers)
            assert accepted.status_code == 200, accepted.text

            async def settled():
                run = await app.service.get(run_id)
                return run if run.status in TERMINAL else None

            result = await wait_for(settled)
            assert result.id == run_id and result.status == "completed", result
            assert calls == ["evidence"]
            replay = await client.post(url, json=body, headers=headers)
            assert replay.status_code == 200, replay.text
            assert calls == ["evidence"]
            snapshot = await app.store.snapshot(run_id)
            assert len([e for e in snapshot.events if e.kind == "approval_reply"]) == 1
            assert worker.requests == 2
        root_gate.set()
    finally:
        root_gate.set()
        await asyncio.wait_for(app.close(), 30)


async def test_scoped_http_interrupt_stops_descendants_not_sibling_then_explicit_followup(
    tmp_path: Path,
) -> None:
    root_gate, root_entered = asyncio.Event(), asyncio.Event()
    parent_gate, parent_entered = asyncio.Event(), asyncio.Event()
    leaf_gate, leaf_entered = asyncio.Event(), asyncio.Event()
    sibling_gate, sibling_entered = asyncio.Event(), asyncio.Event()
    parent = LiveScripted(
        [
            Step(
                deltas=(
                    ModelToolCall(
                        id="spawn-leaf",
                        name="spawn_agent",
                        arguments={
                            "task": "leaf task",
                            "name": "leaf",
                            "profile": "leaf",
                        },
                    ),
                )
            ),
            Step(
                entered=parent_entered, wait=(parent_gate,), deltas=(ModelText(text="parent held"),)
            ),
            Step(deltas=(ModelText(text="parent explicit followup complete"),)),
        ],
        fallback="parent done",
    )
    leaf = LiveScripted(
        [Step(entered=leaf_entered, wait=(leaf_gate,), deltas=(ModelText(text="leaf held"),))]
    )
    sibling = LiveScripted(
        [
            Step(
                entered=sibling_entered,
                wait=(sibling_gate,),
                deltas=(ModelText(text="sibling complete"),),
            )
        ]
    )
    root = roots_hold(root_gate, root_entered, ("parent", "worker"), ("sibling", "sibling"))
    profiles = {
        "worker": SubagentProfileConfiguration(model="parent", max_depth=1),
        "leaf": SubagentProfileConfiguration(model="leaf"),
        "sibling": SubagentProfileConfiguration(model="sibling"),
    }
    app = await open_live(
        tmp_path / "interrupt.sqlite",
        root,
        {"parent": parent, "leaf": leaf, "sibling": sibling},
        profiles=profiles,
    )
    try:
        session, _ = await first_turn(app, "delegate subtree", "g4-interrupt")
        await asyncio.wait_for(
            asyncio.gather(
                root_entered.wait(),
                parent_entered.wait(),
                leaf_entered.wait(),
                sibling_entered.wait(),
            ),
            30,
        )
        current = await wait_for(lambda: child_at(app, session.id, "parent"))
        descendant = await wait_for(lambda: child_at(app, session.id, "leaf"))
        other = await wait_for(lambda: child_at(app, session.id, "sibling"))
        aid, old_activation = current["agent_id"], current["activation"]["activation_id"]
        parent_run, leaf_run = current["task"]["run_id"], descendant["task"]["run_id"]
        sibling_run = other["task"]["run_id"]
        base = f"/v2/workspaces/local/sessions/{session.id}/subagents/{aid}"
        async with client_for(app) as client:
            response = await client.get(base + "/scope")
            assert response.status_code == 200, response.text
            body = handle(response.json())
            stopped = await client.post(base + "/scoped/interrupt", json=body)
            assert stopped.status_code == 200, stopped.text
            assert set(stopped.json()["stopped_run_ids"]) >= {parent_run, leaf_run}
            for rid in (parent_run, leaf_run):
                snapshot = await app.store.snapshot(rid)
                assert snapshot.run.stop_requested
                assert snapshot.run.status in {"aborted", "interrupted", "failed"}, snapshot.run
            untouched = await app.service.get(sibling_run)
            assert untouched.status == "running" and not untouched.stop_requested
            repeated = await client.post(base + "/scoped/interrupt", json=body)
            assert repeated.status_code == 409, repeated.text
            # Explicit follow-up may restore parent; simply viewing it must not.
            after_view = await client.get(base + "/scope")
            assert after_view.status_code == 200
            unchanged = await app.subagents.repository.get_agent(aid)
            assert unchanged["activation"]["activation_id"] == old_activation
            follow = await client.post(
                base + "/messages",
                json={
                    "request_key": "after-interrupt-followup",
                    "text": "continue explicitly",
                    "new_task": True,
                },
            )
            assert follow.status_code == 202, follow.text
            updated = await app.subagents.repository.get_agent(aid)
            assert updated["activation"]["activation_id"] != old_activation
            assert (await app.service.get(sibling_run)).status == "running"
        sibling_gate.set()
        await wait_for(lambda: terminal_task(app, other["current_task_id"]))
        assert (await app.service.get(sibling_run)).status == "completed"
        root_gate.set()
    finally:
        for event in (root_gate, parent_gate, leaf_gate, sibling_gate):
            event.set()
        await asyncio.wait_for(app.close(), 30)
