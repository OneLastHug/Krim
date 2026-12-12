"""Batch 3 regressions: standalone preset, multi-hunk edit, slim tools, reasoning & preview."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from krim_agent.collaboration.configuration import CollaborationConfiguration
from krim_agent.composition import open_application
from krim_agent.composition_builders import build_development_system_prompt
from krim_agent.composition_policy import _is_standalone_core_tool
from krim_agent.config import Settings
from krim_agent.configuration import load_configuration
from krim_agent.contracts import ServiceError, parse_json
from krim_agent.development.contracts import (
    EnvironmentHandle,
    PreviewHandle,
)
from krim_agent.development.dependency_settings import (
    STANDARD_HOSTS,
    DependencySettings,
    DependencySettingsInput,
)
from krim_agent.development.file_tools import EditHunk, EditInput, mutation_payload_and_digest
from krim_agent.development.service import DevelopmentService
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from krim_agent.security import LOCAL, PrincipalContext
from krim_agent.sessions.types import SessionCreate, TurnRequest
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import ToolSpec
from krim_agent.workspace_isolation.paths import (
    SKIP_DIRECTORIES,
    is_skipped_baseline_entry,
    is_valid_managed_path,
    validate_managed_path,
)


def _write_config(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_deployment_mode_presets_and_granular_overrides(tmp_path: Path) -> None:
    standalone_path = _write_config(tmp_path / "standalone.yaml", "schema_version: 1\n")
    standalone = load_configuration(standalone_path, environment={})
    assert standalone.settings.deployment_mode == "standalone"
    assert standalone.settings.auto_prepare_development is True
    assert standalone.settings.default_standard_dependencies is True
    assert standalone.settings.slim_core_tools is True
    assert standalone.snapshot["deployment_mode"] == "standalone"

    mt_path = _write_config(
        tmp_path / "mt.yaml",
        "schema_version: 1\ndeployment_mode: multi_tenant\n",
    )
    mt = load_configuration(mt_path, environment={})
    assert mt.settings.deployment_mode == "multi_tenant"
    assert mt.settings.auto_prepare_development is False
    assert mt.settings.default_standard_dependencies is False
    assert mt.settings.slim_core_tools is False

    override_path = _write_config(
        tmp_path / "override.yaml",
        (
            "schema_version: 1\n"
            "deployment_mode: multi_tenant\n"
            "execution:\n"
            "  auto_prepare_development: true\n"
            "  slim_core_tools: true\n"
        ),
    )
    override = load_configuration(override_path, environment={})
    assert override.settings.auto_prepare_development is True
    assert override.settings.default_standard_dependencies is False
    assert override.settings.slim_core_tools is True


def test_edit_input_supports_single_and_multi_hunk_validation() -> None:
    digest = "a" * 64
    single = EditInput(
        path="src/game.js",
        old_string="foo",
        new_string="bar",
        expected_sha256=digest,
    )
    assert single.old_string == "foo" and single.edits is None

    batch = EditInput(
        path="src/game.js",
        expected_sha256=digest,
        edits=[
            EditHunk(old_string="a", new_string="b"),
            EditHunk(old_string="c", new_string="d", replace_all=True),
        ],
    )
    assert batch.edits is not None and len(batch.edits) == 2
    raw, payload_hash = mutation_payload_and_digest(batch)
    parsed = json.loads(raw.decode("ascii"))
    assert parsed["operation"] == "edit"
    assert len(parsed["edits"]) == 2
    assert len(payload_hash) == 64

    with pytest.raises(ValidationError):
        EditInput(
            path="src/game.js",
            old_string="x",
            new_string="y",
            edits=[EditHunk(old_string="a", new_string="b")],
            expected_sha256=digest,
        )
    with pytest.raises(ValidationError):
        EditInput(path="src/game.js", expected_sha256=digest)
    with pytest.raises(ValidationError):
        EditInput(
            path="src/game.js",
            edits=[EditHunk(old_string="same", new_string="same")],
            expected_sha256=digest,
        )


@pytest.mark.skipif(sys.platform == "win32", reason="file_worker uses POSIX fcntl/O_NOFOLLOW")
def test_file_worker_atomic_multi_hunk_edit_success_and_rollback(tmp_path: Path) -> None:
    from krim_agent.development.file_worker import FileRejected, mutate

    target = tmp_path / "game.js"
    original = "const speed = 1;\nfunction tick() {\n  return speed;\n}\n"
    target.write_text(original, encoding="utf-8")
    digest = hashlib.sha256(original.encode("utf-8")).hexdigest()

    result = mutate(
        str(tmp_path),
        {
            "operation": "edit",
            "path": "game.js",
            "expected_sha256": digest,
            "edits": [
                {"old_string": "const speed = 1;", "new_string": "// 移动速度\nconst speed = 2;"},
                {
                    "old_string": "function tick() {",
                    "new_string": "// 每帧更新\nfunction tick() {",
                },
            ],
        },
    )
    assert result["replacements"] == 2
    assert result["lines_added"] == 3
    assert result["lines_removed"] == 1
    updated_text = target.read_text(encoding="utf-8")
    assert "// 移动速度\nconst speed = 2;" in updated_text
    assert "// 每帧更新\nfunction tick() {" in updated_text

    # Atomicity: hunk #1 matches, hunk #2 does not -> reject and keep file untouched!
    before_fail = updated_text
    before_sha = str(result["sha256"])
    with pytest.raises(FileRejected, match="text_not_found"):
        mutate(
            str(tmp_path),
            {
                "operation": "edit",
                "path": "game.js",
                "expected_sha256": before_sha,
                "edits": [
                    {"old_string": "const speed = 2;", "new_string": "const speed = 99;"},
                    {"old_string": "NON_EXISTENT_ANCHOR", "new_string": "x"},
                ],
            },
        )
    assert target.read_text(encoding="utf-8") == before_fail


def test_dynamic_development_prompt_and_baseline_skip_rules() -> None:
    no_browser = build_development_system_prompt(
        has_browser=False, has_previews=True, slim_core_tools=True,
    )
    assert "浏览器工具" not in no_browser
    assert "preview_status" in no_browser
    assert "tool_search" in no_browser
    assert "edits列表" in no_browser
    assert "纯标准库脚本可直接用python3运行" in no_browser

    with_browser = build_development_system_prompt(
        has_browser=True, has_previews=True, slim_core_tools=False,
    )
    assert "浏览器工具" in with_browser
    assert "tool_search" not in with_browser

    assert {"__pycache__", ".pytest_cache", ".krim"} <= SKIP_DIRECTORIES
    assert is_skipped_baseline_entry("__pycache__")
    assert is_skipped_baseline_entry(".pytest_cache")
    assert is_skipped_baseline_entry("module.cpython-312.pyc")
    assert not is_skipped_baseline_entry("main.py")
    assert not is_valid_managed_path("pkg/__pycache__/a.pyc")
    assert not is_valid_managed_path(".pytest_cache/v/cache/lastfailed")
    assert not is_valid_managed_path(".krim/subagent-workspaces/a/x.py")
    assert is_valid_managed_path("src/app.py")
    with pytest.raises(ValueError):
        validate_managed_path("pkg/__pycache__/a.pyc")


def test_standalone_core_tool_classifier() -> None:
    async def noop(_args: Any) -> Any:
        return {}

    def spec(name: str) -> ToolSpec:
        return ToolSpec(name, EditHunk, noop, {"type": "object"}, "v1", "d" * 64)

    for core in (
        "read",
        "write",
        "edit",
        "shell",
        "preview_status",
        "ask_user",
        "plan_read",
        "spawn_agent",
        "wait_agent",
        "send_message",
        "custom_echo",
    ):
        assert _is_standalone_core_tool(spec(core)) is True
    for hidden in (
        "remove",
        "collab_create_agent",
        "workspace_diff",
        "workspace_integrate",
        "goal_status",
        "memory_list",
        "git_push",
        "mcp_list_resources",
    ):
        assert _is_standalone_core_tool(spec(hidden)) is False


@pytest.mark.asyncio
async def test_slim_core_tools_and_hide_view_image_when_disallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from krim_agent.model_gateway.runtime import GatewayProvider

    requests: list[dict[str, Any]] = []

    class SSE(httpx.AsyncByteStream):
        def __init__(self, delta: dict[str, Any], finish: str) -> None:
            self.delta, self.finish = delta, finish

        async def __aiter__(self):
            for delta, finish in [(self.delta, None), ({}, self.finish)]:
                body = {
                    "id": "b3-slim",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "fixture",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                yield b"data: " + json.dumps(body).encode() + b"\n\n"
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            return None

    async def receive(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            stream = SSE(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call-search",
                            "type": "function",
                            "function": {
                                "name": "tool_search",
                                "arguments": json.dumps({"names": ["goal_status"]}),
                            },
                        }
                    ]
                },
                "tool_calls",
            )
        else:
            stream = SSE({"content": "done"}, "stop")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    orig_init = GatewayProvider.__init__

    def patched_init(
        self: GatewayProvider,
        config: OpenAICompatibleConfig,
        marker: Any,
        *,
        max_connections: int | None = None,
    ) -> None:
        orig_init(self, config, marker, max_connections=max_connections)
        self._client._transport = httpx.MockTransport(receive)
        self._sealed = self.binding_token()

    monkeypatch.setattr(GatewayProvider, "__init__", patched_init)

    provider = OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            base_url="http://127.0.0.1/v1",
            model="fixture",
            allow_images=False,
            reasoning_effort="xhigh",
            max_output_tokens=4096,
        )
    )
    provider._client._transport = httpx.MockTransport(receive)
    provider._sealed = provider.binding_token()

    async with await open_application(
        tmp_path / "slim.sqlite",
        provider=provider,
        settings=Settings(
            deployment_mode="standalone",
            slim_core_tools=True,
            max_steps=4,
        ),
        collaboration_configuration=CollaborationConfiguration(enabled=True),
    ) as app:
        assert app.sessions is not None
        session = await app.sessions.create(
            LOCAL,
            "local",
            SessionCreate(request_key="slim-1", reasoning_effort="medium"),
        )
        turn = await app.sessions.submit(
            LOCAL,
            "local",
            session.id,
            TurnRequest(request_key="t1", text="hi", expected_revision=0),
        )
        result = await app.sessions.wait(LOCAL, "local", session.id, turn.id)
        assert result.status == "completed", result.code

        # Step 0 tool schemas: view_image, remove, collab_* hidden; goal_status deferred
        step0_tools = {item["function"]["name"] for item in requests[0].get("tools", [])}
        assert "tool_search" in step0_tools
        assert "ask_user" in step0_tools
        assert "plan_read" in step0_tools
        assert "view_image" not in step0_tools
        assert "remove" not in step0_tools
        assert not any(name.startswith("collab_") for name in step0_tools)
        assert "goal_status" not in step0_tools

        # Step 1: goal_status was activated on demand via tool_search!
        step1_tools = {item["function"]["name"] for item in requests[1].get("tools", [])}
        assert "goal_status" in step1_tools

        # Session-level reasoning_effort override ("medium" instead of host "xhigh")
        assert requests[0].get("reasoning_effort") == "medium"

        # Verify GatewayRuntime.for_target reconstructs the exact frozen host_override binding
        assert app.service.model_gateway is not None
        snapshot = await app.store.snapshot(result.run_id)
        frozen = {k: v for k, v in snapshot.target.items() if k != "context"}
        rebuilt = await app.service.model_gateway.for_target(
            session.target_key, frozen, owner_id=LOCAL.principal_id,
        )
        assert isinstance(rebuilt.loop.provider, OpenAICompatibleProvider)
        assert rebuilt.loop.provider.config.reasoning_effort == "medium"


@pytest.mark.asyncio
async def test_session_create_auto_prepare_development_vs_multi_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from krim_agent.storage import sessions as session_sql

    provider = OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            base_url="http://127.0.0.1/v1",
            model="fixture",
            max_output_tokens=2048,
        )
    )
    provider._sealed = provider.binding_token()

    prepared_calls: list[tuple[str, str]] = []

    class FakeDev:
        async def prepare_project(
            self, actor: PrincipalContext, project_id: str, *, request_key: str,
        ) -> None:
            prepared_calls.append((actor.principal_id, project_id))

    class FakeEnvResolver:
        def __init__(self) -> None:
            self.prepared = False

        async def decide_for_session(
            self, *, principal: PrincipalContext, workspace: str,
            requested_project: str | None, use_default_project: bool,
            requested: str | None,
        ) -> EnvironmentDecision:
            if not self.prepared and not prepared_calls:
                raise ServiceError("environment_not_prepared", 409)
            self.prepared = True
            return EnvironmentDecision(
                kind="development",
                target_key="target-http",
                mode="development",
                selection_source="session",
                project_id=requested_project,
                requested="development",
                identity={"auto_prepared": True},
                reason="ok",
            )

    # 1) multi_tenant (auto_prepare_development=False): preserves 409 environment_not_prepared
    async with await open_application(
        tmp_path / "mt-auto.sqlite",
        provider=provider,
        settings=Settings(deployment_mode="multi_tenant", auto_prepare_development=False),
    ) as app:
        assert app.sessions is not None
        app.sessions.development = FakeDev()
        app.sessions.environments = FakeEnvResolver()  # type: ignore[assignment]
        with pytest.raises(ServiceError) as exc:
            await app.sessions.create(
                LOCAL,
                "local",
                SessionCreate(request_key="s-mt", project_id="proj-1", environment="development"),
            )
        assert exc.value.code == "environment_not_prepared"
        assert prepared_calls == []

    # 2) standalone (auto_prepare_development=True): triggers prepare_project and succeeds
    captured_decisions: list[EnvironmentDecision | None] = []
    real_create = session_sql.create_session

    async def fake_create_session(*args: Any, **kwargs: Any) -> Any:
        captured_decisions.append(kwargs.get("environment"))
        # Persist without synthetic project_id FK so we test the full service flow cleanly.
        kwargs["environment"] = None
        kwargs["environment_resolver"] = None
        body = args[3].model_copy(update={"project_id": None, "environment": None})
        return await real_create(*args[:3], body, *args[4:], **kwargs)

    monkeypatch.setattr(session_sql, "create_session", fake_create_session)
    async with await open_application(
        tmp_path / "standalone-auto.sqlite",
        provider=provider,
        settings=Settings(deployment_mode="standalone", auto_prepare_development=True),
    ) as app:
        assert app.sessions is not None
        app.sessions.development = FakeDev()
        app.sessions.environments = FakeEnvResolver()  # type: ignore[assignment]
        created = await app.sessions.create(
            LOCAL,
            "local",
            SessionCreate(
                request_key="s-standalone", project_id="proj-1", environment="development",
            ),
        )
        assert created.id
        assert prepared_calls == [(LOCAL.principal_id, "proj-1")]
        assert captured_decisions and captured_decisions[-1] is not None
        assert captured_decisions[-1].kind == "development"


@pytest.mark.asyncio
async def test_dependency_settings_standalone_default_and_explicit_offline(
    tmp_path: Path,
) -> None:
    from contextlib import asynccontextmanager

    from krim_agent.accounts.service import IdentityService
    from krim_agent.sandbox.configuration import SandboxConfiguration
    from krim_agent.sandbox.service import SandboxService

    store = await SQLiteStore.open(tmp_path / "dep-default.sqlite")
    identities = await IdentityService.open(store)
    try:
        boot = await identities.bootstrap("standalone dep test", request_key="boot")
        actor = identities.authenticate("Bearer " + str(boot.token))
        sandbox = SandboxService(store, identities, SandboxConfiguration())
        project = await sandbox.create_project(
            actor,
            {"workspace_id": actor.memberships[0].workspace_id, "title": "demo"},
            request_key="proj",
        )
        project_id = project["project_id"]

        @asynccontextmanager
        async def noop_access_update(_owner: str, _project: str, **_kwargs: Any):
            yield

        fake_service = SimpleNamespace(
            store=store,
            identities=identities,
            sandbox=sandbox,
            _access_update=noop_access_update,
            default_standard_dependencies=False,
        )
        deps = DependencySettings(fake_service)  # type: ignore[arg-type]

        # Multi-tenant default: stays unconfigured
        mt_state = await deps.read(actor, project_id)
        assert mt_state["mode"] == "unconfigured"
        assert mt_state["status"] == "unconfigured"

        # Standalone default: auto-enables standard PyPI/npm read-only sources
        fake_service.default_standard_dependencies = True
        standalone_state = await deps.read(actor, project_id)
        assert standalone_state["mode"] == "standard"
        assert standalone_state["status"] == "ready"
        assert tuple(standalone_state["hosts"]) == STANDARD_HOSTS

        # Explicit user switch to offline is respected and never overwritten
        await deps.configure(
            actor,
            project_id,
            DependencySettingsInput(
                request_key="opt-out-offline",
                expected_revision=standalone_state["revision"],
                mode="offline",
            ),
        )
        after_offline = await deps.read(actor, project_id)
        assert after_offline["mode"] == "offline"
        assert after_offline["status"] == "offline"
    finally:
        await identities.close()
        await store.close()


@pytest.mark.asyncio
async def test_latest_ready_preview_skips_stopped_and_returns_newest_ready(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "preview-latest.sqlite"
    store = await SQLiteStore.open(db_path)
    try:
        env = EnvironmentHandle(
            owner_id=LOCAL.principal_id,
            project_id="proj-1",
            environment_id="dev-proj-1",
            generation=1,
            state="ready",
        )
        old_handle = PreviewHandle(
            preview_id="preview-old",
            environment=env,
            service_id="proc-1",
            port=8000,
            state="ready",
            access_path="/api/development/previews/preview-old/open",
        )
        new_handle = PreviewHandle(
            preview_id="preview-new",
            environment=env,
            service_id="proc-2",
            port=8001,
            state="ready",
            access_path="/api/development/previews/preview-new/open",
        )
        dead_handle = PreviewHandle(
            preview_id="preview-dead",
            environment=env,
            service_id="proc-3",
            port=8002,
            state="stopped",
            access_path="/api/development/previews/preview-dead/open",
        )
        now = time.time()
        with sqlite3.connect(db_path) as raw:
            for idx, (handle, created_offset) in enumerate(
                [(old_handle, -30.0), (new_handle, -10.0), (dead_handle, 0.0)]
            ):
                raw.execute(
                    "INSERT INTO development_previews "
                    "(preview_id, host_key, owner_id, project_id, environment_id, generation, "
                    "process_id, port, state, revision, route_epoch, document, "
                    "created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'ready', 1, 1, ?, ?, ?)",
                    (
                        handle.preview_id,
                        f"{idx:040x}",
                        LOCAL.principal_id,
                        "proj-1",
                        env.environment_id,
                        handle.service_id,
                        handle.port,
                        json.dumps(handle.model_dump(mode="json")),
                        now + created_offset,
                        now + created_offset,
                    ),
                )
            raw.commit()

        class FakePreviewService:
            async def check(
                self, preview_id: str, actor: PrincipalContext, *, action: str,
            ) -> Any:
                if preview_id == "preview-dead":
                    raise ServiceError("preview_inactive", 410)
                chosen = new_handle if preview_id == "preview-new" else old_handle
                return SimpleNamespace(handle=chosen)

        class FakePreviewApp:
            async def issue_bootstrap(self, preview_id: str, _actor: PrincipalContext) -> Any:
                return SimpleNamespace(
                    action=f"https://preview.local/{preview_id}/__krim_bootstrap",
                    ticket="one-time-ticket",
                    expires_at=now + 60,
                    allow_embedding=False,
                )

        class FakeSandbox:
            async def project(self, _actor: Any, project_id: str) -> dict[str, Any]:
                return {"project_id": project_id, "principal_id": LOCAL.principal_id}

        svc = object.__new__(DevelopmentService)
        svc.store = store
        svc.sandbox = FakeSandbox()  # type: ignore[assignment]
        svc.previews = FakePreviewService()  # type: ignore[assignment]
        svc.preview_app = FakePreviewApp()  # type: ignore[assignment]

        latest = await svc.latest_ready_preview(LOCAL, "proj-1")
        assert latest.preview_id == "preview-new"
        assert latest.port == 8001

        opened_handle, bootstrap = await svc.open_latest_preview(LOCAL, "proj-1")
        assert opened_handle.preview_id == "preview-new"
        assert bootstrap.ticket == "one-time-ticket"

        # Empty project returns 404 not_found
        with pytest.raises(ServiceError) as missing:
            await svc.latest_ready_preview(LOCAL, "proj-empty")
        assert missing.value.code == "not_found"
        assert missing.value.status == 404
    finally:
        await store.close()


def test_session_create_omits_unset_reasoning_effort_from_dump() -> None:
    plain = SessionCreate(request_key="k1")
    dumped = plain.model_dump(mode="json")
    assert "reasoning_effort" not in dumped

    explicit = SessionCreate(request_key="k2", reasoning_effort="low")
    assert explicit.model_dump(mode="json")["reasoning_effort"] == "low"

    with pytest.raises(ValidationError):
        SessionCreate(request_key="k3", reasoning_effort="turbo")  # type: ignore[arg-type]

    # Sanity-check parse_json import is exercised
    assert parse_json(json.dumps(dumped))["request_key"] == "k1"
