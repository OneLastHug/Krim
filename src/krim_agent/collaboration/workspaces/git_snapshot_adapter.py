"""Pre-Run, read-only Git snapshots on the registered development worker.

Only fixed Python runs in a short-lived runsc container. This reuses the
existing backend's project lock, live environment authorizer, mount verifier
and Docker runner; neither model paths nor a shell are accepted. The project
bind is read-only, networking is disabled, and no credentials are mounted.

This is a read adapter, not another operation ledger. Every invocation creates
its own named read unit and always joins cleanup, including cancellation.
Uncertain creation/start/cleanup never causes a second start of that unit.
"""
from __future__ import annotations

import asyncio
import base64
import re
import uuid
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from sqlalchemy import select

from krim_agent.collaboration.execution.workspace import PeerBaselineReader
from krim_agent.contracts import ServiceError, encoded, fingerprint, parse_json
from krim_agent.dev_environment import docker
from krim_agent.dev_environment.model import RuntimeSpec
from krim_agent.development.contracts import EnvironmentHandle
from krim_agent.execution_environments.contracts import EnvironmentDecision
from krim_agent.security import PrincipalContext
from krim_agent.storage.development_models import development_environments
from krim_agent.subagents.workspace import (
    WorkspaceAssignment,
    WorkspaceBaseline,
    WorkspaceIsolation,
    baseline_from_git_snapshot,
    workspace_directory,
)
from krim_agent.subagents.workspace_snapshot import GIT_SNAPSHOT_SCRIPT

_MAX_FILES = 8192
_MAX_REPLY = 2 * 1024 * 1024
_UNIT_SECONDS = 40
_LABEL = "io.krim.workspace-snapshot."
_CID = re.compile(r"^[0-9a-f]{64}$")

# StringIO is bounded by the file count and canonical path length in the fixed
# inner script. A final explicit byte bound matches the host parser. The worker
# never searches upward from an arbitrary directory: absence of the project's
# own .git is a non-Git project, not authority to borrow a parent's repository.
_WORKER = (
    "import contextlib,io,json,os,sys\n"
    "if not os.path.lexists('.git'):\n"
    " print(json.dumps({'format':'workspace-git-snapshot/1','is_git':False}))\n"
    "else:\n"
    " output=io.StringIO()\n"
    " with contextlib.redirect_stdout(output):\n"
    "  exec(compile(" + repr(GIT_SNAPSHOT_SCRIPT) + ",'<git-snapshot>','exec'))\n"
    " raw=output.getvalue()\n"
    " if len(raw.encode('utf-8'))>2097152: raise ValueError('snapshot output bound')\n"
    " value=json.loads(raw)\n"
    " value.update(format='workspace-git-snapshot/1',is_git=True)\n"
    " print(json.dumps(value,separators=(',',':')))\n"
)
_FIXED_COMMAND = (
    "import base64,zlib;exec(compile(zlib.decompress(base64.b85decode("
    + repr(base64.b85encode(zlib.compress(_WORKER.encode())).decode())
    + ")), '<workspace-snapshot-worker>', 'exec'))"
)


@dataclass(frozen=True)
class _ReadUnit:
    spec: RuntimeSpec
    name: str
    source: Literal["git_head", "working_tree"]
    expected_head: str | None

    @property
    def options(self) -> dict[str, Any]:
        return {
            "baseline_source": self.source, "expected_head": self.expected_head,
            "max_git_files": _MAX_FILES, "max_dirty_file_bytes": 1048576,
        }

    @property
    def digest(self) -> str:
        return fingerprint({
            "format": "workspace-git-snapshot-unit/1", "environment": self.spec.fingerprint,
            "options": self.options, "worker": _FIXED_COMMAND,
        })

    @property
    def labels(self) -> dict[str, str]:
        handle = self.spec.handle
        return {
            _LABEL + "kind": "read-only", _LABEL + "binding": self.digest,
            _LABEL + "owner": handle.owner_id, _LABEL + "project": handle.project_id,
            _LABEL + "environment": handle.environment_id,
            _LABEL + "generation": str(handle.generation),
        }

    @property
    def command(self) -> tuple[str, ...]:
        return (
            "--foreground", "--signal=KILL", str(_UNIT_SECONDS),
            "/usr/bin/python3", "-I", "-c", _FIXED_COMMAND, encoded(self.options),
        )

    def create_args(self) -> tuple[str, ...]:
        args = [
            "create", "--name", self.name, "--pull=never", "--runtime=runsc",
            "--user=65532:65532", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--read-only", "--network=none", "--restart=no", "--log-driver=none",
            "--memory=268435456", "--memory-swap=268435456", "--cpus=1", "--pids-limit=64",
            "--ipc=none", "--init=false", "--no-healthcheck", "--workdir=/workspace",
            "--env=HOME=/nonexistent", "--env=LC_ALL=C", "--env=GIT_CONFIG_NOSYSTEM=1",
            "--env=GIT_CONFIG_GLOBAL=/dev/null", "--env=GIT_OPTIONAL_LOCKS=0",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=33554432,mode=1777",
            "--mount", (f"type=bind,source={self.spec.mount.path},target=/workspace,readonly,"
                        "bind-propagation=rprivate,bind-recursive=disabled"),
            "--entrypoint=/usr/bin/timeout",
        ]
        for key, value in self.labels.items():
            args += ["--label", key + "=" + value]
        return tuple([*args, self.spec.image_id, *self.command])

    def verify(self, value: Any, *, cid: str | None = None) -> str:
        """Check the exact read unit before start, result acceptance or cleanup."""
        try:
            config, host = value["Config"], value["HostConfig"]
            identifier = value["Id"]
            if (not isinstance(identifier, str) or _CID.fullmatch(identifier) is None
                    or cid is not None and identifier != cid
                    or value["Name"] != "/" + self.name
                    or value["Image"] != self.spec.image_id
                    or config["Image"] != self.spec.image_id
                    or config["User"] != "65532:65532" or config["WorkingDir"] != "/workspace"
                    or config.get("Entrypoint") != ["/usr/bin/timeout"]
                    or config.get("Cmd") != list(self.command)
                    or value["Path"] != "/usr/bin/timeout" or value["Args"] != list(self.command)
                    or any(config.get("Labels", {}).get(k) != v for k, v in self.labels.items())
                    or config.get("Volumes") or config.get("Tty") or config.get("OpenStdin")
                    or config.get("Healthcheck") not in (None, {"Test": ["NONE"]})
                    or host.get("Runtime") != "runsc" or host.get("ReadonlyRootfs") is not True
                    or host.get("Privileged") or host.get("CapAdd")
                    or set(host.get("CapDrop") or ()) != {"ALL"}
                    or set(host.get("SecurityOpt") or ()) != {"no-new-privileges"}
                    or host.get("NetworkMode") != "none" or host.get("PidMode")
                    or host.get("UTSMode") or host.get("UsernsMode")
                    or host.get("CgroupnsMode") == "host"
                    or host.get("Devices") or host.get("DeviceRequests")
                    or host.get("DeviceCgroupRules") or host.get("Binds")
                    or host.get("VolumesFrom") or host.get("Links")
                    or host.get("PublishAllPorts") or host.get("PortBindings")
                    or host.get("ExtraHosts") or host.get("Dns") or host.get("DnsSearch")
                    or host.get("DnsOptions") or host.get("Sysctls") or host.get("Init")
                    or host.get("OomKillDisable") or host.get("IpcMode") != "none"
                    or host.get("Memory") != 268435456 or host.get("MemorySwap") != 268435456
                    or host.get("NanoCpus") != 1000000000 or host.get("PidsLimit") != 64
                    or host.get("RestartPolicy", {}).get("Name") != "no"
                    or host.get("LogConfig", {}).get("Type") != "none"
                    or host.get("Tmpfs") != {
                        "/tmp": "rw,nosuid,nodev,size=33554432,mode=1777",
                    }):
                raise ValueError
            mounts = value["Mounts"]
            if not isinstance(mounts, list):
                raise ValueError
            seen: set[str] = set()
            for mount in mounts:
                destination = mount["Destination"]
                if destination in seen:
                    raise ValueError
                seen.add(destination)
                if destination == "/workspace":
                    if (mount.get("Type") != "bind"
                            or mount.get("Source") != str(self.spec.mount.path)
                            or mount.get("RW") is not False
                            or mount.get("Propagation") != "rprivate"):
                        raise ValueError
                elif destination != "/tmp" or mount.get("Type") != "tmpfs" \
                        or mount.get("RW") is not True:
                    raise ValueError
            if seen not in ({"/workspace"}, {"/workspace", "/tmp"}):
                raise ValueError
            declared, = host["Mounts"]
            if (declared["Type"] != "bind" or declared["Source"] != str(self.spec.mount.path)
                    or declared["Target"] != "/workspace" or declared.get("ReadOnly") is not True
                    or declared.get("BindOptions", {}).get("Propagation") != "rprivate"
                    or declared.get("BindOptions", {}).get("NonRecursive") is not True
                    or set(value["NetworkSettings"]["Networks"]) != {"none"}):
                raise ValueError
            env = dict(item.split("=", 1) for item in config.get("Env", []))
            if any(env.get(key) != expected for key, expected in {
                "HOME": "/nonexistent", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
            }.items()):
                raise ValueError
            state = value["State"]["Status"]
            if state not in {"created", "running", "exited", "dead"}:
                raise ValueError
            return str(state)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ServiceError("environment_binding_changed") from None


async def _inspect(runner: docker.Runner, unit: _ReadUnit) -> dict[str, Any] | None:
    reply = await runner.run(("container", "inspect", unit.name))
    if reply.code:
        if "No such container:" in reply.stderr or "No such object:" in reply.stderr:
            return None
        raise ServiceError("execution_unknown")
    try:
        values = parse_json(reply.stdout)
        if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
            raise ValueError
        unit.verify(values[0])
        return cast(dict[str, Any], values[0])
    except (ValueError, TypeError):
        raise ServiceError("environment_binding_changed") from None


async def _cleanup(runner: docker.Runner, unit: _ReadUnit) -> None:
    value = await _inspect(runner, unit)
    if value is None:
        return  # no unit to remove, not a claim that a write did/did not occur
    cid = str(value["Id"])
    if unit.verify(value, cid=cid) == "running":
        reply = await runner.run(("stop", "--time=1", cid))
        if reply.code:
            raise ServiceError("execution_unknown")
        value = await _inspect(runner, unit)
        if value is None or unit.verify(value, cid=cid) not in {"exited", "dead"}:
            raise ServiceError("execution_unknown")
    reply = await runner.run(("rm", "--force", cid))
    if reply.code or await _inspect(runner, unit) is not None:
        raise ServiceError("execution_unknown")


async def _joined(task: asyncio.Task[Any]) -> Any:
    """Do not release the launch lock until this task has actually settled."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except BaseException:
            break
    if cancelled:
        if not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    return task.result()


class DevelopmentGitSnapshotAdapter:
    """An assembly-owned adapter; ``check`` revalidates the delivery/grant live."""

    def __init__(self, execution: Any) -> None:
        self.execution = execution
        self.application = execution.application
        self.store = execution.store

    async def _bound(
        self, actor: PrincipalContext, project_id: str, environment: EnvironmentDecision,
        check: Callable[[], Awaitable[None]],
    ) -> RuntimeSpec:
        await check()
        resolver = self.application.environments
        development = self.application.development
        if (resolver is None or development is None or environment.kind != "development"
                or environment.unavailable is not None or environment.project_id != project_id
                or actor.principal_id != environment.identity.get("project_owner")):
            raise ServiceError("workspace_contract_required")

        async def read(conn: Any) -> Any:
            await resolver.validate_decision(conn, actor, environment)
            record = await conn.scalar(select(development_environments.c.record).where(
                development_environments.c.project_id == project_id,
                development_environments.c.owner_id == actor.principal_id,
            ))
            if not isinstance(record, dict) or not isinstance(record.get("environment"), dict):
                raise ServiceError("environment_not_prepared")
            handle = EnvironmentHandle.model_validate(record["environment"])
            if (handle.state != "ready"
                    or handle.environment_id != environment.identity.get("environment_id")
                    or handle.generation != environment.identity.get("generation")):
                raise ServiceError("environment_binding_changed")
            return await development.repositories.current_environment(conn, handle)

        record = await self.store.work_read(read)
        await check()
        spec = RuntimeSpec(record)
        if record.configuration_digest not in {None, spec.fingerprint}:
            raise ServiceError("environment_binding_changed")
        await development.environments.authorizer(record.environment, "inspect")
        development.environments.mount_check(spec)
        await check()
        return spec

    async def reader(
        self, *, actor: PrincipalContext, project_id: str, environment: EnvironmentDecision,
        check: Callable[[], Awaitable[None]],
    ) -> GitSnapshotReader:
        await self._bound(actor, project_id, environment, check)
        return GitSnapshotReader(self, actor, project_id, environment, check)

    async def snapshot(
        self, actor: PrincipalContext, project_id: str, environment: EnvironmentDecision,
        check: Callable[[], Awaitable[None]], *, source: Literal["git_head", "working_tree"],
        expected_head: str | None = None,
    ) -> dict[str, Any] | None:
        initial = await self._bound(actor, project_id, environment, check)
        backend = self.application.development.environments
        runner = backend.runner
        async with backend.locks.hold(actor.principal_id, project_id):
            current = await self._bound(actor, project_id, environment, check)
            if current != initial:
                raise ServiceError("environment_binding_changed")
            unit = _ReadUnit(
                current, "krim-git-snapshot-" + uuid.uuid4().hex, source, expected_head,
            )
            primary: BaseException | None = None
            result: dict[str, Any] | None = None
            try:
                await docker.check_image(runner, current)
                if await self._bound(actor, project_id, environment, check) != initial:
                    raise ServiceError("environment_binding_changed")
                creation = asyncio.create_task(runner.run(unit.create_args()))
                created = await _joined(creation)
                cid = created.stdout.strip()
                if created.code or _CID.fullmatch(cid) is None:
                    raise ServiceError("execution_unknown")
                before = await _inspect(runner, unit)
                if before is None or unit.verify(before, cid=cid) != "created":
                    raise ServiceError("execution_unknown")
                if await self._bound(actor, project_id, environment, check) != initial:
                    raise ServiceError("environment_binding_changed")
                # Exactly one attach/start. No retry for an absent or uncertain
                # result. The timeout process is PID 1 and bounds all children.
                reply = await _joined(asyncio.create_task(runner.run(("start", "--attach", cid))))
                if await self._bound(actor, project_id, environment, check) != initial:
                    raise ServiceError("environment_binding_changed")
                after = await _inspect(runner, unit)
                if (after is None or unit.verify(after, cid=cid) != "exited"
                        or after["State"].get("ExitCode") != 0 or reply.code):
                    raise ServiceError("workspace_unavailable")
                if len(reply.stdout.encode("utf-8")) > _MAX_REPLY:
                    raise ServiceError("artifact_limit")
                raw = parse_json(reply.stdout)
                if (not isinstance(raw, dict) or raw.get("format") != "workspace-git-snapshot/1"
                        or type(raw.get("is_git")) is not bool):
                    raise ServiceError("invalid_output")
                if raw["is_git"]:
                    # Existing domain validation is reused before exposing any
                    # manifest to baseline capture. No advertised hash is trusted.
                    baseline_from_git_snapshot(
                        raw, mode="isolated_write", project_id=project_id, input_version=1,
                        baseline_source=source,
                    )
                    manifest = raw.get("manifest")
                    if not isinstance(manifest, list) or len(manifest) > _MAX_FILES:
                        raise ServiceError("artifact_limit")
                    result = raw
                elif set(raw) != {"format", "is_git"}:
                    raise ServiceError("invalid_output")
            except BaseException as error:
                primary = error
            try:
                await _joined(asyncio.create_task(_cleanup(runner, unit)))
            except BaseException:
                # A cleanup failure must not be reported as a usable snapshot.
                raise ServiceError("execution_unknown") from None
            if primary is not None:
                raise primary
            if await self._bound(actor, project_id, environment, check) != initial:
                raise ServiceError("environment_binding_changed")
            return result

    async def assign(
        self, *, actor: PrincipalContext, project_id: str, environment: EnvironmentDecision,
        check: Callable[[], Awaitable[None]], agent_id: str, input_version: int,
        baseline_source: Literal["git_head", "working_tree"] = "git_head",
    ) -> tuple[WorkspaceAssignment, WorkspaceBaseline]:
        reader = await self.reader(actor=actor, project_id=project_id,
                                   environment=environment, check=check)
        raw = await self.snapshot(actor, project_id, environment, check, source=baseline_source)
        if raw is None:
            if baseline_source == "working_tree":
                raise ServiceError("workspace_contract_required")
            # The same worker established absence of this project's own Git
            # metadata. Non-Git fallback remains bounded and rechecks each I/O.
            return await WorkspaceIsolation(reader).assign(
                "isolated_write", source_project_id=project_id, agent_id=agent_id,
                input_version=input_version, baseline_source="non_git",
            )
        baseline = baseline_from_git_snapshot(
            raw, mode="isolated_write", project_id=project_id, input_version=input_version,
            baseline_source=baseline_source,
        )
        assignment = WorkspaceAssignment(
            mode="isolated_write", agent_id=agent_id, source_project_id=project_id,
            workspace_project_id=project_id, directory=workspace_directory(agent_id),
            baseline_fingerprint=baseline.fingerprint, input_version=input_version,
            baseline_source=baseline_source,
        )
        await check()
        return assignment, baseline


class GitSnapshotReader(PeerBaselineReader):
    def __init__(
        self, adapter: DevelopmentGitSnapshotAdapter, actor: PrincipalContext, project_id: str,
        environment: EnvironmentDecision, check: Callable[[], Awaitable[None]],
    ) -> None:
        async def bound_check() -> None:
            await adapter._bound(actor, project_id, environment, check)

        super().__init__(
            adapter.application.sandbox, actor, project_id=project_id, check=bound_check,
        )
        self.adapter, self.actor, self.environment = adapter, actor, environment
        self.delivery_check = check

    async def git_snapshot(self, project_id: str, *, baseline_source: str) -> dict[str, Any]:
        if project_id != self.project_id or baseline_source not in {"git_head", "working_tree"}:
            raise ServiceError("permission_denied", 403)
        raw = await self.adapter.snapshot(
            self.actor, project_id, self.environment, self.delivery_check,
            source=cast(Literal["git_head", "working_tree"], baseline_source),
        )
        if raw is None:
            raise ServiceError("workspace_contract_required")
        return raw

    async def git_head(self, project_id: str) -> str | None:
        if project_id != self.project_id:
            raise ServiceError("permission_denied", 403)
        raw = await self.adapter.snapshot(
            self.actor, project_id, self.environment, self.delivery_check, source="git_head",
        )
        return None if raw is None else str(raw["head"])
