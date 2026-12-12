"""Batch 2 collaboration regression tests (A1 adaptive isolation, A2 share_history,
P0 stability, SQLite lock reduction, parallel isolated copy locks, delta projection,
SSE stream & CRUD ergonomics).
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert

from krim_agent.api.collaboration import CollaborationDomain, mount_collaboration
from krim_agent.collaboration.agents import AgentConfiguration, AgentService
from krim_agent.collaboration.authority import HostCollaborationAuthorizer
from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.collaboration.contracts import (
    AgentRef,
    AgentVersion,
    ArtifactBlock,
    ArtifactRef,
    AudienceRequest,
    DeliveryClaim,
    GrantContext,
    MessageOrigin,
    MessageRequest,
    OutputAudience,
    ParticipantRef,
    PrincipalRef,
    QuoteBlock,
    ResourceClaim,
    ResourceKey,
    ResourceLock,
    TextBlock,
)
from krim_agent.collaboration.conversations import (
    ConversationCreate,
    ConversationService,
    _message_preview,
)
from krim_agent.collaboration.deliveries import DeliveryService
from krim_agent.collaboration.execution.binding import (
    _has_concurrent_writable_peer,
    _is_writable_peer,
)
from krim_agent.collaboration.execution.context_projection import project
from krim_agent.collaboration.messages import MessageService
from krim_agent.collaboration.repository import CollaborationRepository
from krim_agent.collaboration.tools import CreateAgent, CreateConversation, SendMessage
from krim_agent.collaboration.work_modes import selection_request_payload
from krim_agent.contracts import ServiceError
from krim_agent.project_access.policy import initialize_project_access
from krim_agent.runtime.collaboration_resources import DurableResourceCoordinator
from krim_agent.security import LOCAL, PrincipalContext
from krim_agent.storage.account_models import accounts
from krim_agent.storage.collaboration_models import collab_deliveries
from krim_agent.storage.models import runs
from krim_agent.storage.sandbox_models import sandbox_environments, sandbox_projects
from krim_agent.storage.sqlite import SQLiteStore


async def _make_domain(
    tmp_path: Path,
) -> tuple[SQLiteStore, CollaborationRepository, CollaborationDomain]:
    store = await SQLiteStore.open(tmp_path / "collab.db")
    repo = CollaborationRepository(store)
    auth = HostCollaborationAuthorizer(store, repo)
    agents = AgentService(store)

    async def validate_project(
        _conn: Any, _actor: Any, _project_id: str, _workspace_id: str,
    ) -> None:
        return None

    conversations = ConversationService(store, validate_project=validate_project)
    messages = MessageService(store, auth)
    deliveries = DeliveryService(store, auth)
    return store, repo, CollaborationDomain(agents, conversations, messages, deliveries)


async def _put_grant(
    store: SQLiteStore,
    repo: CollaborationRepository,
    *,
    grant_id: str,
    conversation_id: str,
    requester: ParticipantRef,
    visibility_revision: int = 1,
    project_id: str | None = None,
    revision: int = 1,
) -> GrantContext:
    grant = GrantContext(
        grant_id=grant_id,
        revision=revision,
        workspace_id="local",
        owner_id=LOCAL.principal_id,
        principal=PrincipalRef(principal_id=LOCAL.principal_id, generation=LOCAL.generation),
        requester=requester,
        project_id=project_id,
        output_audience=OutputAudience(
            conversation_id=conversation_id,
            visibility_revision=visibility_revision,
        ),
    )

    async def write(conn: Any) -> GrantContext:
        await repo.put_grant_in_transaction(conn, grant)
        return grant

    return await store.work_write(write, lambda: asyncio.sleep(0, result=None))


def test_default_work_mode_is_adaptive_and_writable_peer_detection() -> None:
    cfg = CollaborationConfiguration()
    assert cfg.default_work_mode == "adaptive"

    readonly = AgentVersion(
        agent=AgentRef(agent_id="reviewer", version=1),
        name="Reviewer",
        role_prompt="Review code",
        tools=("read", "list", "search"),
    )
    writable_default = AgentVersion(
        agent=AgentRef(agent_id="coder", version=1),
        name="Coder",
        role_prompt="Write code",
        tools=None,
    )
    writable_explicit = AgentVersion(
        agent=AgentRef(agent_id="fixer", version=1),
        name="Fixer",
        role_prompt="Fix bugs",
        tools=("read", "edit"),
    )
    assert _is_writable_peer(readonly, None) is False
    assert _is_writable_peer(writable_default, None) is True
    assert _is_writable_peer(writable_explicit, None) is True


def test_http_working_tree_selection_no_chat_regex_gate() -> None:
    body = {"mode": "isolated", "baseline_source": "working_tree", "reason": "use local changes"}
    assert selection_request_payload(body) == body


def test_message_preview_handles_quote_text_and_artifact_ref() -> None:
    q = QuoteBlock(message_id="m1", text="Quoted content here")
    assert _message_preview({"content": [q.model_dump(mode="json")]}) == "Quoted content here"

    art = ArtifactBlock(
        artifact=ArtifactRef(artifact_id="a1", name="report.md", media_type="text/markdown")
    )
    assert _message_preview({"content": [art.model_dump(mode="json")]}) == "[产物: report.md]"


def test_collab_tools_allow_omitted_request_key() -> None:
    assert CreateAgent(
        configuration=AgentConfiguration(name="A", role_prompt="Role"),
    ).request_key is None
    assert CreateConversation(title="Room").request_key is None
    assert SendMessage(conversation_id="room", text="hello").request_key is None


async def _seed_project(store: SQLiteStore, project_id: str) -> None:
    now = time.time()

    async def write(conn: Any) -> None:
        await conn.execute(
            insert(accounts).values(
                principal_id=LOCAL.principal_id,
                display_name="Local",
                platform_role="admin",
                status="active",
                authorization_generation=LOCAL.generation,
                revision=1,
                legacy=True,
                created_at=now,
                updated_at=now,
            ).prefix_with("OR IGNORE")
        )
        await conn.execute(
            insert(sandbox_environments).values(
                environment_id="env-local",
                principal_id=LOCAL.principal_id,
                profile_name="default",
                quota_override={},
                revision=1,
                status="ready",
                created_at=now,
                updated_at=now,
            ).prefix_with("OR IGNORE")
        )
        await conn.execute(
            insert(sandbox_projects).values(
                project_id=project_id,
                environment_id="env-local",
                principal_id=LOCAL.principal_id,
                workspace_id="local",
                title=project_id,
                generation=1,
                status="ready",
                created_at=now,
                updated_at=now,
            ).prefix_with("OR IGNORE")
        )
        await initialize_project_access(conn, project_id, LOCAL.principal_id)

    await store.work_write(write, lambda: asyncio.sleep(0, result=None))


async def test_adaptive_concurrency_detects_parallel_and_midflight_writable_peers(
    tmp_path: Path,
) -> None:
    store, repo, domain = await _make_domain(tmp_path)
    try:
        await _seed_project(store, "proj-1")
        await domain.agents.create(
            LOCAL, "local",
            AgentConfiguration(name="Reviewer", role_prompt="Read only", tools=("read", "list")),
            agent_id="reviewer",
        )
        await domain.agents.create(
            LOCAL, "local",
            AgentConfiguration(name="CoderA", role_prompt="Write A", tools=("read", "edit")),
            agent_id="coder-a",
        )
        await domain.agents.create(
            LOCAL, "local",
            AgentConfiguration(name="CoderB", role_prompt="Write B", tools=None),
            agent_id="coder-b",
        )
        await domain.conversations.create(
            LOCAL, "local",
            ConversationCreate(
                title="Dev",
                project_id="proj-1",
                participants=(
                    ParticipantRef(kind="agent", id="reviewer"),
                    ParticipantRef(kind="agent", id="coder-a"),
                    ParticipantRef(kind="agent", id="coder-b"),
                ),
            ),
            conversation_id="dev",
        )
        grant = await _put_grant(
            store, repo, grant_id="g1", conversation_id="dev",
            requester=ParticipantRef(kind="human", id=LOCAL.principal_id),
            project_id="proj-1",
        )
        # Case 1: CoderA + Reviewer (read-only) on same message -> NO concurrent writable peer.
        accepted1 = await domain.messages.accept(
            MessageRequest(
                request_key="msg-1",
                conversation_id="dev",
                content=(TextBlock(text="Edit and review"),),
                audience=AudienceRequest(kind="agents", agent_ids=("coder-a", "reviewer")),
            ),
            sender=grant.requester,
            origin=MessageOrigin(source="krim"),
            grant=grant,
        )
        coder_a_delivery = next(d for d in accepted1.deliveries if d.target.agent_id == "coder-a")
        claim_a = DeliveryClaim(
            delivery=coder_a_delivery, worker_id="w1", epoch=1, expires_at=time.time() + 60,
        )
        assert await store.work_read(
            lambda conn: _has_concurrent_writable_peer(conn, claim=claim_a, project_id="proj-1")
        ) is False

        # Case 2: Mark CoderA running, then a second message targets CoderB -> mid-flight conflict!
        async def mark_running(conn: Any) -> None:
            await conn.execute(
                collab_deliveries.update()
                .where(collab_deliveries.c.id == coder_a_delivery.id)
                .values(status="running", worker_id="w1", epoch=1, expires_at=time.time() + 60)
            )

        await store.work_write(mark_running, lambda: asyncio.sleep(0, result=None))
        accepted2 = await domain.messages.accept(
            MessageRequest(
                request_key="msg-2",
                conversation_id="dev",
                content=(TextBlock(text="Also refactor module B"),),
                audience=AudienceRequest(kind="agents", agent_ids=("coder-b",)),
            ),
            sender=grant.requester,
            origin=MessageOrigin(source="krim"),
            grant=grant,
        )
        claim_b = DeliveryClaim(
            delivery=accepted2.deliveries[0], worker_id="w1", epoch=1, expires_at=time.time() + 60,
        )
        assert await store.work_read(
            lambda conn: _has_concurrent_writable_peer(conn, claim=claim_b, project_id="proj-1")
        ) is True

        # Case 3: Same message addressing 2 writable peers (coder-a & coder-b) -> concurrent!
        accepted3 = await domain.messages.accept(
            MessageRequest(
                request_key="msg-3",
                conversation_id="dev",
                content=(TextBlock(text="Both edit files"),),
                audience=AudienceRequest(kind="agents", agent_ids=("coder-a", "coder-b")),
            ),
            sender=grant.requester,
            origin=MessageOrigin(source="krim"),
            grant=grant,
        )
        claim_both = DeliveryClaim(
            delivery=accepted3.deliveries[0], worker_id="w1", epoch=1, expires_at=time.time() + 60,
        )
        assert await store.work_read(
            lambda conn: _has_concurrent_writable_peer(conn, claim=claim_both, project_id="proj-1")
        ) is True
    finally:
        await store.close()


async def test_share_history_default_and_false_never_hides_owner_history(tmp_path: Path) -> None:
    store, repo, domain = await _make_domain(tmp_path)
    try:
        await domain.agents.create(
            LOCAL, "local", AgentConfiguration(name="Alpha", role_prompt="A"), agent_id="alpha",
        )
        await domain.agents.create(
            LOCAL, "local", AgentConfiguration(name="Beta", role_prompt="B"), agent_id="beta",
        )
        await domain.agents.create(
            LOCAL, "local", AgentConfiguration(name="Gamma", role_prompt="G"), agent_id="gamma",
        )
        await domain.conversations.create(
            LOCAL, "local",
            ConversationCreate(
                title="Room",
                participants=(ParticipantRef(kind="agent", id="alpha"),),
            ),
            conversation_id="room",
        )
        owner_ref = ParticipantRef(kind="human", id=LOCAL.principal_id)
        g1 = await _put_grant(
            store, repo, grant_id="g-owner", conversation_id="room", requester=owner_ref,
        )
        await domain.messages.accept(
            MessageRequest(
                request_key="m1",
                conversation_id="room",
                content=(TextBlock(text="Early message"),),
            ),
            sender=owner_ref, origin=MessageOrigin(source="krim"), grant=g1,
        )

        # Invite Beta with default share_history (None -> True): Beta sees Early message.
        conv = await domain.conversations.get(LOCAL, "local", "room")
        await domain.conversations.set_member(
            LOCAL, "local", "room", ParticipantRef(kind="agent", id="beta"),
            expected_revision=conv.revision,
        )
        conv = await domain.conversations.get(LOCAL, "local", "room")
        g_beta = await _put_grant(
            store, repo, grant_id="g-beta", conversation_id="room",
            requester=ParticipantRef(kind="agent", id="beta"),
            visibility_revision=conv.visibility_revision,
        )
        beta_msgs = await domain.messages.messages(
            g_beta, conversation_id="room", after_seq=0, through_seq=99,
        )
        assert [m.content[0].text for m in beta_msgs] == ["Early message"]

        # Invite Gamma with share_history=False: Gamma does NOT see Early message,
        # while Owner and Beta STILL see Early message (C-B4)!
        await domain.conversations.set_member(
            LOCAL, "local", "room", ParticipantRef(kind="agent", id="gamma"),
            expected_revision=conv.revision, share_history=False,
        )
        conv = await domain.conversations.get(LOCAL, "local", "room")
        g_gamma = await _put_grant(
            store, repo, grant_id="g-gamma", conversation_id="room",
            requester=ParticipantRef(kind="agent", id="gamma"),
            visibility_revision=conv.visibility_revision,
        )
        assert await domain.messages.messages(
            g_gamma, conversation_id="room", after_seq=0, through_seq=99,
        ) == ()
        g_owner2 = await _put_grant(
            store, repo, grant_id="g-owner", conversation_id="room",
            requester=owner_ref, visibility_revision=conv.visibility_revision, revision=2,
        )
        owner_msgs = await domain.messages.messages(
            g_owner2, conversation_id="room", after_seq=0, through_seq=99,
        )
        assert len(owner_msgs) == 1
        members_info = await domain.messages.members(g_owner2, conversation_id="room")
        assert members_info["conversation_revision"] == conv.revision
    finally:
        await store.close()


async def test_delta_context_projection_and_max_bytes_window(tmp_path: Path) -> None:
    store, repo, domain = await _make_domain(tmp_path)
    try:
        await domain.agents.create(
            LOCAL, "local", AgentConfiguration(name="Alpha", role_prompt="A"), agent_id="alpha",
        )
        await domain.conversations.create(
            LOCAL, "local",
            ConversationCreate(
                title="Long",
                participants=(ParticipantRef(kind="agent", id="alpha"),),
            ),
            conversation_id="long",
        )
        owner_ref = ParticipantRef(kind="human", id=LOCAL.principal_id)
        grant = await _put_grant(
            store, repo, grant_id="g", conversation_id="long", requester=owner_ref,
        )
        accepted = []
        for idx in range(1, 5):
            accepted.append(
                await domain.messages.accept(
                    MessageRequest(
                        request_key=f"k-{idx}",
                        conversation_id="long",
                        content=(TextBlock(text=f"Message-{idx} " + ("x" * 200)),),
                        audience=AudienceRequest(kind="agents", agent_ids=("alpha",)),
                    ),
                    sender=owner_ref, origin=MessageOrigin(source="krim"), grant=grant,
                )
            )
        last = accepted[-1]
        claim = DeliveryClaim(
            delivery=last.deliveries[0], worker_id="w1", epoch=1, expires_at=time.time() + 60,
        )
        # Delta projection after seq=2 includes only seq 3 and 4.
        delta = await project(domain.messages, claim, grant, last.message.seq, after_seq=2)
        assert '"since_seq":2' in delta.text
        assert "Message-1" not in delta.text
        assert "Message-2" not in delta.text
        assert "Message-3" in delta.text
        assert "Message-4" in delta.text

        # Tight max_bytes drops oldest messages while always preserving addressed Message-4.
        bounded = await project(domain.messages, claim, grant, last.message.seq, max_bytes=1200)
        assert "Message-4" in bounded.text
        assert "Message-1" not in bounded.text
        assert "truncated_older_messages" in bounded.text
    finally:
        await store.close()


async def test_parallel_isolated_copy_locks_run_concurrently_while_root_excludes_both(
    tmp_path: Path,
) -> None:
    store = await SQLiteStore.open(tmp_path / "locks.db")
    try:
        async def seed_runs(conn: Any) -> None:
            now = time.time()
            for idx, rid in enumerate(("run-a", "run-b", "run-root")):
                await conn.execute(
                    insert(runs).values(
                        id=rid,
                        request_key=f"rk-{rid}",
                        request_hash="0" * 64,
                        request={},
                        target={},
                        status="running",
                        trace_id=f"{idx:032x}",
                        root_span_id=f"{idx:016x}",
                        created_at=now,
                        stop_requested=False,
                    )
                )

        await store.work_write(seed_runs, lambda: asyncio.sleep(0, result=None))

        async def allow(_claim: Any, _conn: Any) -> None:
            return None

        async def identity(key: ResourceKey, _conn: Any) -> ResourceKey:
            return key

        coord = DurableResourceCoordinator(
            store, authorize=allow, canonicalize=identity, fine_grained_project_locks=False,
        )
        claim_a = ResourceClaim(
            request_key="req-a",
            owner_run_id="run-a",
            producer_epoch=1,
            locks=(ResourceLock(
                resource=ResourceKey(
                    namespace="project", resource_id="p1",
                    path=".krim/subagent-workspaces/copy-a",
                ),
                mode="exclusive",
            ),),
        )
        claim_b = ResourceClaim(
            request_key="req-b",
            owner_run_id="run-b",
            producer_epoch=1,
            locks=(ResourceLock(
                resource=ResourceKey(
                    namespace="project", resource_id="p1",
                    path=".krim/subagent-workspaces/copy-b",
                ),
                mode="exclusive",
            ),),
        )
        claim_root = ResourceClaim(
            request_key="req-root",
            owner_run_id="run-root",
            producer_epoch=1,
            locks=(ResourceLock(
                resource=ResourceKey(namespace="project", resource_id="p1", path=""),
                mode="exclusive",
            ),),
        )
        # Copy A and Copy B acquire exclusive locks simultaneously without blocking!
        async with coord.acquire(claim_a, timeout=2.0) as lease_a:
            assert lease_a.claim.locks[0].resource.path == ".krim/subagent-workspaces/copy-a"
            async with coord.acquire(claim_b, timeout=2.0) as lease_b:
                assert lease_b.claim.locks[0].resource.path == ".krim/subagent-workspaces/copy-b"
                # Root exclusive lock still conflicts with active isolated copies.
                with pytest.raises(ServiceError, match="queue_timeout"):
                    async with coord.acquire(claim_root, timeout=0.15):
                        pass
    finally:
        await store.close()


async def test_claim_idle_zero_writes_and_exclude_delivery_ids(tmp_path: Path) -> None:
    store, repo, domain = await _make_domain(tmp_path)
    try:
        writes = 0
        orig_write = store.work_write

        async def counting_write(*args: Any, **kwargs: Any) -> Any:
            nonlocal writes
            writes += 1
            return await orig_write(*args, **kwargs)

        store.work_write = counting_write  # type: ignore[method-assign]
        # Empty queue -> 0 work_write calls!
        assert await domain.deliveries.claim("w1", now=time.time(), lease_seconds=30) is None
        assert writes == 0

        # Enqueue one delivery, verify exclude_delivery_ids skips it with 0 writes.
        store.work_write = orig_write  # type: ignore[method-assign]
        await domain.agents.create(
            LOCAL, "local", AgentConfiguration(name="A", role_prompt="A"), agent_id="a",
        )
        await domain.conversations.create(
            LOCAL, "local",
            ConversationCreate(title="R", participants=(ParticipantRef(kind="agent", id="a"),)),
            conversation_id="r",
        )
        owner = ParticipantRef(kind="human", id=LOCAL.principal_id)
        grant = await _put_grant(store, repo, grant_id="g", conversation_id="r", requester=owner)
        accepted = await domain.messages.accept(
            MessageRequest(
                request_key="m1", conversation_id="r", content=(TextBlock(text="hi"),),
                audience=AudienceRequest(kind="agents", agent_ids=("a",)),
            ),
            sender=owner, origin=MessageOrigin(source="krim"), grant=grant,
        )
        did = accepted.deliveries[0].id
        store.work_write = counting_write  # type: ignore[method-assign]
        assert await domain.deliveries.claim(
            "w1", now=time.time(), lease_seconds=30, exclude_delivery_ids={did},
        ) is None
        assert writes == 0
    finally:
        await store.close()


async def test_collaboration_http_crud_topics_rename_delete_and_sse(tmp_path: Path) -> None:
    store, repo, domain = await _make_domain(tmp_path)
    try:
        await _seed_project(store, "p1")
        app = FastAPI()

        @app.middleware("http")
        async def attach_local_principal(request: Request, call_next: Any) -> Any:
            request.state.principal = LOCAL
            return await call_next(request)

        async def resolve_grant(
            actor: PrincipalContext, workspace_id: str, conversation_id: str, _op: str,
        ) -> GrantContext:
            conv = await domain.conversations.get(actor, workspace_id, conversation_id)
            return await _put_grant(
                store, repo,
                grant_id=f"http-{actor.principal_id}-{conversation_id}",
                conversation_id=conversation_id,
                requester=ParticipantRef(kind="human", id=actor.principal_id),
                visibility_revision=conv.visibility_revision,
            )

        mount_collaboration(app, domain, resolve_grant=resolve_grant)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Create agent & delete (archive) agent via DELETE /agents/{id}
            created_agent = await client.post(
                "/v2/workspaces/local/collaboration/agents",
                json={
                    "agent_id": "helper",
                    "configuration": {"name": "Helper", "role_prompt": "Help"},
                },
            )
            assert created_agent.status_code == 200
            deleted = await client.delete("/v2/workspaces/local/collaboration/agents/helper")
            assert deleted.status_code == 200
            assert deleted.json()["status"] == "archived"

            # Create conversation, rename via PATCH, create & list topics via GET /topics
            created_conv = await client.post(
                "/v2/workspaces/local/collaboration/conversations",
                json={"conversation_id": "c1", "conversation": {"title": "Initial"}},
            )
            assert created_conv.status_code == 200
            rev = created_conv.json()["revision"]
            renamed = await client.patch(
                "/v2/workspaces/local/collaboration/conversations/c1",
                json={"title": "Renamed Room", "expected_revision": rev},
            )
            assert renamed.status_code == 200
            assert renamed.json()["title"] == "Renamed Room"
            assert renamed.json()["revision"] == rev + 1

            created_topic = await client.post(
                "/v2/workspaces/local/collaboration/conversations/c1/topics",
                json={"title": "Architecture", "topic_id": "t1"},
            )
            assert created_topic.status_code == 200
            topics = await client.get(
                "/v2/workspaces/local/collaboration/conversations/c1/topics",
            )
            assert topics.status_code == 200
            assert [t["title"] for t in topics.json()["items"]] == ["Architecture"]

            # Direct conversation supports set_project (C-U3)
            dm_agent = await client.post(
                "/v2/workspaces/local/collaboration/agents",
                json={
                    "agent_id": "dm-peer",
                    "configuration": {"name": "DM Peer", "role_prompt": "Assist"},
                },
            )
            assert dm_agent.status_code == 200
            dm = await client.post(
                "/v2/workspaces/local/collaboration/conversations",
                json={
                    "conversation_id": "dm1",
                    "conversation": {
                        "kind": "direct",
                        "title": "DM",
                        "participants": [{"kind": "agent", "id": "dm-peer"}],
                    },
                },
            )
            assert dm.status_code == 200
            bound = await client.put(
                "/v2/workspaces/local/collaboration/conversations/dm1/project",
                json={"project_id": "p1", "expected_revision": 1, "request_key": "bind-dm"},
            )
            assert bound.status_code == 200
            assert bound.json()["project_id"] == "p1"

            # SSE events/stream streams existing events with id/event/data framing
            resp = await client.get(
                "/v2/workspaces/local/collaboration/conversations/c1/events/stream?after_seq=0&follow=false",
            )
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert "event: conversation.updated" in resp.text
            assert "event: topic.created" in resp.text
    finally:
        await store.close()
