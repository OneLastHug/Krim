"""Fixed snapshot adapter with real Git files and replaceable Docker transport.

No Docker container is started. The runner executes only the adapter's fixed
worker in the test's own directory, while production parser/inspection/unit
identity/cleanup logic and environment checks remain in the real adapter.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import create_async_engine
from test_workspace_bootstrap_v2 import repository
from test_workspace_cas_v2 import FilePort

from krim_agent.collaboration.workspaces.git_snapshot_adapter import (
    _FIXED_COMMAND,
    DevelopmentGitSnapshotAdapter,
    _cleanup,
    _ReadUnit,
)
from krim_agent.contracts import ServiceError, fingerprint
from krim_agent.dev_environment.docker import Reply
from krim_agent.dev_environment.locking import ProjectLocks
from krim_agent.dev_environment.model import RuntimeSpec
from krim_agent.development.contracts import EnvironmentHandle
from krim_agent.development.ports import EnvironmentRecord
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.security import Membership, PrincipalContext
from krim_agent.storage.development import _environment_json, _environment_record
from krim_agent.storage.development_models import development_environments
from krim_agent.storage.models import metadata

PROJECT = "11111111-1111-4111-8111-111111111111"
IMAGE = "sha256:" + "a" * 64
CID = "b" * 64


class LocalReadRunner:
    """Only the runtime execution transport is replaced; no policy is granted."""

    prefix = ("test-docker",)

    def __init__(self, root: Path):
        self.root = root
        self.calls = []
        self.value = None
        self.on_started = None
        self.forge_mount = False
        self.declared_readonly = "omitted"
        self.fail_creation_reply = False
        self.block_started = None
        self.started = asyncio.Event()

    async def run(self, args):
        self.calls.append(args)
        if args[:2] == ("image", "inspect"):
            return Reply(0, json.dumps([{"Id": IMAGE, "Config": {"Volumes": None}}]))
        if args[0] == "create":
            assert "--pull=never" in args and "--network=none" in args
            assert "--read-only" in args and "--runtime=runsc" in args
            image_at = args.index(IMAGE)
            command = list(args[image_at + 1:])
            labels = {args[i + 1].split("=", 1)[0]: args[i + 1].split("=", 1)[1]
                      for i, arg in enumerate(args) if arg == "--label"}
            env = [arg[6:] for arg in args if arg.startswith("--env=")]
            readonly = ",readonly," in args[args.index("--mount") + 1]
            self.value = {
                "Id": CID, "Name": "/" + args[args.index("--name") + 1], "Image": IMAGE,
                "Config": {"Image": IMAGE, "User": "65532:65532", "WorkingDir": "/workspace",
                           "Entrypoint": ["/usr/bin/timeout"], "Cmd": command,
                           "Labels": labels, "Env": env},
                "Path": "/usr/bin/timeout", "Args": command,
                "HostConfig": {
                    "Runtime": "runsc", "ReadonlyRootfs": True, "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges"], "NetworkMode": "none", "IpcMode": "none",
                    "Memory": 268435456, "MemorySwap": 268435456,
                    "NanoCpus": 1000000000, "PidsLimit": 64,
                    "RestartPolicy": {"Name": "no"}, "LogConfig": {"Type": "none"},
                    "Tmpfs": {"/tmp": "rw,nosuid,nodev,size=33554432,mode=1777"},
                    "Mounts": [{"Type": "bind", "Source": str(self.root),
                                "Target": "/workspace", **({"ReadOnly": True} if readonly else {}),
                                "BindOptions": {"Propagation": "rprivate", "NonRecursive": True}}],
                },
                "Mounts": [{"Type": "bind", "Source": str(self.root),
                            "Destination": "/workspace", "RW": not readonly,
                            "Propagation": "rprivate"}],
                "State": {"Status": "created", "ExitCode": 0, "Running": False,
                          "Pid": 0, "StartedAt": "0001-01-01T00:00:00Z"},
                "NetworkSettings": {"Networks": {"none": {}}},
            }
            if self.fail_creation_reply:
                return Reply(1, "", "reply lost")
            return Reply(0, CID)
        if args[:2] == ("container", "inspect"):
            if self.value is None:
                return Reply(1, "", "No such container: test")
            value = copy.deepcopy(self.value)
            if self.forge_mount:
                value["Mounts"][0]["RW"] = True
            if self.declared_readonly != "omitted":
                value["HostConfig"]["Mounts"][0]["ReadOnly"] = self.declared_readonly
            return Reply(0, json.dumps([value]))
        if args[0] == "start":
            assert args == ("start", "--attach", CID)
            self.value["State"]["Status"] = "running"
            self.started.set()
            if self.on_started is not None:
                await self.on_started()
            if self.block_started is not None:
                await self.block_started.wait()
            command = self.value["Config"]["Cmd"]
            script = command[command.index("-c") + 1]
            options = command[-1]
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-c", script, options, cwd=self.root,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "GIT_CEILING_DIRECTORIES": str(self.root.parent),
                     "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                     "GIT_OPTIONAL_LOCKS": "0"},
            )
            stdout, stderr = await process.communicate()
            self.value["State"] = {"Status": "exited", "ExitCode": process.returncode}
            return Reply(process.returncode, stdout.decode(), stderr.decode())
        if args[0] == "stop":
            self.value["State"]["Status"] = "exited"
            return Reply(0, "")
        if args[0] == "rm":
            assert self.value["State"]["Status"] in {"created", "exited", "dead"}
            self.value = None
            return Reply(0, CID)
        raise AssertionError(args)


@asynccontextmanager
async def adapter_world(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    info = root.stat()
    handle = EnvironmentHandle(owner_id="owner", project_id=PROJECT, environment_id="dev-project",
                               generation=1, state="ready")
    record = EnvironmentRecord(handle, IMAGE, root, info.st_dev, info.st_ino)
    decision = EnvironmentDecision(
        kind="development", target_key="target-development", mode="development",
        selection_source="project", project_id=PROJECT, reason="authorized test project",
        identity={"project_owner": "owner", "environment_id": "dev-project", "generation": 1},
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: metadata.create_all(
            sync, tables=[development_environments],
        ))
        await conn.execute(insert(development_environments).values(
            environment_id=handle.environment_id, project_id=PROJECT, owner_id="owner",
            generation=1,
            revision=1, record=_environment_json(record), created_at=1.0, updated_at=1.0,
        ))

    class Store:
        async def work_read(self, operation):
            async with engine.connect() as conn:
                return await operation(conn)

    store = Store()
    checks = []
    state = {"allowed": True, "decision": decision}

    async def check():
        checks.append("grant")
        if not state["allowed"]:
            raise ServiceError("permission_denied", 403)

    class Resolver:
        async def validate_decision(self, conn, actor, frozen):
            if frozen != state["decision"]:
                raise ServiceError("environment_binding_changed")

    class Records:
        async def current_environment(self, conn, current):
            from sqlalchemy import select
            raw = await conn.scalar(select(development_environments.c.record).where(
                development_environments.c.environment_id == current.environment_id,
            ))
            result = _environment_record(raw)
            if result.environment != current:
                raise ServiceError("environment_binding_changed")
            return result

    holds = []

    class Locks:
        @asynccontextmanager
        async def hold(self, owner, project):
            holds.append((owner, project))
            yield

    async def authorize(current, action):
        assert current == handle and action == "inspect"
        await check()

    def mount(spec):
        assert spec.mount.path == root
        current = root.stat()
        assert (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino)

    runner = LocalReadRunner(root)
    backend = SimpleNamespace(locks=Locks(), runner=runner, authorizer=authorize, mount_check=mount)
    development = SimpleNamespace(environments=backend, repositories=Records())
    files = FilePort(root)

    class Sandbox:
        async def project(self, actor, project_id, *, write=False):
            assert project_id == PROJECT
            await check()
            return {"project_id": project_id}

        async def read_file(self, actor, project_id, **kwargs):
            return await files.read(project_id, **kwargs)

        async def directory(self, actor, project_id, **kwargs):
            kwargs.pop("limit", None)
            return await files.entries(project_id, **kwargs)

    application = SimpleNamespace(
        environments=Resolver(), development=development, sandbox=Sandbox(),
    )
    execution = SimpleNamespace(store=store, application=application)
    adapter = DevelopmentGitSnapshotAdapter(execution)
    actor = PrincipalContext("owner", 1, (Membership(workspace_id="workspace"),))
    try:
        yield SimpleNamespace(adapter=adapter, root=root, runner=runner, record=record,
                              decision=decision, actor=actor, check=check, state=state,
                              engine=engine, checks=checks, holds=holds)
    finally:
        await engine.dispose()


async def git_output(root, *arguments):
    process = await asyncio.create_subprocess_exec(
        "git", *arguments, cwd=root, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    return stdout.decode().strip()


@pytest.mark.asyncio
async def test_empty_project_initializes_local_git_and_one_real_baseline(tmp_path):
    async with adapter_world(tmp_path) as world:
        management = world.root / ".krim"
        management.mkdir()
        (management / "host.json").write_text("host metadata", encoding="utf-8")
        assert await world.adapter.initialize_git(
            world.actor, PROJECT, world.decision, world.check,
        ) is True
        head = await git_output(world.root, "rev-parse", "--verify", "HEAD")
        assert len(head) == 40
        assert await git_output(world.root, "config", "--local", "user.name") == "Krim Agent"
        assert await git_output(world.root, "rev-list", "--count", "HEAD") == "1"
        assert await git_output(world.root, "status", "--porcelain") == ""
        assert await world.adapter.initialize_git(
            world.actor, PROJECT, world.decision, world.check,
        ) is False
        assert await git_output(world.root, "rev-parse", "HEAD") == head
        raw = await world.adapter.snapshot(
            world.actor, PROJECT, world.decision, world.check, source="git_head",
        )
        assert raw["head"] == head and raw["manifest"] == []


def initialization_unit(world):
    return _ReadUnit(
        RuntimeSpec(world.record), "krim-git-init-" + fingerprint({
            "project": PROJECT, "environment": world.decision.environment_revision,
        })[:32], "git_head", None, initialize=True,
    )


async def test_initialization_recovers_verified_never_started_unit_under_project_lock(tmp_path):
    async with adapter_world(tmp_path) as world:
        await world.runner.run(initialization_unit(world).create_args())
        assert await world.adapter.initialize_git(
            world.actor, PROJECT, world.decision, world.check,
        ) is True
        assert world.runner.value is None
        assert sum(call[0] == "start" for call in world.runner.calls) == 1
        assert sum(call[0] == "rm" for call in world.runner.calls) == 2
        assert await git_output(world.root, "rev-list", "--count", "HEAD") == "1"


@pytest.mark.parametrize("change", [
    {"Status": "running"}, {"Running": True}, {"Pid": 123},
    {"StartedAt": "2026-12-07T02:36:38Z"}, {"Pid": False},
])
async def test_initialization_never_reclaims_started_or_uncertain_unit(tmp_path, change):
    async with adapter_world(tmp_path) as world:
        unit = initialization_unit(world)
        await world.runner.run(unit.create_args())
        world.runner.value["State"].update(change)
        with pytest.raises(ServiceError, match="workspace_busy"):
            await world.adapter.initialize_git(
                world.actor, PROJECT, world.decision, world.check,
            )
        with pytest.raises(ServiceError, match="workspace_busy"):
            await _cleanup(world.runner, unit, unstarted_only=True)
        assert not any(call[0] in {"start", "stop", "rm"} for call in world.runner.calls)


@pytest.mark.parametrize("value", [True, None, 0, "false"])
async def test_initialization_rejects_nonmatching_or_nonboolean_mount_flag(tmp_path, value):
    async with adapter_world(tmp_path) as world:
        world.runner.declared_readonly = value
        with pytest.raises(ServiceError, match="environment_binding_changed"):
            await world.adapter.initialize_git(
                world.actor, PROJECT, world.decision, world.check,
            )
        assert not any(call[0] in {"start", "rm"} for call in world.runner.calls)


async def test_three_members_initialize_one_git_baseline_with_real_project_lock(tmp_path):
    async with adapter_world(tmp_path) as world:
        locks = tmp_path / "private-locks"
        locks.mkdir(mode=0o700)
        world.adapter.application.development.environments.locks = ProjectLocks(locks)
        initialized = await asyncio.gather(*(
            world.adapter.initialize_git(world.actor, PROJECT, world.decision, world.check)
            for _member in range(3)
        ))
        assert initialized.count(True) == 1
        assert initialized.count(False) == 2
        assert await git_output(world.root, "rev-list", "--count", "HEAD") == "1"
        assert world.runner.value is None


async def test_initialization_lost_create_reply_reports_not_started_and_cleans(tmp_path):
    async with adapter_world(tmp_path) as world:
        world.runner.fail_creation_reply = True
        with pytest.raises(ServiceError, match="workspace_initialization_failed"):
            await world.adapter.initialize_git(
                world.actor, PROJECT, world.decision, world.check,
            )
        assert world.runner.value is None
        assert not any(call[0] == "start" for call in world.runner.calls)
        assert not (world.root / ".git").exists()


@pytest.mark.asyncio
async def test_git_initialization_preserves_existing_files_and_index(tmp_path):
    async with adapter_world(tmp_path) as world:
        (world.root / "user.txt").write_text("uncommitted user work", encoding="utf-8")
        assert await world.adapter.initialize_git(
            world.actor, PROJECT, world.decision, world.check,
        ) is False
        assert not (world.root / ".git").exists()
        assert (world.root / "user.txt").read_text() == "uncommitted user work"
        repository(world.root)
        before = await git_output(world.root, "status", "--porcelain")
        head = await git_output(world.root, "rev-parse", "HEAD")
        assert await world.adapter.initialize_git(
            world.actor, PROJECT, world.decision, world.check,
        ) is False
        assert await git_output(world.root, "status", "--porcelain") == before
        assert await git_output(world.root, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("revoke_on", [1, 2, 3])
async def test_git_initialization_rechecks_write_access_before_start_and_result(
    tmp_path, monkeypatch, revoke_on,
):
    async with adapter_world(tmp_path) as world:
        sandbox = world.adapter.application.sandbox
        original = sandbox.project
        checks = 0

        async def project(actor, project_id, *, write=False):
            nonlocal checks
            if write:
                checks += 1
                if checks >= revoke_on:
                    raise ServiceError("project_readonly", 403)
            return await original(actor, project_id, write=write)

        monkeypatch.setattr(sandbox, "project", project)
        if revoke_on == 1:
            assert await world.adapter.initialize_git(
                world.actor, PROJECT, world.decision, world.check,
            ) is False
        else:
            with pytest.raises(ServiceError, match="project_readonly"):
                await world.adapter.initialize_git(
                    world.actor, PROJECT, world.decision, world.check,
                )
        assert world.runner.value is None
        assert sum(call[0] == "start" for call in world.runner.calls) == int(revoke_on == 3)
        assert (world.root / ".git").exists() == (revoke_on == 3)


@pytest.mark.asyncio
async def test_adapter_runs_fixed_worker_for_git_head_over_400_files(tmp_path):
    async with adapter_world(tmp_path) as world:
        head = repository(world.root, 451)
        (world.root / "file-0000.txt").write_bytes(b"user dirty\n")
        raw = await world.adapter.snapshot(world.actor, PROJECT, world.decision, world.check,
                                           source="git_head")
        assert raw["head"] == head and len(raw["manifest"]) == 452
        assert world.runner.value is None
        assert world.holds == [("owner", PROJECT)]
        assert sum(call[0] == "start" for call in world.runner.calls) == 1
        assert sum(call[0] == "rm" for call in world.runner.calls) == 1
        assert len(world.checks) >= 10
        (world.root / "file-0000.txt").write_bytes(b"different user dirty\n")
        repeated = await world.adapter.snapshot(world.actor, PROJECT, world.decision, world.check,
                                                source="git_head", expected_head=head)
        assert repeated["manifest"] == raw["manifest"]


@pytest.mark.asyncio
async def test_adapter_explicit_working_tree_and_exact_non_git_probe(tmp_path):
    async with adapter_world(tmp_path) as world:
        assert await world.adapter.snapshot(world.actor, PROJECT, world.decision, world.check,
                                             source="git_head") is None
        head = repository(world.root)
        (world.root / "dirty.txt").write_bytes(b"dirty")
        raw = await world.adapter.snapshot(world.actor, PROJECT, world.decision, world.check,
                                           source="working_tree", expected_head=head)
        assert "dirty.txt" in {entry["path"] for entry in raw["manifest"]}
        assert world.runner.value is None


@pytest.mark.asyncio
async def test_adapter_revocation_after_worker_never_returns_snapshot_and_still_cleans(tmp_path):
    async with adapter_world(tmp_path) as world:
        repository(world.root)

        async def revoke():
            world.state["allowed"] = False

        world.runner.on_started = revoke
        with pytest.raises(ServiceError, match="permission_denied"):
            await world.adapter.snapshot(world.actor, PROJECT, world.decision, world.check,
                                         source="git_head")
        assert world.runner.value is None
        assert sum(call[0] == "start" for call in world.runner.calls) == 1


@pytest.mark.asyncio
async def test_creation_reply_loss_cleans_verified_unit_without_start_or_retry(tmp_path):
    async with adapter_world(tmp_path) as world:
        repository(world.root)
        world.runner.fail_creation_reply = True
        with pytest.raises(ServiceError, match="execution_unknown"):
            await world.adapter.snapshot(world.actor, PROJECT, world.decision, world.check,
                                         source="git_head")
        assert world.runner.value is None
        assert not any(call[0] == "start" for call in world.runner.calls)
        assert sum(call[0] == "create" for call in world.runner.calls) == 1


@pytest.mark.asyncio
async def test_cancellation_joins_one_started_worker_and_cleanup(tmp_path):
    async with adapter_world(tmp_path) as world:
        repository(world.root)
        world.runner.block_started = asyncio.Event()
        task = asyncio.create_task(world.adapter.snapshot(
            world.actor, PROJECT, world.decision, world.check, source="git_head",
        ))
        await world.runner.started.wait()
        task.cancel()
        assert not task.done()
        world.runner.block_started.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert world.runner.value is None
        assert sum(call[0] == "start" for call in world.runner.calls) == 1
        assert sum(call[0] == "rm" for call in world.runner.calls) == 1


@pytest.mark.asyncio
async def test_container_mount_drift_is_refused_not_reused(tmp_path):
    async with adapter_world(tmp_path) as world:
        repository(world.root)
        world.runner.forge_mount = True
        with pytest.raises(ServiceError, match="execution_unknown"):
            await world.adapter.snapshot(world.actor, PROJECT, world.decision, world.check,
                                         source="git_head")
        assert not any(call[0] == "start" for call in world.runner.calls)
        assert not any(call[0] == "rm" for call in world.runner.calls)


def test_snapshot_unit_uses_readonly_mount_fixed_script_no_shell_and_no_network(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    info = root.stat()
    handle = EnvironmentHandle(owner_id="owner", project_id=PROJECT, environment_id="dev-project",
                               generation=1, state="ready")
    record = EnvironmentRecord(handle, IMAGE, root, info.st_dev, info.st_ino)
    unit = _ReadUnit(RuntimeSpec(record), "unit", "git_head", None)
    args = unit.create_args()
    assert "--network=none" in args and "--pull=never" in args
    assert any("target=/workspace,readonly" in item for item in args)
    assert "/bin/sh" not in args and "/bin/bash" not in args
    assert _FIXED_COMMAND in args
    assert len(_FIXED_COMMAND.encode()) < 8192
    changed = replace(record, environment=handle.model_copy(update={"generation": 2}))
    assert _ReadUnit(RuntimeSpec(changed), "unit", "git_head", None).digest != unit.digest


@pytest.mark.asyncio
async def test_adapter_assign_returns_git_head_baseline_without_directory_walk(tmp_path):
    async with adapter_world(tmp_path) as world:
        head = repository(world.root, 451)
        assignment, baseline = await world.adapter.assign(
            actor=world.actor, project_id=PROJECT, environment=world.decision,
            check=world.check, agent_id="peer", input_version=3,
        )
        assert baseline.baseline_source == "git_head" and baseline.head == head
        assert len(baseline.manifest) == 452 and baseline.truncated is False
        assert assignment.baseline_fingerprint == baseline.fingerprint
        assert assignment.baseline_source == "git_head"
        assert not (world.root / assignment.directory).exists()


@pytest.mark.asyncio
async def test_adapter_assign_non_git_keeps_bounded_fallback(tmp_path):
    async with adapter_world(tmp_path) as world:
        (world.root / "value.txt").write_bytes(b"source")
        assignment, baseline = await world.adapter.assign(
            actor=world.actor, project_id=PROJECT, environment=world.decision,
            check=world.check, agent_id="peer", input_version=1,
        )
        assert assignment.baseline_source == baseline.baseline_source == "non_git"
        assert [entry.path for entry in baseline.manifest] == ["value.txt"]
        assert baseline.head is None and baseline.truncated is False


@pytest.mark.asyncio
async def test_environment_generation_change_after_read_is_rejected_and_cleaned(tmp_path):
    async with adapter_world(tmp_path) as world:
        repository(world.root)

        async def change_generation():
            changed = replace(world.record, environment=world.record.environment.model_copy(
                update={"generation": 2},
            ))
            async with world.engine.begin() as conn:
                await conn.execute(update(development_environments).values(
                    generation=2, record=_environment_json(changed),
                ))

        world.runner.on_started = change_generation
        with pytest.raises(ServiceError, match="environment_binding_changed"):
            await world.adapter.snapshot(world.actor, PROJECT, world.decision, world.check,
                                         source="git_head")
        assert world.runner.value is None
        assert sum(call[0] == "start" for call in world.runner.calls) == 1
