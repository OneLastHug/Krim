"""Regression tests for Track 2 composition.py refactoring.

Covers:
1. AsyncExitStack startup rollback before and after ``Application`` creation.
2. Unified execution policy evaluation shared by ``guard`` and
   ``recheck_execution_policy``, including collaboration tool authorization.
3. Unified ``resolve_principal`` behavior across managed/legacy/local modes.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr

import krim_agent.composition as composition_module
import krim_agent.project_access.execution as project_execution
from krim_agent.composition import open_application
from krim_agent.composition_policy import (
    authorize_collaboration_tool_in_tx,
    evaluate_execution_policy,
    resolve_principal,
)
from krim_agent.contracts import ServiceError, encoded
from krim_agent.providers.openai_compatible import OpenAICompatibleConfig, OpenAICompatibleProvider
from krim_agent.security import LOCAL, AccessPolicy, Credential, Membership
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.tools.core import Invocation, ToolSpec
from krim_agent.tools.session import SessionToolScope


class _EmptyInput(BaseModel):
    pass


async def _noop_tool(_params: object) -> object:
    return {"ok": True}


async def _noop_scoped(_inv: object, _parsed: object, _ctx: object) -> object:
    return {"ok": True}


def _spec(
    name: str,
    *,
    risk: str = "write",
    capability: str | None = "write",
    version: str = "development/1",
) -> ToolSpec:
    return ToolSpec(
        name=name,
        parameters=_EmptyInput,
        executor=_noop_tool,
        output_schema={"type": "object"},
        version=version,
        implementation_digest=hashlib.sha256(name.encode()).hexdigest(),
        risk=risk,  # type: ignore[arg-type]
        scoped_executor=_noop_scoped if risk != "read" else None,
        capability=capability,
        description=f"test {name}",
    )


def _invocation(spec: ToolSpec, *, run_id: str = "run-1") -> Invocation:
    return Invocation(
        run_id=run_id,
        call_id="call-1",
        span_id="span-1",
        step_index=0,
        name=spec.name,
        arguments_json=encoded({}),
        tool_hash=spec.fingerprint,
    )


def _scope(*, project_id: str | None = "proj-1", session_id: str = "sess-1") -> SessionToolScope:
    return SessionToolScope(
        actor=LOCAL,
        workspace_id="local",
        session_id=session_id,
        turn_id="turn-1",
        run_id="run-1",
        project_id=project_id,
        check=lambda: None,
    )


@pytest.mark.asyncio
async def test_startup_rollback_closes_pre_application_resources_in_lifo_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    original_store_open = SQLiteStore.open

    async def tracked_store_open(path: Path, **kwargs: Any) -> SQLiteStore:
        store = await original_store_open(path, **kwargs)
        orig_close = store.close

        async def wrapped_close() -> None:
            events.append("store.close")
            await orig_close()

        monkeypatch.setattr(store, "close", wrapped_close)
        return store

    original_identities_open = composition_module.IdentityService.open

    async def tracked_identities_open(store: SQLiteStore) -> Any:
        svc = await original_identities_open(store)
        orig_close = svc.close

        async def wrapped_close() -> None:
            events.append("identities.close")
            await orig_close()

        monkeypatch.setattr(svc, "close", wrapped_close)
        return svc

    class TrackedProvider(OpenAICompatibleProvider):
        async def close(self) -> None:
            events.append("provider.close")
            await super().close()

    def failing_run_service(*_args: Any, **_kwargs: Any) -> Any:
        raise ServiceError("execution_error")

    monkeypatch.setattr(composition_module.SQLiteStore, "open", staticmethod(tracked_store_open))
    monkeypatch.setattr(
        composition_module.IdentityService, "open", staticmethod(tracked_identities_open)
    )
    monkeypatch.setattr(composition_module, "OpenAICompatibleProvider", TrackedProvider)
    monkeypatch.setattr(composition_module, "RunService", failing_run_service)

    db_path = tmp_path / "rollback-pre.sqlite"
    with pytest.raises(ServiceError, match="execution_error"):
        await open_application(
            db_path,
            http_config=OpenAICompatibleConfig(base_url="http://127.0.0.1:9/v1", model="dummy"),
        )

    assert events == ["provider.close", "identities.close", "store.close"]


@pytest.mark.asyncio
async def test_startup_rollback_transfers_ownership_to_application_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_closes: list[str] = []
    store_closes: list[str] = []

    original_store_open = SQLiteStore.open

    async def tracked_store_open(path: Path, **kwargs: Any) -> SQLiteStore:
        store = await original_store_open(path, **kwargs)
        orig_close = store.close

        async def wrapped_close() -> None:
            store_closes.append("store.close")
            await orig_close()

        monkeypatch.setattr(store, "close", wrapped_close)
        return store

    original_app_close = composition_module.Application.close

    async def tracked_app_close(self: Any) -> None:
        app_closes.append("application.close")
        await original_app_close(self)

    async def failing_attach_eval(**_kwargs: Any) -> None:
        raise RuntimeError("eval_startup_boom")

    monkeypatch.setattr(composition_module.SQLiteStore, "open", staticmethod(tracked_store_open))
    monkeypatch.setattr(composition_module.Application, "close", tracked_app_close)
    monkeypatch.setattr(composition_module, "attach_product_evaluation", failing_attach_eval)

    with pytest.raises(RuntimeError, match="eval_startup_boom"):
        await open_application(tmp_path / "rollback-post.sqlite")

    # Application.close() runs exactly once and closes store once (no double-close).
    assert app_closes == ["application.close"]
    assert store_closes == ["store.close"]


@pytest.mark.asyncio
async def test_evaluate_execution_policy_unifies_collaboration_and_remove_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    work_read_count = 0

    class _FakeStore:
        async def work_read(self, op: Any) -> Any:
            nonlocal work_read_count
            work_read_count += 1
            return await op(object())

    class _FakeInteractions:
        async def permits(
            self, _scope: SessionToolScope, _spec: ToolSpec, **_kwargs: Any
        ) -> bool:
            calls.append("interactions.permits")
            return True

    class _FakeAutoReviewer:
        async def decide(self, *_args: Any) -> str:
            return "allow"

        async def record_policy(self, *_args: Any) -> None:
            return None

    async def fake_session_decision(
        _store: Any,
        _scope: Any,
        _spec: Any,
        _inv: Any,
        *,
        trusted_preparation: bool = False,
        **_kwargs: Any,
    ) -> str:
        calls.append(f"session_decision(preparing={trusted_preparation})")
        return "allow"

    monkeypatch.setattr(project_execution, "session_decision", fake_session_decision)

    def _make_collab(*, action: bool, recovery: bool, preparing: bool) -> Any:
        async def auth_action(*_a: Any) -> bool:
            calls.append("workspace_actions")
            return action

        async def auth_recovery(*_a: Any) -> bool:
            calls.append("workspace_recovery")
            return recovery

        async def auth_prep(*_a: Any) -> bool:
            calls.append("execution.prep")
            return preparing

        async def auth_tool(*_a: Any, **_kw: Any) -> None:
            calls.append("execution.tool")

        return SimpleNamespace(
            workspace_actions=SimpleNamespace(authorize_tool_in_transaction=auth_action),
            workspace_recovery=SimpleNamespace(authorize_tool_in_transaction=auth_recovery),
            execution=SimpleNamespace(
                authorize_preparation_tool_in_transaction=auth_prep,
                authorize_tool_in_transaction=auth_tool,
            ),
        )

    remove_spec = _spec("remove")
    remove_inv = _invocation(remove_spec)
    scope = _scope(project_id="proj-1")

    # 1. remove without action_call is denied in both guard and recheck paths.
    decision_denied = await evaluate_execution_policy(
        store=_FakeStore(),  # type: ignore[arg-type]
        interactions=_FakeInteractions(),  # type: ignore[arg-type]
        automatic_review=_FakeAutoReviewer(),  # type: ignore[arg-type]
        collaboration=_make_collab(action=False, recovery=False, preparing=False),
        scope=scope,
        spec=remove_spec,
        invocation=remove_inv,
        allow_projectless_decision=False,
    )
    assert decision_denied == "deny"
    assert work_read_count == 1
    assert calls == ["workspace_actions", "workspace_recovery", "execution.prep", "execution.tool"]

    # 2. remove authorized by workspace_actions short-circuits collaboration checks and proceeds.
    calls.clear()
    work_read_count = 0
    decision_allowed = await evaluate_execution_policy(
        store=_FakeStore(),  # type: ignore[arg-type]
        interactions=_FakeInteractions(),  # type: ignore[arg-type]
        automatic_review=_FakeAutoReviewer(),  # type: ignore[arg-type]
        collaboration=_make_collab(action=True, recovery=False, preparing=False),
        scope=scope,
        spec=remove_spec,
        invocation=remove_inv,
        allow_projectless_decision=False,
    )
    assert decision_allowed == "allow"
    assert work_read_count == 1
    assert calls == [
        "workspace_actions",
        "interactions.permits",
        "session_decision(preparing=False)",
    ]

    # 3. Direct transactional helper matches the exact same short-circuit contract.
    calls.clear()
    action_call, preparing = await authorize_collaboration_tool_in_tx(
        _make_collab(action=False, recovery=False, preparing=True),
        object(),
        scope,
        remove_inv,
        remove_spec,
    )
    assert (action_call, preparing) == (False, True)
    assert calls == ["workspace_actions", "workspace_recovery", "execution.prep"]


@pytest.mark.asyncio
async def test_evaluate_execution_policy_recheck_projectless_behavior() -> None:
    class _NeverCalledInteractions:
        async def permits(self, *_args: Any, **_kwargs: Any) -> bool:
            raise AssertionError("interactions.permits must not run for projectless recheck")

    class _FakeAutoReviewer:
        async def decide(self, *_args: Any) -> str:
            raise AssertionError("reviewer must not run for projectless recheck")

        async def record_policy(self, *_args: Any) -> None:
            return None

    project_spec = _spec("write", capability="write")
    non_project_spec = _spec("echo", risk="read", capability=None, version="builtin/1")
    projectless = _scope(project_id=None)

    assert (
        await evaluate_execution_policy(
            store=SimpleNamespace(),  # type: ignore[arg-type]
            interactions=_NeverCalledInteractions(),  # type: ignore[arg-type]
            automatic_review=_FakeAutoReviewer(),  # type: ignore[arg-type]
            collaboration=None,
            scope=projectless,
            spec=project_spec,
            invocation=_invocation(project_spec),
            allow_projectless_decision=False,
        )
        == "deny"
    )
    assert (
        await evaluate_execution_policy(
            store=SimpleNamespace(),  # type: ignore[arg-type]
            interactions=_NeverCalledInteractions(),  # type: ignore[arg-type]
            automatic_review=_FakeAutoReviewer(),  # type: ignore[arg-type]
            collaboration=None,
            scope=projectless,
            spec=non_project_spec,
            invocation=_invocation(non_project_spec),
            allow_projectless_decision=False,
        )
        == "ask"
    )


def test_resolve_principal_covers_managed_access_policy_and_local_modes() -> None:
    managed = SimpleNamespace(managed=True, resolve=lambda pid: f"managed:{pid}")
    assert resolve_principal(managed, None, "u-1") == "managed:u-1"  # type: ignore[arg-type]

    unmanaged = SimpleNamespace(managed=False)
    policy = AccessPolicy(
        credentials=(
            Credential(
                principal_id="alice",
                token=SecretStr("secret-alice-key-1234"),
                memberships=(Membership(workspace_id="ws-1"),),
            ),
        )
    )
    resolved = resolve_principal(unmanaged, policy, "alice")  # type: ignore[arg-type]
    assert resolved.principal_id == "alice"
    assert [m.workspace_id for m in resolved.memberships] == ["ws-1"]

    with pytest.raises(ServiceError, match="unauthorized"):
        resolve_principal(unmanaged, policy, "bob")  # type: ignore[arg-type]

    assert resolve_principal(unmanaged, None, LOCAL.principal_id) == LOCAL  # type: ignore[arg-type]
    assert (
        resolve_principal(unmanaged, None, "other", strict_local=False) == LOCAL  # type: ignore[arg-type]
    )
    with pytest.raises(ServiceError, match="unauthorized"):
        resolve_principal(unmanaged, None, "other", strict_local=True)  # type: ignore[arg-type]
