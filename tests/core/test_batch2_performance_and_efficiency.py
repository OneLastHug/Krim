"""Batch 2 regressions: context pruning, event throttling, shell ergonomics, fast file tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from krim_agent.config import Settings
from krim_agent.configuration import ExecutionConfiguration
from krim_agent.context.builder import validate_groups
from krim_agent.context.pruning import prune_tool_exchanges
from krim_agent.context.types import ContextPolicy
from krim_agent.contracts import Message, ServiceError, encoded
from krim_agent.dev_environment import docker
from krim_agent.dev_environment.backend import DevelopmentBackend
from krim_agent.dev_environment.locking import ProjectLocks
from krim_agent.dev_environment.model import RuntimeSpec
from krim_agent.development.contracts import CommandRequest, EnvironmentHandle
from krim_agent.development.file_tools import (
    WriteInput,
    mutation_payload_and_digest,
    worker_source,
)
from krim_agent.development.file_worker import FileRejected, mutate
from krim_agent.development.ports import EnvironmentRecord
from krim_agent.development.service import (
    DevelopmentService,
    OutputInput,
    ProcessStatusInput,
    ShellInput,
)
from krim_agent.runtime.event_throttle import TransientEventThrottle
from krim_agent.security import Membership, PrincipalContext
from krim_agent.tools.catalog_search import ToolCatalogService, ToolSearchInput
from krim_agent.tools.core import ToolSource, ToolSpec
from krim_agent.tools.session import SessionToolScope

# ---------------------------------------------------------------------------
# 2.1: tool_search tightening, projection-only context pruning & compaction config
# ---------------------------------------------------------------------------


def _sample_catalog_spec(index: int) -> ToolSpec:
    async def noop(args: Any) -> Any:
        return {}

    async def external(inv: Any, args: Any) -> Any:
        return {}

    return ToolSpec(
        f"remote__tool_{index:02d}",
        WriteInput,
        noop,
        {"type": "object"},
        "1",
        f"{index:064x}",
        description=("Detailed tool description " + ("x" * 400)),
        source=ToolSource("mcp", "remote", f"tool_{index:02d}", "b" * 64),
        external_executor=external,
    )


def test_tool_search_browse_defaults_compact_without_activating():
    specs = tuple(_sample_catalog_spec(i) for i in range(40))
    service = ToolCatalogService(specs)
    actor = PrincipalContext("alice", 1, (Membership(workspace_id="local"),))
    scope = SessionToolScope(actor, "local", "sess-1", "turn-1", "run-1")

    # Query browsing defaults to limit=10, activate=False, no input_schema, truncated description.
    result = service.search(scope, ToolSearchInput(query="tool"))
    assert result["activated"] is False
    assert len(result["tools"]) == 10
    assert result["total"] == 40
    assert service.active_specs(scope) == ()
    first = result["tools"][0]
    assert "input_schema" not in first
    assert len(first["description"]) <= 240

    # Max limit capped at 25 (100 rejected).
    with pytest.raises(ValidationError):
        ToolSearchInput(query="", limit=100)

    # Targeted lookup by names automatically activates only those requested tools.
    chosen = service.search(scope, ToolSearchInput(names=("remote__tool_03",)))
    assert chosen["activated"] is True
    assert len(chosen["tools"]) == 1
    assert "input_schema" in chosen["tools"][0]
    assert [spec.name for spec in service.active_specs(scope)] == ["remote__tool_03"]


def test_prune_tool_exchanges_folds_old_large_payloads_and_keeps_recent_and_invariants():
    messages: list[Message] = [
        Message(role="system", content="system prompt"),
        Message(role="user", content="build a 15-file web app"),
    ]
    big_source = "def handler():\n" + ("    x = 1234567890\n" * 400)  # ~7 KB each
    big_search = encoded({
        "tools": [
            {"name": f"tool_{i}", "handle": f"tool_{i}:abc", "input_schema": {"x": "y" * 600}}
            for i in range(15)
        ],
        "total": 15,
    })

    # Step 0: big tool_search
    messages.append(Message(
        role="assistant",
        content="",
        tool_calls=[{"id": "c-search", "name": "tool_search", "arguments": {"query": ""}}],
    ))
    messages.append(Message(role="tool", call_id="c-search", content=big_search))

    # Step 1: protected view_image (must NEVER be pruned)
    image_result = encoded({"ok": True, "media": {"ref": "img-1"}, "note": "a" * 3000})
    messages.append(Message(
        role="assistant",
        content="",
        tool_calls=[{"id": "c-img", "name": "view_image", "arguments": {"path": "snap.png"}}],
    ))
    messages.append(Message(role="tool", call_id="c-img", content=image_result))

    # Steps 2..16: 15 write + read steps
    for i in range(15):
        write_id = f"c-write-{i}"
        read_id = f"c-read-{i}"
        messages.append(Message(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": write_id,
                    "name": "write",
                    "arguments": {"path": f"src/mod_{i}.py", "content": big_source},
                },
                {
                    "id": read_id,
                    "name": "read",
                    "arguments": {"path": f"src/mod_{i}.py"},
                },
            ],
        ))
        messages.append(Message(
            role="tool",
            call_id=write_id,
            content=encoded({"ok": True, "path": f"src/mod_{i}.py", "sha256": "a" * 64}),
        ))
        messages.append(Message(
            role="tool",
            call_id=read_id,
            content=encoded({
                "path": f"src/mod_{i}.py",
                "sha256": "a" * 64,
                "text": big_source,
                "eof": True,
            }),
        ))

    original_dump = [m.model_dump(mode="json") for m in messages]
    before_bytes = len(encoded(original_dump).encode("utf-8"))

    pruned, stats = prune_tool_exchanges(messages, keep_recent_steps=4, min_bytes=2048)

    # Original messages untouched (pure projection)
    assert [m.model_dump(mode="json") for m in messages] == original_dump
    # Exact message count & tool-group invariants preserved
    assert len(pruned) == len(messages)
    validate_groups(pruned[1:])

    after_bytes = len(encoded([m.model_dump(mode="json") for m in pruned]).encode("utf-8"))
    assert stats.pruned_calls >= 11
    assert stats.pruned_results >= 12
    assert after_bytes < before_bytes * 0.35  # >65% byte reduction

    # Protected view_image untouched
    img_msg = next(m for m in pruned if m.call_id == "c-img")
    assert img_msg.content == image_result

    # Old write folded with traceable path/sha256 marker
    old_write_call = pruned[6].tool_calls[0]
    assert "已折叠历史 write 内容: src/mod_0.py" in str(old_write_call["arguments"]["content"])

    # Recent 4 steps preserved verbatim
    for tail_msg, orig_msg in zip(pruned[-12:], messages[-12:], strict=True):
        assert tail_msg.model_dump(mode="json") == orig_msg.model_dump(mode="json")


def test_execution_configuration_exposes_compaction_trigger_while_policy_contract_holds():
    assert ContextPolicy().compaction_trigger_tokens == 900_000
    assert Settings().context_compaction_trigger_tokens is None
    assert ExecutionConfiguration().context_window_tokens == 272_000
    assert ExecutionConfiguration().context_compaction_trigger_tokens is None


# ---------------------------------------------------------------------------
# 2.2: TransientEventThrottle stops file_change_preview & model_activity storm
# ---------------------------------------------------------------------------


def test_transient_event_throttle_reduces_preview_and_activity_writes_by_over_90_percent():
    now = 0.0
    throttle = TransientEventThrottle(clock=lambda: now)

    persisted_previews = 0
    # Simulate 200 streaming ticks over 40 seconds for one 300-line file write
    for tick in range(200):
        now = tick * 0.2
        if throttle.should_persist(
            "file_change_preview",
            {
                "step_index": 0,
                "provider_call_id": "call-1",
                "name": "write",
                "path": "app.py",
                "lines_added": tick + 1,
                "complete": False,
            },
        ):
            persisted_previews += 1
    # Final complete=True ALWAYS persists
    assert throttle.should_persist(
        "file_change_preview",
        {
            "step_index": 0,
            "provider_call_id": "call-1",
            "name": "write",
            "path": "app.py",
            "lines_added": 300,
            "complete": True,
        },
    )
    persisted_previews += 1
    assert persisted_previews <= 3  # >98% reduction vs 201 rows

    # Card identity replacement (replaces_provider_call_id) always persists for UI continuity
    assert throttle.should_persist(
        "file_change_preview",
        {
            "step_index": 0,
            "provider_call_id": "real-call-1",
            "replaces_provider_call_id": "call-1",
            "name": "write",
            "path": "app.py",
            "lines_added": 10,
            "complete": False,
        },
    )

    # Model activity: phase transitions always persist; 120s reasoning ticks heavily throttled
    persisted_activity = 0
    for sec in range(120):
        now = 100.0 + sec
        phase = "reasoning" if sec < 110 else "tool_arguments"
        if throttle.should_persist("model_activity", {"step_index": 1, "phase": phase}):
            persisted_activity += 1
    assert persisted_activity <= 18  # >85% reduction vs 120 rows

    # Critical durable events are NEVER suppressed
    for kind in (
        "model_start", "text", "tool_start", "tool_intent", "tool_end", "usage", "terminal"
    ):
        assert throttle.should_persist(kind, {"step_index": 1}) is True


# ---------------------------------------------------------------------------
# 2.3: Shell wait_seconds, read_output state/exit_code, process_status wait, self_wait reconcile
# ---------------------------------------------------------------------------


def test_shell_and_process_input_defaults_and_limits():
    shell_default = ShellInput(command="pytest -q")
    assert shell_default.wait_seconds == 15.0

    shell_long = ShellInput(command="pytest -q", wait_seconds=60.0)
    assert shell_long.wait_seconds == 60.0

    with pytest.raises(ValidationError):
        ShellInput(command="pytest -q", wait_seconds=61.0)

    status_default = ProcessStatusInput(process_id="proc-1")
    assert status_default.wait_seconds == 0.0
    status_wait = ProcessStatusInput(process_id="proc-1", wait_seconds=30.0)
    assert status_wait.wait_seconds == 30.0

    with pytest.raises(ValidationError):
        ProcessStatusInput(process_id="proc-1", wait_seconds=31.0)

    # CommandRequest allows up to 60s
    env = EnvironmentHandle(
        owner_id="p1", project_id="proj1", environment_id="env1", generation=1, state="ready",
    )
    assert CommandRequest.model_fields["wait_seconds"].default == 15.0
    assert env.state == "ready"


async def test_read_output_includes_state_and_exit_code_and_process_status_waits():
    env = EnvironmentHandle(
        owner_id="p1", project_id="proj1", environment_id="env1", generation=1, state="ready",
    )
    ownership = SimpleNamespace(session_id="sess-1", owner_id="p1", run_id="run-1")
    record = SimpleNamespace(
        handle=SimpleNamespace(environment=env, ownership=ownership, process_id="proc-1")
    )
    inspect_calls = 0

    class FakeTerminal:
        async def read_output(self, handle: Any, cursor: int) -> Any:
            return SimpleNamespace(
                model_dump=lambda mode="json": {
                    "process_id": "proc-1",
                    "cursor": cursor,
                    "next_cursor": 6,
                    "text": "hello\n",
                    "truncated": False,
                    "eof": True,
                }
            )

        async def inspect(self, handle: Any) -> Any:
            nonlocal inspect_calls
            inspect_calls += 1
            done = inspect_calls >= 2
            return SimpleNamespace(
                state="exited" if done else "running",
                exit_code=0 if done else None,
                model_dump=lambda mode="json": {
                    "process_id": "proc-1",
                    "state": "exited" if done else "running",
                    "exit_code": 0 if done else None,
                },
            )

    service = object.__new__(DevelopmentService)
    service.terminal = FakeTerminal()  # type: ignore[assignment]
    service.repositories = SimpleNamespace(
        processes=SimpleNamespace(get=lambda pid: asyncio.sleep(0, result=record))
    )
    scope = SimpleNamespace(
        actor=SimpleNamespace(principal_id="p1"),
        environment=env,
        ownership=ownership,
        check=lambda: None,
    )
    service.current = lambda inv: scope  # type: ignore[method-assign]
    inv = SimpleNamespace(name="process_status", call_id="c1", run_id="run-1")

    # process_status with wait_seconds=1.0 waits until state becomes exited
    status_out = await service.execute(
        inv, ProcessStatusInput(process_id="proc-1", wait_seconds=1.0), None
    )
    assert status_out["state"] == "exited"
    assert status_out["exit_code"] == 0
    assert inspect_calls >= 2

    # read_output includes state and exit_code
    read_out = await service.execute(
        SimpleNamespace(name="read_output", call_id="c2", run_id="run-1"),
        OutputInput(process_id="proc-1", cursor=0),
        None,
    )
    assert read_out["text"] == "hello\n"
    assert read_out["state"] == "exited"
    assert read_out["exit_code"] == 0


async def test_self_wait_auto_reconciles_exited_job_but_blocks_running_service(tmp_path):
    from krim_agent.development.ports import RuntimeStatus
    from tests.agent_core.test_collaboration_resource_host import (
        Parameters,
        _calling,
        context,
        dev_process,
        invocation,
        producing,
        rows,
        setup,
        spec,
        terminal,
    )

    async with setup(tmp_path) as state:
        run_id = state.ids[0]
        shell_spec = spec("shell", risk="exec", capability="command")
        write_spec = spec("write", risk="write", capability="write")

        async def probe_stop(rec: Any) -> RuntimeStatus | None:
            if rec.handle.state == "exited" and rec.execution_id is not None:
                return RuntimeStatus(rec.execution_id, "exited", rec.handle.exit_code)
            return RuntimeStatus(rec.execution_id or "live", "running", None)

        state.host.development_stop = probe_stop

        # 1) Start a shell job that exits in the background WITHOUT the model polling process_status
        async with producing(state.runtime, run_id):
            c1 = invocation(run_id, shell_spec, "shell-1")
            with _calling(c1):
                async with state.host.effect_scope(c1, shell_spec, Parameters(), context()):
                    record = await dev_process(
                        state, run_id, call="shell-1", operation="op-exited"
                    )
                    await state.host.bind_job(kind="development", operation_id="op-exited")

            # Mark process exited on durable ledger (finished shell before next turn)
            await terminal(state, record, execution="exec-1", terminal_state="exited", code=0)

            # 2) Next write tool auto-reconciles the exited job instead of failing with self_wait!
            c2 = invocation(run_id, write_spec, "write-1")
            entered = False
            with _calling(c2):
                async with state.host.effect_scope(c2, write_spec, Parameters(), context()):
                    entered = True
            assert entered is True

            # 3) A genuinely still-running project_service MUST still fail with self_wait
            c3 = invocation(run_id, shell_spec, "svc-1")
            with _calling(c3):
                async with state.host.effect_scope(c3, shell_spec, Parameters(), context()):
                    await dev_process(
                        state, run_id, call="svc-1", operation="op-live-svc",
                        lifecycle="project_service",
                    )
                    await state.host.bind_job(kind="development", operation_id="op-live-svc")

            c4 = invocation(run_id, write_spec, "write-2")
            with _calling(c4):
                with pytest.raises(ServiceError, match="self_wait"):
                    async with state.host.effect_scope(c4, write_spec, Parameters(), context()):
                        pytest.fail("conflicting write entered while project_service still running")
            assert any(r["status"] == "job" for r in await rows(state))


# ---------------------------------------------------------------------------
# 2.4: create_parents=True, parallel read concurrency, persistent container fast exec
# ---------------------------------------------------------------------------


def test_write_create_parents_creates_nested_dirs_and_preserves_security(tmp_path):
    req = WriteInput(path="a/b/c/hello.py", content="print('hi')\n")
    assert req.create_parents is True
    payload = {"operation": "write", **req.model_dump(mode="json")}

    result = mutate(str(tmp_path), payload)
    assert result["created"] is True
    assert (tmp_path / "a" / "b" / "c" / "hello.py").read_text(encoding="utf-8") == "print('hi')\n"

    # Explicit create_parents=False still rejects missing parents
    req_no_parents = WriteInput(path="missing/sub/x.py", content="x", create_parents=False)
    with pytest.raises(FileNotFoundError):
        mutate(str(tmp_path), {"operation": "write", **req_no_parents.model_dump(mode="json")})

    # Symlink parent still rejected even with create_parents=True
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises((OSError, FileRejected)):
        mutate(
            str(tmp_path),
            {
                "operation": "write",
                "path": "escape/nested/pwn.py",
                "content": "bad",
                "expected_sha256": None,
                "create_parents": True,
            },
        )
    assert not (outside / "nested").exists()

    # Protected paths still rejected even with create_parents=True
    with pytest.raises(FileRejected, match="permission_denied"):
        mutate(
            str(tmp_path),
            {
                "operation": "write",
                "path": "nested/.env",
                "content": "SECRET=1",
                "expected_sha256": None,
                "create_parents": True,
            },
        )


def test_development_registry_marks_read_tools_parallel_and_write_tools_exclusive():
    service = object.__new__(DevelopmentService)
    service._file_worker_source = worker_source()
    service.previews = None
    service.browsers = None
    service.git = None
    registry = service.registry()

    for name in ("read", "list", "find", "search", "process_status", "read_output"):
        assert registry.get(name).concurrency == "parallel", name
    for name in ("write", "edit", "remove", "shell", "stop_process", "write_stdin"):
        assert registry.get(name).concurrency == "exclusive", name


async def test_persistent_container_fast_exec_caches_verified_container_and_runs_worker(tmp_path):
    project_root = tmp_path / "workspace"
    project_root.mkdir()
    st = os.stat(project_root)
    cid = "a" * 64
    env_handle = EnvironmentHandle(
        owner_id="p1",
        project_id="proj1",
        environment_id="env1",
        generation=1,
        state="ready",
    )
    record = EnvironmentRecord(
        environment=env_handle,
        image_id="sha256:" + ("1" * 64),
        content_path=project_root,
        content_device=st.st_dev,
        content_inode=st.st_ino,
        container_id=cid,
        resource_policy="unlimited",
    )
    spec = RuntimeSpec(record)
    record = replace(record, configuration_digest=spec.fingerprint)

    inspect_payload = [{
        "Id": cid,
        "Name": "/" + spec.name,
        "Image": record.image_id,
        "Path": "/bin/sleep",
        "Args": ["infinity"],
        "Config": {
            "Image": record.image_id,
            "User": docker.USER,
            "WorkingDir": "/workspace",
            "Entrypoint": ["/bin/sleep"],
            "Cmd": ["infinity"],
            "Healthcheck": {"Test": ["NONE"]},
            "OpenStdin": False,
            "Tty": False,
            "Labels": docker.labels(spec),
            "Env": [
                "HOME=" + docker.HOME,
                "npm_config_cache=/workspace/.cache/npm",
                "PIP_CACHE_DIR=/workspace/.cache/pip",
            ],
        },
        "HostConfig": {
            "Runtime": "runsc",
            "ReadonlyRootfs": True,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "RestartPolicy": {"Name": "no"},
            "LogConfig": {"Type": "none"},
            "NetworkMode": "none",
            "Memory": 0,
            "MemorySwap": 0,
            "NanoCpus": 0,
            "PidsLimit": None,
            "Ulimits": [],
            "IpcMode": "none",
            "Tmpfs": docker.tmpfs(spec),
            "Mounts": [{
                "Type": "bind",
                "Source": str(project_root),
                "Target": "/workspace",
                "ReadOnly": False,
                "BindOptions": {"Propagation": "rprivate", "NonRecursive": True},
            }],
        },
        "Mounts": [
            {
                "Type": "bind",
                "Destination": "/workspace",
                "Source": str(project_root),
                "RW": True,
                "Propagation": "rprivate",
            },
        ],
        "NetworkSettings": {"Networks": {"none": {}}},
        "State": {"Running": True, "Status": "running"},
    }]

    class FakeFastRunner:
        prefix = ("/usr/bin/docker",)

        def __init__(self) -> None:
            self.inspect_calls = 0
            self.exec_calls: list[tuple[str, ...]] = []

        async def run(self, args: tuple[str, ...]) -> docker.Reply:
            if args[:2] == ("container", "inspect"):
                self.inspect_calls += 1
                return docker.Reply(0, json.dumps(inspect_payload))
            raise AssertionError(f"unexpected docker run: {args}")

        async def run_with_input(
            self, args: tuple[str, ...], stdin_bytes: bytes, *, timeout_seconds: float = 20.0
        ) -> docker.Reply:
            self.exec_calls.append(args)
            assert args[0] == "exec"
            assert "--user=65532:65532" in args
            assert "--workdir=/workspace" in args
            assert cid in args
            digest = args[-1]
            assert hashlib.sha256(stdin_bytes).hexdigest() == digest
            req = json.loads(stdin_bytes.decode("ascii"))
            res = mutate(str(project_root), req)
            return docker.Reply(0, json.dumps({"ok": True, **res}))

    class FakeRepo:
        async def resolve(self, handle: EnvironmentHandle) -> EnvironmentRecord:
            return record

        async def compare_and_swap(
            self, expected: EnvironmentRecord, updated: EnvironmentRecord
        ) -> EnvironmentRecord:
            return updated

    async def allow_all(handle: EnvironmentHandle, action: str) -> None:
        return None

    runner = FakeFastRunner()
    locks_dir = tmp_path / "locks"
    locks_dir.mkdir(mode=0o700)
    locks = ProjectLocks(locks_dir)
    backend = DevelopmentBackend(
        FakeRepo(),  # type: ignore[arg-type]
        locks,
        allow_all,  # type: ignore[arg-type]
        runner=runner,  # type: ignore[arg-type]
        mount_check=lambda _s: None,
    )

    # Write 5 files sequentially: should inspect container ONLY ONCE and reuse verified cid 5 times!
    src = worker_source()
    for i in range(5):
        w = WriteInput(path=f"pkg/file_{i}.py", content=f"v = {i}\n")
        stdin_bytes, digest = mutation_payload_and_digest(w)
        reply = await backend.execute_file_worker(env_handle, src, digest, stdin_bytes)
        assert reply is not None
        code, stdout, _ = reply
        assert code == 0
        parsed = json.loads(stdout)
        assert parsed["ok"] is True
        assert (project_root / "pkg" / f"file_{i}.py").read_text(encoding="utf-8") == f"v = {i}\n"

    assert runner.inspect_calls == 1
    assert len(runner.exec_calls) == 5
