"""Batch 1 regression tests for standalone subagents P0 fixes, budgets, wind-down, and cleanup."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from krim_agent.composition_policy import _STANDALONE_DEFERRED_TOOLS
from krim_agent.config import Settings
from krim_agent.configuration import load_configuration
from krim_agent.contracts import Message, RunRequest, ServiceError, parse_json
from krim_agent.model_gateway.contracts import (
    Gateway,
    GatewayModel,
    GatewaySelection,
    GatewayUpdate,
)
from krim_agent.model_gateway.runtime import GatewayRuntime
from krim_agent.model_gateway.service import ModelGatewayService
from krim_agent.providers.openai_compatible import OpenAICompatibleProvider
from krim_agent.providers.unconfigured import UnconfiguredProvider
from krim_agent.runtime.engine import AgentLoop
from krim_agent.runtime.model_step import ModelStep
from krim_agent.runtime.service import RunBinding
from krim_agent.sandbox.filesystem import ProjectFiles
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.storage.subagent_models import subagent_tasks
from krim_agent.subagents.budgets import RequestBudgets
from krim_agent.subagents.integration import root_merge
from krim_agent.subagents.providers.process import PREPARE_WORKSPACE_SCRIPT
from krim_agent.subagents.storage import SubagentStore
from krim_agent.subagents.types import TreeScope
from krim_agent.subagents.workspace import WorkspaceIsolation
from krim_agent.tools.executor import ToolExecutor
from krim_agent.tools.registry import ToolRegistry
from krim_agent.workspace_isolation.paths import workspace_directory

_AGENT_CORE_TEST_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "agent_core")
)


async def test_root_merge_applies_summary_only_patch_and_nested_subdir(tmp_path: Path) -> None:
    """S-B1 + S-B5: legacy summary-only workspace_patch applies files and creates subdirs."""
    if _AGENT_CORE_TEST_DIR not in sys.path:
        sys.path.insert(0, _AGENT_CORE_TEST_DIR)
    from tests.agent_core.test_subagent_integration import (
        PROJECT,
        invocation,
        scenario,
    )

    env = await scenario(tmp_path, name="batch1_merge.sqlite", event_shape="process")
    try:
        # Also test adding a file inside a brand-new nested directory by creating a fresh patch.
        created_dirs: list[str] = []
        orig_mkdir = env.port.make_directory

        async def track_mkdir(project_id: str, path: str) -> dict[str, Any]:
            created_dirs.append(path)
            return await orig_mkdir(project_id, path)

        env.port.make_directory = track_mkdir  # type: ignore[method-assign]
        assignment_dir = env.patch.directory
        await env.port.write(PROJECT, f"{assignment_dir}/nested/deep/new_mod.py", "x = 42\n")
        isolation = WorkspaceIsolation(env.port)
        new_patch = await isolation.collect(
            env.patch.model_copy(update={"changes": ()}),
            env.baseline,
        )
        # Re-seed summary-only workspace_patch event with empty changes list.
        child_run_id = (
            await env.store.work_read(
                lambda conn: conn.execute(select(subagent_tasks.c.run_id))
            )
        ).scalar_one()
        await env.store.append(
            str(child_run_id),
            "workspace_patch",
            {
                "patch_fingerprint": new_patch.fingerprint,
                "baseline_fingerprint": env.baseline.fingerprint,
                "source_project_id": PROJECT,
                "directory": assignment_dir,
                "mode": "isolated_write",
                "input_version": 1,
                "truncated": False,
                "changes": [],
            },
            event_id="seed-patch:nested",
        )

        result = await root_merge(
            env.store,
            env.caller,
            invocation(env.root_run, call_id="merge-nested"),
            env.task_id,
            new_patch.fingerprint,
            env.port,
        )
        assert result["state"] == "integrated"
        assert set(result["applied"]) == {"app.py", "nested/deep/new_mod.py"}
        assert env.port._files[f"{PROJECT}:app.py"] == "print('v2')\n"
        assert env.port._files[f"{PROJECT}:nested/deep/new_mod.py"] == "x = 42\n"
        assert "nested/deep" in created_dirs
    finally:
        await env.store.close()


def test_prepare_workspace_script_worktree_over_400_files_overlays_only_dirty(
    tmp_path: Path,
) -> None:
    """S-B2: git worktree overlays only dirty files without hitting 400-file truncation."""
    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True,
        )

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    for idx in range(430):
        (tmp_path / f"f-{idx:04d}.txt").write_text(f"clean-{idx}\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "init 430 files")

    # Dirty working-tree mutations: 1 modified, 1 untracked, 1 deleted.
    (tmp_path / "f-0000.txt").write_text("dirty-0\n", encoding="utf-8")
    (tmp_path / "untracked.txt").write_text("new-untracked\n", encoding="utf-8")
    (tmp_path / "f-0001.txt").unlink()

    directory = workspace_directory("big-repo-worker")
    run = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            PREPARE_WORKSPACE_SCRIPT,
            directory,
            json.dumps({"max_files": 400, "max_file_bytes": 1_048_576}),
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=True,
    )
    manifest = json.loads(run.stdout)
    assert manifest["mode"] == "worktree"
    assert manifest["truncated"] is False
    assert manifest["skipped"] == 0
    assert manifest["copied"] == 2  # only dirty + untracked!
    target = tmp_path / directory
    assert (target / "f-0000.txt").read_text(encoding="utf-8") == "dirty-0\n"
    assert (target / "untracked.txt").read_text(encoding="utf-8") == "new-untracked\n"
    assert not (target / "f-0001.txt").exists()
    assert (target / "f-0429.txt").read_text(encoding="utf-8") == "clean-429\n"


async def test_gateway_subagent_auto_fallback_when_host_unconfigured(tmp_path: Path) -> None:
    """S-B3: model: null setups with default subagent_mode='host' auto-fallback to gateway."""
    store = await SQLiteStore.open(tmp_path / "gw.sqlite")
    settings = Settings()
    executor = ToolExecutor(ToolRegistry(()), lambda _inv: _async_allow())
    unconfigured = UnconfiguredProvider()
    main_binding = RunBinding.freeze(
        "target-http", AgentLoop(store, unconfigured, executor, settings), settings,
    )
    delegate_key = "subagent:target-http:explorer"
    sub_binding = RunBinding.freeze(
        delegate_key, AgentLoop(store, unconfigured, executor, settings), settings,
    )
    runs_stub: Any = SimpleNamespace(
        bindings={"target-http": main_binding},
        delegates={delegate_key: sub_binding},
        tasks={},
    )
    gw = Gateway(
        gateway_id="main",
        name="Main",
        base_url="https://api.example.com/v1",
        models=(GatewayModel(id="gpt-test", display_name="GPT Test"),),
    )
    service = ModelGatewayService(store)
    runtime = GatewayRuntime(service, runs_stub)
    try:
        await service.update(
            "alice",
            GatewayUpdate(
                expected_revision=0,
                request_key="req-init",
                gateways=(gw,),
                default_selection=GatewaySelection(gateway_id="main", model_id="gpt-test"),
                subagent_mode="host",
            ),
        )
        parent_binding = await runtime.for_create("alice", "target-http", None)
        parent_target = parse_json(parent_binding.descriptor_json)
        assert isinstance(parent_target, dict)
        resolved = await runtime.for_subagent(
            delegate_key, owner_id="alice", parent_target=parent_target,
        )
        assert resolved is not None
        assert isinstance(resolved.loop.provider, OpenAICompatibleProvider)
        assert resolved.loop.provider.config.model == "gpt-test"
    finally:
        await runtime.close()
        await store.close()


async def _async_allow() -> str:
    return "allow"


def test_standalone_default_subagents_and_core_tools(tmp_path: Path) -> None:
    """S-U1: standalone preset enables explorer/worker subagents and core delegation tools."""
    cfg_path = tmp_path / "krim.yaml"
    cfg_path.write_text(
        "schema_version: 1\n"
        "deployment_mode: standalone\n",
        encoding="utf-8",
    )
    cfg_path.chmod(0o600)
    loaded = load_configuration(cfg_path, environment={})
    assert loaded.subagents.enabled is True
    assert loaded.subagents.default_profile == "explorer"
    assert set(loaded.subagents.profiles) >= {"explorer", "worker"}
    assert loaded.subagents.profiles["explorer"].workspace == "shared_read_only"
    assert loaded.subagents.profiles["explorer"].max_steps == 20
    assert loaded.subagents.profiles["worker"].workspace == "isolated_write"
    assert loaded.subagents.profiles["worker"].max_steps == 30

    # Explicit enabled: false must still be respected.
    disabled_path = tmp_path / "disabled.yaml"
    disabled_path.write_text(
        "schema_version: 1\n"
        "deployment_mode: standalone\n"
        "subagents:\n"
        "  enabled: false\n",
        encoding="utf-8",
    )
    disabled_path.chmod(0o600)
    assert load_configuration(disabled_path, environment={}).subagents.enabled is False

    # Core tool exposure vs deferred tools.
    for tool in ("spawn_agent", "send_message", "wait_agent"):
        assert tool not in _STANDALONE_DEFERRED_TOOLS
    for tool in ("workspace_diff", "workspace_integrate"):
        assert tool in _STANDALONE_DEFERRED_TOOLS


async def test_independent_budgets_shared_pool_and_turn_reset(tmp_path: Path) -> None:
    """S-B6 + S-U2: 4 parallel children reserve full independent caps & turn reset clears spent."""
    store = await SQLiteStore.open(tmp_path / "budgets.sqlite")
    try:
        repo = SubagentStore(store)
        budgets = RequestBudgets(store)
        run, _ = await store.begin(
            RunRequest(request_key="r1", text="hi", target="target-http"), {"k": 1},
        )
        from krim_agent.context.types import ContextPolicy
        from krim_agent.sessions.types import SessionCreate
        from krim_agent.storage import sessions as session_sql

        sess = await session_sql.create_session(
            store, "local", "local", SessionCreate(request_key="s1"),
            {"k": 1}, ContextPolicy(), Settings(),
        )
        tree = await repo.ensure_tree(
            TreeScope(session_id=sess.id, workspace_id="local", owner_id="local", request_key="t1")
        )
        await budgets.ensure(tree["tree_id"], None, initial_spent=0)
        for i in range(4):
            lease = await budgets.reserve(
                tree["tree_id"], f"child-{i}", 25, shared_pool=True,
            )
            assert lease["limit"] == 25
            assert lease["remaining"] == 25

        # Test reset_for_turn on a finite tree cap.
        await budgets.reset_for_turn(tree["tree_id"], 5, initial_spent=0)
        for i in range(5):
            await budgets.charge(tree["tree_id"], run.id, i, None)
        with pytest.raises(ServiceError, match="step_limit"):
            await budgets.charge(tree["tree_id"], run.id, 5, None)
        reset = await budgets.reset_for_turn(tree["tree_id"], 5, initial_spent=0)
        assert reset["spent"] == 0
        assert reset["remaining"] == 5
    finally:
        await store.close()


def test_model_step_wind_down_final_step() -> None:
    """A4: subagent final step disables tools and appends wind-down reporting directive."""
    dummy_provider: Any = SimpleNamespace(
        config=SimpleNamespace(model="gpt-5", max_tool_calls=None),
    )

    async def noop_emit(_k: str, _d: dict[str, Any]) -> Any:
        return None

    stepper = ModelStep(
        dummy_provider,
        noop_emit,
        lambda: None,
        max_steps=4,
        max_output=None,
        deadline=None,
        workspace=False,
        wind_down_final_step=True,
    )
    # Step 2 remaining (index=2): tools still allowed, budget notice appended.
    stepper.index = 2
    b2 = stepper.request_budget(4, 10)
    assert b2.max_tool_calls_this_step == 4
    m2 = stepper.with_budget_prompt([Message(role="system", content="sys")], b2)
    assert "[BUDGET NOTICE]" in m2[0].content

    # Final step (index=3, remaining=1): tools disabled (0) + wind-down directive.
    stepper.index = 3
    b1 = stepper.request_budget(4, 10)
    assert b1.max_tool_calls_this_step == 0
    m1 = stepper.with_budget_prompt([Message(role="system", content="sys")], b1)
    assert "[FINAL STEP — WIND DOWN]" in m1[0].content


def test_sandbox_remove_managed_workspace(tmp_path: Path) -> None:
    """S-B8: remove_managed_workspace deletes isolated dir + marker and rejects unsafe paths."""
    fs = ProjectFiles(tmp_path)
    env_id = "11111111-1111-1111-1111-111111111111"
    proj_id = "22222222-2222-2222-2222-222222222222"
    content = tmp_path / env_id / "projects" / proj_id / "content"
    directory = workspace_directory("worker-cleanup")
    ws = content / directory
    ws.mkdir(parents=True)
    (ws / "app.py").write_text("hello\n", encoding="utf-8")
    marker = content / (directory + ".prepared.json")
    marker.write_text('{"mode":"copy"}', encoding="utf-8")

    with pytest.raises(ServiceError, match="invalid_input"):
        fs.remove_managed_workspace(env_id, proj_id, "src/app.py")

    assert fs.remove_managed_workspace(env_id, proj_id, directory) is True
    assert not ws.exists()
    assert not marker.exists()
    assert fs.remove_managed_workspace(env_id, proj_id, directory) is False
