"""Host-owned background agents, durable mailboxes and root coordination.

Model requests identify goals and members. Authority always comes from the live
RunService producer, persisted session ownership and the current project scope.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast
from weakref import WeakValueDictionary

from ai import events
from ai import messages as sdk
from pydantic import JsonValue, ValidationError
from sqlalchemy import func, select

from krim_agent.agent_sdk.model import host_messages
from krim_agent.contracts import Message, RunRequest, ServiceError, encoded, fingerprint
from krim_agent.storage.subagent_models import (
    subagent_activations,
    subagent_child_runs,
    subagent_members,
    subagent_tasks,
    subagent_trees,
)
from krim_agent.tools.core import Invocation

from .budgets import RequestBudgets
from .configuration import (
    SubagentProfileConfiguration,
    SubagentsConfiguration,
    resolve_worker_profile,
)
from .context import fork_context, fresh_context
from .errors import SubagentError
from .mailbox import MailboxWakeups
from .providers.base import (
    ProviderRegistration,
    ProviderRegistry,
    ProviderUnavailable,
    UnsupportedCapability,
)
from .scheduling import RequestLimiter
from .storage import SubagentStore
from .tool_models import ControlAgent, ListAgents, SendAgentMessage, SpawnAgent, WaitAgent
from .types import (
    ACTIVE_TASK_STATUS,
    AcceptSpawn,
    CommitInput,
    ReserveAgent,
    SendMessage,
    SettleResult,
    StartTask,
    TreeScope,
)

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Caller:
    member: dict[str, Any]
    tree: dict[str, Any]
    scope: Any


class SubagentService:
    def __init__(
        self,
        store: Any,
        configuration: SubagentsConfiguration,
        *,
        session_tools: Any = None,
    ) -> None:
        self.store = store
        self.repository = SubagentStore(store)
        self.budgets = RequestBudgets(store)
        self.configuration = configuration
        self.session_tools = session_tools
        self.runtime: Any = None
        self.application: Any = None
        self.providers = ProviderRegistry()
        self.requests = RequestLimiter(configuration.max_model_requests)
        self.processes = RequestLimiter(configuration.max_tool_processes)
        self.wakeups = MailboxWakeups()
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._residency_gate = asyncio.Lock()
        self._delivery_gate = asyncio.Lock()
        self._registrations: dict[tuple[str, str], ProviderRegistration] = {}
        self._profiles: dict[str, SubagentProfileConfiguration] = {}
        self._activations: dict[str, ProviderRegistration] = {}
        self._launches: dict[str, asyncio.Task[Any]] = {}
        self._disposals: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._process_debts: dict[tuple[str, str], Any] = {}
        self._orphan_process_debts: set[tuple[str, str]] = set()
        self._closed = False
        self._faulted = False
        self.event_sink: Any = None
        self.workspace: Any = None
        self.child_workspace_host: Any = None
        self.sandbox_service: Any = None
        self.authorize_session: Any = None

    def attach_runtime(self, runtime: Any, session_tools: Any) -> None:
        if self.runtime is not None and self.runtime is not runtime:
            raise ValueError("subagent runtime is already attached")
        self.runtime, self.session_tools = runtime, session_tools

    def register_profile(
        self,
        name: str,
        provider: Any,
        profile: SubagentProfileConfiguration,
        *,
        family: str = "target-http",
    ) -> None:
        route = "route-" + fingerprint({"profile": name, "family": family})[:32]
        registration = self.providers.register(
            route,
            provider,
            version=provider.version,
            capabilities=provider.capabilities,
        )
        self._registrations[name, family] = registration
        self._profiles[name] = profile.model_copy(deep=True)

    def _lock(self, tree_id: str) -> asyncio.Lock:
        lock = self._locks.get(tree_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[tree_id] = lock
        return lock

    def _health(self) -> None:
        if not self.store.healthy or self._faulted:
            raise ServiceError("storage_unavailable", 503)
        if self._closed:
            raise ServiceError("closed", 503)

    def _enabled(self) -> None:
        self._health()
        if not self.configuration.enabled:
            raise SubagentError(
                "subagent_capability",
                accepted=False,
                action="Delegation is disabled in the host configuration.",
            )

    async def member_for_run(self, run_id: str) -> dict[str, Any] | None:
        async def read(conn: Any) -> str | None:
            child = await conn.scalar(
                select(subagent_child_runs.c.agent_id).where(
                    subagent_child_runs.c.run_id == run_id,
                )
            )
            if child is not None:
                return str(child)
            root = await conn.scalar(
                select(subagent_members.c.id)
                .join(
                    subagent_trees,
                    subagent_members.c.tree_id == subagent_trees.c.id,
                )
                .where(subagent_trees.c.root_run_id == run_id, subagent_members.c.role == "root")
            )
            return str(root) if root is not None else None

        identity = await self.store.work_read(read)
        return await self.repository.get_agent(identity) if identity is not None else None

    async def _root_live(self, tree: dict[str, Any]) -> None:
        if tree["status"] != "open":
            raise SubagentError("subagent_tree_closed", accepted=False)
        root_id = tree.get("root_run_id")
        if root_id is None:
            raise ServiceError("facts_corrupt")
        root = await self.store.snapshot(root_id)
        if (root.run.status == "completed" and not root.run.stop_requested
                and tree.get("close_reason") == "host-followup"):
            return
        if root.run.stop_requested or root.run.status not in {"queued", "running", "awaiting"}:
            raise SubagentError(
                "subagent_tree_closed", accepted=False, action="The root task is no longer active."
            )

    async def _caller(self, invocation: Invocation) -> Caller:
        self._enabled()
        if self.runtime is None or self.session_tools is None:
            raise ServiceError("execution_error")
        scope = await self.session_tools.resolve(invocation)
        if self.runtime.caller_run() != invocation.run_id:
            raise ServiceError("permission_denied")
        member = await self.member_for_run(invocation.run_id)
        if member is None:
            host_scope = TreeScope(
                session_id=scope.session_id,
                turn_id=scope.turn_id,
                run_id=invocation.run_id,
                workspace_id=scope.workspace_id,
                owner_id=scope.actor.principal_id,
                project_id=scope.project_id,
                request_key="root:" + invocation.run_id,
            )
            async with self._lock("session:" + scope.session_id):

                async def latest(conn: Any) -> str | None:
                    project = (
                        subagent_trees.c.project_id == scope.project_id
                        if scope.project_id is not None
                        else subagent_trees.c.project_id.is_(None)
                    )
                    return await conn.scalar(
                        select(subagent_trees.c.id)
                        .where(
                            subagent_trees.c.session_id == scope.session_id,
                            project,
                        )
                        .order_by(subagent_trees.c.created_at.desc())
                        .limit(1)
                    )

                prior_id = await self.store.work_read(latest)
                rebound_root = False
                if prior_id is not None:
                    tree = await self.repository.tree(prior_id)
                    if tree["root_run_id"] != invocation.run_id:
                        tree = await self.repository.bind_root(
                            host_scope,
                            prior_id,
                            expected_input_version=tree["input_version"],
                        )
                        rebound_root = True
                else:
                    tree = await self.repository.ensure_tree(host_scope)
                snapshot = await self.store.snapshot(invocation.run_id)
                initial_spent = sum(event.kind == "model_start" for event in snapshot.events)
                tree_limit = self.configuration.max_requests_per_tree
                if rebound_root:
                    await self.budgets.reset_for_turn(
                        tree["tree_id"],
                        tree_limit,
                        initial_spent=initial_spent,
                    )
                else:
                    await self.budgets.ensure(
                        tree["tree_id"],
                        tree_limit,
                        initial_spent=initial_spent,
                    )

                async def root_member(conn: Any) -> str | None:
                    return await conn.scalar(
                        select(subagent_members.c.id).where(
                            subagent_members.c.tree_id == tree["tree_id"],
                            subagent_members.c.role == "root",
                        )
                    )

                root_member_id = await self.store.work_read(root_member)
                if root_member_id is None:
                    reservation = await self.repository.reserve_agent(
                        ReserveAgent(
                            tree_id=tree["tree_id"],
                            path="lead",
                            role="root",
                            provider="sdk_session",
                            profile="root",
                            provider_version=fingerprint(snapshot.target),
                            profile_version="root/1",
                            request_key="root:" + invocation.run_id,
                        )
                    )
                    root_member_id = reservation["agent"]["agent_id"]
                member = await self.repository.get_agent(root_member_id)
                activation = member.get("activation")
                if activation is not None and activation["status"] == "starting":
                    try:
                        await self.repository.transition_activation(
                            activation["activation_id"],
                            expected_status="starting",
                            status="resident",
                        )
                    except ServiceError as error:
                        if error.code != "revision_conflict":
                            raise
        tree = await self.repository.tree(member["tree_id"])
        if (
            tree["owner_id"] != scope.actor.principal_id
            or tree["session_id"] != scope.session_id
            or tree["workspace_id"] != scope.workspace_id
            or tree["project_id"] != scope.project_id
        ):
            raise ServiceError("permission_denied")
        scope.check()
        await self._root_live(tree)
        return Caller(member, tree, scope)

    async def _target(self, caller: Caller, target: str) -> dict[str, Any]:
        async def read(conn: Any) -> str | None:
            found = await conn.scalar(
                select(subagent_members.c.id).where(
                    subagent_members.c.tree_id == caller.tree["tree_id"],
                    (subagent_members.c.id == target) | (subagent_members.c.path == target),
                )
            )
            return str(found) if found is not None else None

        identity = await self.store.work_read(read)
        if identity is None:
            raise ServiceError("not_found", 404)
        return await self.repository.get_agent(identity)

    def _profile(
        self,
        name: str | None,
        *,
        family: str = "target-http",
    ) -> tuple[str, SubagentProfileConfiguration, ProviderRegistration]:
        selected = name or self.configuration.default_profile or "default"
        try:
            profile = (
                resolve_worker_profile(self.configuration, None)
                if name is None
                else self._profiles[selected]
            )
            registered = self._registrations[selected, family]
            entry = self.providers.resolve(registered.name)
        except (KeyError, ProviderUnavailable):
            raise SubagentError(
                "provider_not_configured",
                accepted=False,
                action="Select a configured worker profile.",
            ) from None
        return selected, profile, entry

    # 工具名与风险映射同源tools/project_names.py：shell是command执行工具，
    # write/edit是改文件工具。目录按family descriptor实际工具名与profile.tools
    # 交集判断，不按workspace模式猜测能力。
    _SHELL_TOOLS = frozenset({"shell"})
    _EDIT_TOOLS = frozenset({"write", "edit"})

    def _profile_catalog(self, family: str) -> list[dict[str, Any]]:
        """当前family实际注册的worker能力目录；只发布配置与描述符事实。

        can_run_shell/can_edit_workspace按准入实现（composition.child_allows：
        shared_read_only仅放行只读工具）叠加descriptor工具名与profile.tools
        交集计算；process只执行宿主预配置的一次性命令，不等于任意shell，
        以can_execute_task单独表达。不发布endpoint、密钥、argv、宿主路径或
        其他family的profile；tools清单不发布（避免把shared_read_only下准入
        会拒绝的工具名误传为可用），布尔值已计入allowlist收窄。配置后续
        变更以重新注册结果为准。
        """
        entries: list[dict[str, Any]] = []
        for (name, registered), registration in sorted(self._registrations.items()):
            if registered != family:
                continue
            profile = self._profiles[name]
            descriptor_tools = registration.provider.descriptor.get("tools")
            names = {
                str(item.get("name"))
                for item in descriptor_tools
                if isinstance(descriptor_tools, list) and isinstance(item, dict)
            } if descriptor_tools is not None else set()
            effective = names & set(profile.tools) if profile.tools is not None else names
            writable = profile.workspace != "shared_read_only"
            entries.append(
                {
                    "name": name,
                    "provider": profile.provider,
                    "workspace": profile.workspace,
                    "can_run_shell": (
                        profile.provider == "sdk_session"
                        and writable
                        and bool(effective & self._SHELL_TOOLS)
                    ),
                    "can_edit_workspace": (
                        profile.workspace == "isolated_write"
                        and bool(effective & self._EDIT_TOOLS)
                    ),
                    "can_execute_task": profile.provider == "process",
                    "fork": registration.capabilities.fork,
                    "max_depth": profile.max_depth,
                }
            )
        return entries

    async def _caller_family(self, caller: Caller) -> str:
        root = await self.store.snapshot(caller.tree["root_run_id"])
        return str(root.request.target)

    @staticmethod
    def _restored_profile(task_input: Any) -> SubagentProfileConfiguration | None:
        """回执profile事实来自任务持久化的profile_snapshot，不读当前配置。

        配置变更不得让旧回执声称新权限；快照缺失或无法按当前模型解析时
        省略workspace字段，不虚构。
        """
        if not isinstance(task_input, dict):
            return None
        snapshot_profile = task_input.get("profile_snapshot")
        if not isinstance(snapshot_profile, dict):
            return None
        try:
            return SubagentProfileConfiguration.model_validate(snapshot_profile)
        except ValidationError:
            return None

    @staticmethod
    def _receipt_notice(profile: SubagentProfileConfiguration) -> dict[str, str]:
        if profile.workspace != "shared_read_only":
            return {}
        return {
            "notice": (
                "This worker uses workspace=shared_read_only: it cannot run shell "
                "commands or tests, and write tool calls are denied. If tests or "
                "file changes are needed, check the list_agents profiles catalog "
                "and spawn a helper whose profile entry reports can_run_shell; "
                "the helper writes only to its isolated workspace copy, never "
                "the main project."
            )
        }

    @staticmethod
    def _capability_note(profile: SubagentProfileConfiguration, name: str) -> str:
        """新worker输入前的宿主能力说明；不改变task文本语义，只前置事实。"""
        if profile.workspace != "shared_read_only":
            return ""
        return (
            "[host capability notice] profile=" + name
            + " workspace=shared_read_only: shell commands, tests and file writes "
            "are not permitted here; those tool calls are denied. Do not retry "
            "denied tools or invent substitutes such as fabricated status tools. "
            "If this task needs tests or file changes, stop and report back to "
            "your parent agent so it can pick, from the list_agents profiles "
            "catalog, an isolated_write profile whose entry reports can_run_shell; "
            "that helper works only in its isolated workspace copy, never the "
            "main project."
        )

    async def _depth_limit(self, member: dict[str, Any]) -> int:
        if member["role"] == "root":
            return self.configuration.max_depth
        task_id = member.get("current_task_id")
        if task_id is None:
            return member["depth"]
        task = await self.repository.task(task_id)
        value = task["input"].get("depth_limit", member["depth"])
        return min(self.configuration.max_depth, value) if type(value) is int else member["depth"]

    async def _fork_source(self, run_id: str) -> list[Message]:
        snapshot = await self.store.snapshot(run_id)
        context = snapshot.session_context
        prepared = getattr(context, "prepared", None)
        if prepared is not None:
            return list(prepared.messages)
        legacy = getattr(context, "context", None)
        if legacy is not None:
            return list(legacy.messages)
        saved = await self.store.read_checkpoint(run_id)
        if saved is not None:
            checkpoint, digest = saved
            if fingerprint(checkpoint) != digest:
                raise ServiceError("facts_corrupt")
            return host_messages(
                [sdk.Message.model_validate(value) for value in checkpoint.get("messages", [])]
            )
        return list(getattr(context, "messages", ()))

    async def spawn(self, invocation: Invocation, request: SpawnAgent) -> dict[str, Any]:
        caller = await self._caller(invocation)
        spawn_key = "spawn:" + fingerprint({"run": invocation.run_id, "call": invocation.call_id})
        intent = fingerprint(request.model_dump(mode="json"))
        prior = await self.repository._find_member_by_key(caller.tree["tree_id"], spawn_key)
        if prior is not None:
            receipt = await self.repository._spawn_task(prior["agent"]["agent_id"])
            if receipt is not None:
                if receipt["task"]["input"].get("request_fingerprint") != intent:
                    raise ServiceError("key_conflict")
                # 回执带持久化的profile选择，不重新解析配置；配置变更不升级旧键。
                replay: dict[str, Any] = {
                    "accepted": True,
                    "agent_id": receipt["agent_id"],
                    "path": prior["agent"]["path"],
                    "activation_id": receipt["activation_id"],
                    "task_id": receipt["task_id"],
                    "message_id": receipt["message_id"],
                    "seq": receipt["seq"],
                    "scheduled": receipt["task"]["status"] in ACTIVE_TASK_STATUS,
                    "delivery": "background",
                    "created": False,
                }
                replay["profile"] = str(prior["agent"]["profile"])
                saved = self._restored_profile(receipt["task"]["input"])
                if saved is not None:
                    replay["workspace_mode"] = saved.workspace
                    replay.update(self._receipt_notice(saved))
                return replay
        root = await self.store.snapshot(caller.tree["root_run_id"])
        key, profile, registration = self._profile(request.profile, family=root.request.target)
        # Plan mode permits read-only exploration workers, never write/process workers.
        if (
            profile.workspace != "shared_read_only" or profile.provider == "process"
        ) and await self._is_plan_mode(caller.tree["session_id"]):
            raise SubagentError(
                "permission_denied",
                accepted=False,
                action=(
                    "Plan mode only permits shared_read_only subagents; "
                    "switch out of plan mode to spawn write/process workers."
                ),
            )
        try:
            registration.capabilities.require(
                fork=request.context == "fork",
                structured_output=profile.structured_output,
                workspace_isolation=profile.workspace == "isolated_write",
            )
        except UnsupportedCapability as error:
            raise SubagentError(
                "subagent_capability",
                accepted=False,
                action="Unsupported capability: " + error.capability,
            ) from None
        depth_limit = await self._depth_limit(caller.member)
        depth = caller.member["depth"] + 1
        if depth > depth_limit:
            raise SubagentError("subagent_depth_exceeded", accepted=False)
        size = len((request.task + request.background).encode("utf-8"))
        if size > self.configuration.max_message_bytes:
            raise SubagentError("input_limit", accepted=False)
        name = request.name or "worker-" + fingerprint(invocation.call_id)[:8]
        path = caller.member["path"] + "/" + name
        binding = registration.provider.descriptor
        system = str(binding.get("system_prompt", ""))
        notice = self._capability_note(profile, key)
        if request.context == "fork":
            snapshot = fork_context(
                await self._fork_source(invocation.run_id),
                "\n\n".join(part for part in (notice, request.background, request.task) if part),
                source_run_id=invocation.run_id,
                system_prompt=system,
                prefix_end=request.prefix_end,
                max_bytes=profile.context_max_bytes,
                max_messages=profile.context_max_messages,
            )
        else:
            snapshot = fresh_context(
                request.task,
                system_prompt=system,
                background="\n\n".join(part for part in (request.background, notice) if part),
                max_bytes=profile.context_max_bytes,
            )
        history = [message.model_dump(mode="json") for message in snapshot.messages[1:-1]]
        payload: dict[str, Any] = {
            "text": snapshot.messages[-1].content,
            "history": history,
            "snapshot": snapshot.record(),
            "profile_snapshot": profile.model_dump(mode="json"),
            "depth_limit": min(depth_limit, depth + profile.max_depth),
            "request_fingerprint": intent,
            "parent_call_id": invocation.call_id,
            "parent_span_id": invocation.span_id,
        }
        async with self._lock(caller.tree["tree_id"]), self._residency_gate:
            caller.scope.check()
            await self._root_live(await self.repository.tree(caller.tree["tree_id"]))
            if prior is None:
                await self._check_residency()
            reservation = await self.repository.reserve_agent(
                ReserveAgent(
                    tree_id=caller.tree["tree_id"],
                    parent_id=caller.member["agent_id"],
                    path=path,
                    provider=registration.name,
                    profile=key,
                    provider_version=registration.version,
                    profile_version=fingerprint(profile.model_dump(mode="json")),
                    max_depth=depth_limit,
                    resident_limit=self.configuration.max_resident_agents,
                    request_key="spawn:"
                    + fingerprint({"run": invocation.run_id, "call": invocation.call_id}),
                )
            )
        member, activation = reservation["agent"], reservation["activation"]
        if activation is None:
            raise ServiceError("facts_corrupt")
        accepted = False
        budget_key = "spawn:" + fingerprint({"run": invocation.run_id, "call": invocation.call_id})
        budget_reserved = False
        child_facts = None
        try:
            # Provider and workspace preparation never hold a tree/database lock.
            self.providers.assert_current(registration)
            if self.child_workspace_host is not None:
                child_facts = await self.child_workspace_host.for_spawn(
                    caller, child_agent_id=member["agent_id"],
                    activation_id=activation["activation_id"],
                    profile_workspace=profile.workspace, provider_kind=profile.provider,
                )
            if child_facts is not None:
                payload["workspace"] = child_facts.assignment.model_dump(mode="json")
                payload["baseline"] = child_facts.baseline.model_dump(mode="json")
                payload["child_workspace"] = child_facts.model_dump(mode="json")
            elif profile.provider == "process" or profile.workspace == "isolated_write":
                from .workspace import SandboxWorkspaceReader, WorkspaceIsolation

                if self.sandbox_service is None or caller.tree["project_id"] is None:
                    raise SubagentError(
                        "subagent_capability",
                        accepted=False,
                        action="A process worker requires the current project sandbox.",
                    )
                assignment, baseline = await WorkspaceIsolation(
                    SandboxWorkspaceReader(
                        self.sandbox_service,
                        caller.scope.actor,
                    )
                ).assign(
                    profile.workspace,
                    source_project_id=caller.tree["project_id"],
                    agent_id=member["agent_id"],
                    input_version=caller.tree["input_version"],
                )
                if baseline.truncated:
                    raise SubagentError(
                        "input_limit",
                        accepted=False,
                        action="The isolated workspace baseline exceeds configured bounds.",
                    )
                payload["workspace"] = assignment.model_dump(mode="json")
                payload["baseline"] = baseline.model_dump(mode="json")
                if profile.provider == "process":
                    from .providers.process import build_task_document

                    payload["text"] = build_task_document(str(payload["text"]), assignment)
            parent_key = None
            if caller.member.get("current_task_id") is not None:
                parent_task = await self.repository.task(caller.member["current_task_id"])
                parent_key = parent_task["input"].get("budget_key")
            await self.budgets.reserve(
                caller.tree["tree_id"],
                budget_key,
                profile.max_steps,
                parent_key=parent_key,
                shared_pool=True,
            )
            budget_reserved = True
            payload["budget_key"] = budget_key
            async with self._lock(caller.tree["tree_id"]):
                caller.scope.check()
                async def before_accept(conn: Any) -> None:
                    caller.scope.check()
                    if child_facts is not None:
                        await self.child_workspace_host.check_spawn_in_transaction(
                            conn, caller, child_facts,
                        )
                    caller.scope.check()

                receipt = await self.repository.accept_spawn(
                    AcceptSpawn(
                        agent_id=member["agent_id"],
                        activation_id=activation["activation_id"],
                        input=cast(dict[str, JsonValue], payload),
                        parent_run_id=invocation.run_id,
                    ), **({"before_accept": before_accept} if child_facts is not None else {}),
                )
                accepted = True
                self._activations[activation["activation_id"]] = registration
                task = receipt["task"]
                launch = (
                    self._schedule_start(
                        member["agent_id"], task, activation, registration, caller.tree
                    )
                    if task["status"] == "accepted"
                    else None
                )
            if launch is not None:
                await asyncio.shield(launch)
            await self.wakeups.publish(caller.member["agent_id"])
            return {
                "accepted": True,
                "agent_id": member["agent_id"],
                "path": path,
                "activation_id": activation["activation_id"],
                "task_id": receipt["task_id"],
                "message_id": receipt["message_id"],
                "seq": receipt["seq"],
                "scheduled": task["status"] in ACTIVE_TASK_STATUS,
                "delivery": "background",
                "profile": key,
                "workspace_mode": profile.workspace,
                **self._receipt_notice(profile),
            }
        except BaseException:
            if not accepted and budget_reserved and self.store.healthy:
                await asyncio.shield(self.budgets.release(caller.tree["tree_id"], budget_key))
            if not accepted and reservation["created"]:
                await asyncio.shield(
                    self.repository.rollback_reservation(
                        member["agent_id"],
                        activation["activation_id"],
                    )
                )
            raise

    def _schedule_start(
        self,
        agent_id: str,
        task: dict[str, Any],
        activation: dict[str, Any],
        registration: ProviderRegistration,
        tree: dict[str, Any],
        *,
        require_live_root: bool = True,
    ) -> asyncio.Task[Any]:
        existing = self._launches.get(task["task_id"])
        if existing is not None:
            return existing

        async def launch() -> Any:
            try:
                await self._root_live_or_closed(
                    await self.repository.tree(tree["tree_id"]),
                    allow_closed_root=not require_live_root,
                )
                current = await self.repository.get_agent(agent_id)
                active = current.get("activation")
                if active is None or active["activation_id"] != activation["activation_id"]:
                    raise SubagentError("subagent_activation_closed", accepted=True)
                if active["status"] == "starting":
                    await self.repository.transition_activation(
                        active["activation_id"],
                        expected_status="starting",
                        status="resident",
                    )
                return await self._start(agent_id, task, active, registration, tree)
            except BaseException as error:
                if self.store.healthy and await self.repository.result(task["task_id"]) is None:
                    code = error.code if isinstance(error, ServiceError) else "execution_error"
                    await self.repository.settle_result(
                        SettleResult(
                            task_id=task["task_id"],
                            stop_reason=(
                                "aborted" if isinstance(error, asyncio.CancelledError) else "error"
                            ),
                            code=code,
                            output={"text": "", "reason": "Accepted startup failed."},
                        )
                    )
                    budget_key = task["input"].get("budget_key")
                    if isinstance(budget_key, str):
                        await self.budgets.release(tree["tree_id"], budget_key)
                if isinstance(error, asyncio.CancelledError):
                    raise
                return None
            finally:
                try:
                    if self.store.healthy and not self.store.closed:
                        parent = (await self.repository.get_agent(agent_id))["parent_id"]
                        if parent is not None:
                            await self.wakeups.publish(parent)
                except Exception:
                    _LOG.debug("Subagent startup finally notify skipped", exc_info=True)

        job = asyncio.create_task(launch(), name="krim-subagent-start-" + task["task_id"])
        self._launches[task["task_id"]] = job

        def finished(done: asyncio.Task[Any]) -> None:
            if self._launches.get(task["task_id"]) is done:
                self._launches.pop(task["task_id"], None)
            if not done.cancelled():
                error = done.exception()
                if error is not None:
                    _LOG.error("Subagent startup failed: type=%s", type(error).__name__)

        job.add_done_callback(finished)
        return job

    async def _session_target(self, session_id: str) -> dict[str, JsonValue] | None:
        from krim_agent.storage.models import sessions

        async def read(conn: Any) -> dict[str, JsonValue] | None:
            row = await conn.scalar(
                select(sessions.c.target).where(sessions.c.id == session_id)
            )
            return cast(dict[str, JsonValue], row) if isinstance(row, dict) else None

        return await self.store.work_read(read)

    async def _start(
        self,
        agent_id: str,
        task: dict[str, Any],
        activation: dict[str, Any],
        registration: ProviderRegistration,
        tree: dict[str, Any],
    ) -> Any:
        from krim_agent.contracts import parse_json

        from .providers.sdk import SdkSessionProvider

        text = task["input"].get("text")
        if not isinstance(text, str) or not text.strip():
            raise ServiceError("facts_corrupt")
        target = registration.provider.descriptor
        gateway = getattr(self.runtime, "model_gateway", None)
        owner_id = tree.get("owner_id")
        session_id = tree.get("session_id")
        if (
            isinstance(registration.provider, SdkSessionProvider)
            and gateway is not None
            and isinstance(owner_id, str)
            and isinstance(target.get("key"), str)
        ):
            parent_target = (
                await self._session_target(session_id)
                if isinstance(session_id, str)
                else None
            )
            override = await gateway.for_subagent(
                target["key"], owner_id=owner_id, parent_target=parent_target,
            )
            if override is not None:
                parsed = parse_json(override.descriptor_json)
                if isinstance(parsed, dict):
                    target = cast(dict[str, JsonValue], parsed)
        root_target_name = "target-http"
        try:
            root_run_id = tree.get("root_run_id")
            if isinstance(root_run_id, str) and root_run_id:
                root_snap = await self.store.snapshot(root_run_id)
                if isinstance(root_snap.request.target, str) and root_snap.request.target:
                    root_target_name = root_snap.request.target
        except ServiceError:
            pass
        return await registration.provider.start(
            StartTask(
                agent_id=agent_id,
                task_id=task["task_id"],
                activation_id=activation["activation_id"],
                request=RunRequest(
                    text=text, request_key="ac-child." + task["task_id"], target=root_target_name
                ),
                target=target,
                owner_turn_id=tree["root_turn_id"],
            )
        )

    async def recover_tool(self, invocation: Invocation) -> JsonValue | None:
        """Read an accepted control receipt; never dispatch unknown work again."""
        from krim_agent.contracts import parse_json

        if invocation.name not in {"spawn_agent", "send_message"}:
            return None
        if self.session_tools is None:
            return None
        scope = await self.session_tools.by_run(invocation.run_id)
        member = await self.member_for_run(invocation.run_id)
        if member is None:
            return None
        tree = await self.repository.tree(member["tree_id"])
        if tree["session_id"] != scope.session_id or tree["owner_id"] != scope.actor.principal_id:
            raise ServiceError("permission_denied")
        arguments = parse_json(invocation.arguments_json)
        if invocation.name == "spawn_agent":
            parsed = SpawnAgent.model_validate(arguments)
            key = "spawn:" + fingerprint({"run": invocation.run_id, "call": invocation.call_id})
            reserved = await self.repository._find_member_by_key(tree["tree_id"], key)
            if reserved is None:
                return None
            receipt = await self.repository._spawn_task(reserved["agent"]["agent_id"])
            if receipt is None:
                return None
            if receipt["task"]["input"].get("request_fingerprint") != fingerprint(
                parsed.model_dump(mode="json"),
            ):
                raise ServiceError("facts_corrupt")
            recovered: dict[str, Any] = {
                "ok": True,
                "accepted": True,
                "agent_id": receipt["agent_id"],
                "activation_id": receipt["activation_id"],
                "path": reserved["agent"]["path"],
                "task_id": receipt["task_id"],
                "message_id": receipt["message_id"],
                "seq": receipt["seq"],
                "delivery": "background",
                "created": False,
            }
            recovered["profile"] = str(reserved["agent"]["profile"])
            saved = self._restored_profile(receipt["task"]["input"])
            if saved is not None:
                recovered["workspace_mode"] = saved.workspace
                recovered.update(self._receipt_notice(saved))
            return cast(
                JsonValue,
                recovered,
            )
        parsed_message = SendAgentMessage.model_validate(arguments)
        target = await self._target(Caller(member, tree, scope), parsed_message.target)
        key = "message:" + fingerprint(
            {
                "sender": member["agent_id"],
                "key": parsed_message.send_key or (invocation.run_id + ":" + invocation.call_id),
            }
        )
        receipt = await self.repository.message_by_key(target["agent_id"], key)
        if receipt is None:
            return None
        if receipt["body"].get("request_fingerprint") != fingerprint(
            parsed_message.model_dump(mode="json"),
        ):
            raise ServiceError("facts_corrupt")
        return cast(
            JsonValue,
            {
                "ok": True,
                "accepted": True,
                "message_id": receipt["message_id"],
                "task_id": receipt["task_id"],
                "seq": receipt["seq"],
                "wake": receipt["wake"],
                "created": False,
            },
        )

    async def list_agents(self, invocation: Invocation, request: ListAgents) -> dict[str, Any]:
        caller = await self._caller(invocation)
        family = await self._caller_family(caller)
        default = self.configuration.default_profile or "default"
        return {
            "tree_id": caller.tree["tree_id"],
            "caller_id": caller.member["agent_id"],
            "profiles": self._profile_catalog(family),
            "default_profile": default if (default, family) in self._registrations else None,
            "agents": await self.repository.list_agents(
                caller.tree["tree_id"],
                after_path=request.after_path,
                limit=request.limit,
            ),
        }

    def _registration(self, member: dict[str, Any], *, cold: bool = False) -> ProviderRegistration:
        activation = member.get("activation")
        if not cold and activation is not None:
            retained = self._activations.get(activation["activation_id"])
            if retained is not None:
                return retained
        try:
            entry = self.providers.resolve(member["provider"], version=member["provider_version"])
            profile = self._profiles[member["profile"]]
        except (KeyError, ProviderUnavailable):
            raise SubagentError(
                "subagent_not_recoverable",
                accepted=False,
                action="The saved provider/profile route is not available.",
            ) from None
        if fingerprint(profile.model_dump(mode="json")) != member["profile_version"]:
            raise SubagentError(
                "subagent_not_recoverable",
                accepted=False,
                action="The worker profile changed; select a new worker.",
            )
        return entry

    async def _check_residency(self) -> None:
        async def read(conn: Any) -> int:
            return int(
                await conn.scalar(
                    select(func.count())
                    .select_from(
                        subagent_activations.join(
                            subagent_members,
                            subagent_activations.c.agent_id == subagent_members.c.id,
                        ),
                    )
                    .where(
                        subagent_members.c.role == "agent",
                        subagent_activations.c.status.in_({"starting", "resident", "closing"}),
                    )
                )
            )

        if await self.store.work_read(read) >= self.configuration.max_resident_agents:
            raise SubagentError(
                "capacity",
                accepted=False,
                status=429,
                action="Host residency is full; release an idle worker first.",
            )

    async def _followup_registration(self, member: dict[str, Any]) -> ProviderRegistration:
        """Only a new task may adopt an implementation-compatible SDK route."""
        try:
            return self._registration(member, cold=True)
        except SubagentError as error:
            if error.code != "subagent_not_recoverable":
                raise
            rejected = error
        from krim_agent.contracts import TERMINAL
        from krim_agent.storage.sessions import implementation_only_upgrade

        from .providers.sdk import SdkSessionProvider

        task = member.get("task")
        profile = self._profiles.get(member["profile"])
        if (profile is None or fingerprint(profile.model_dump(mode="json"))
                != member["profile_version"] or not task or not task.get("run_id")):
            raise rejected
        try:
            current = self.providers.resolve(member["provider"])
        except ProviderUnavailable:
            raise rejected from None
        if not isinstance(current.provider, SdkSessionProvider):
            raise rejected
        snapshot = await self.store.snapshot(task["run_id"])
        prior = {
            key: value
            for key, value in snapshot.target.items()
            if key not in {"context", "model_gateway"}
        }
        prior_full = {key: value for key, value in snapshot.target.items() if key != "context"}
        if (
            snapshot.run.status not in TERMINAL
            or (
                fingerprint(prior_full) != member["provider_version"]
                and fingerprint(prior) != member["provider_version"]
            )
            or not implementation_only_upgrade(prior, current.provider.descriptor)
        ):
            raise rejected
        return current

    async def _restore(
        self, member: dict[str, Any], registration: ProviderRegistration | None = None,
    ) -> dict[str, Any]:
        registration = registration or self._registration(member, cold=True)
        self.providers.assert_current(registration)
        if not registration.capabilities.continuable:
            raise SubagentError("subagent_not_continuable", accepted=False)
        latest = member.get("activation")
        # Callers hold the per-tree gate. The short residency gate protects
        # admission across trees and never spans provider/network preparation.
        async with self._residency_gate:
            await self._check_residency()
            restored = await self.repository.begin_activation(
                member["agent_id"],
                provider_version=registration.version,
                expected_instance=latest["instance"] if latest else 0,
                resident_limit=self.configuration.max_resident_agents,
            )
        activation = restored.get("activation", restored)
        self._activations[activation["activation_id"]] = registration
        await self.repository.transition_activation(
            activation["activation_id"],
            expected_status="starting",
            status="resident",
        )
        return await self.repository.get_agent(member["agent_id"])

    async def _message_count(self, agent_id: str) -> int:
        from krim_agent.storage.subagent_models import subagent_messages

        async def read(conn: Any) -> int:
            return int(
                await conn.scalar(
                    select(func.count())
                    .select_from(subagent_messages)
                    .where(
                        subagent_messages.c.target_id == agent_id,
                        subagent_messages.c.checkpoint_id.is_(None),
                    )
                )
            )

        return await self.store.work_read(read)

    async def send_message(
        self, invocation: Invocation, request: SendAgentMessage
    ) -> dict[str, Any]:
        caller = await self._caller(invocation)
        return await self._deliver(
            caller,
            SendAgentMessage(
                target=request.target,
                text=request.text,
                wake=request.wake,
                new_task=request.new_task,
                task_id=request.task_id,
                send_key=request.send_key or (invocation.run_id + ":" + invocation.call_id),
            ),
            parent_run_id=invocation.run_id,
            parent_call_id=invocation.call_id,
            parent_span_id=invocation.span_id,
            host_intent=fingerprint(request.model_dump(mode="json")),
        )

    async def _authorize_host_input(
        self, actor: Any, workspace_id: str, session_id: str,
    ) -> None:
        from krim_agent.project_access.policy import resolve_project_access
        from krim_agent.storage import sessions as session_sql
        from krim_agent.storage.sandbox_models import sandbox_session_bindings

        if self.authorize_session is None:
            raise ServiceError("permission_denied")
        await self.authorize_session(actor, workspace_id, session_id, write=True)
        session = await session_sql.get_session(self.store, session_id)
        if (session.status != "open" or session.archived_at is not None
                or session.deleted_at is not None):
            raise ServiceError("session_closed", 409)

        async def check_project(conn: Any) -> None:
            project_id = await conn.scalar(select(sandbox_session_bindings.c.project_id).where(
                sandbox_session_bindings.c.session_id == session_id,
            ))
            if project_id is not None:
                access = await resolve_project_access(conn, actor, project_id)
                access.require()

        await self.store.work_read(check_project)

    async def host_send_message(
        self,
        actor: Any,
        workspace_id: str,
        session_id: str,
        agent_id: str,
        *,
        text: str,
        wake: str = "auto",
        new_task: bool = False,
        task_id: str | None = None,
        request_key: str,
    ) -> dict[str, Any]:
        """UI host入口：真实用户principal，不伪造Invocation/_PRODUCER。

        授权与control同口径（session write，域内提交前重验）；幂等键域为
        actor/generation/request_key/agent（用户发件 sender_id=None），同键重放
        返回原回执不重复唤醒；root离线时续派复用既有派发/预算/activation
        绑定，不赋予伪root运行权限。
        """
        self._enabled()
        if self.authorize_session is None:
            raise ServiceError("permission_denied")
        await self._authorize_host_input(actor, workspace_id, session_id)
        member = await self.repository.get_agent(agent_id)
        tree = await self.repository.tree(member["tree_id"])
        if (
            tree["session_id"] != session_id
            or tree["workspace_id"] != workspace_id
            or tree["owner_id"] != actor.principal_id
        ):
            raise ServiceError("not_found", 404)
        if member["role"] == "root":
            raise SubagentError(
                "invalid_input",
                accepted=False,
                action="Send information to the active root through the session, not here.",
            )
        current = member.get("task")
        followup = new_task or current is None or current["status"] not in ACTIVE_TASK_STATUS
        if current is not None and current.get("input_closed"):
            followup = True
        caller = Caller(member, tree, None)
        collaboration = getattr(self.application, "collaboration", None)
        peer_guard = None
        if collaboration is not None and followup:
            from krim_agent.collaboration.execution.host_followup import (
                check_host_followup_admission,
            )

            async def check_peer(conn: Any, *, replay: bool = False) -> None:
                current_tree = dict((await conn.execute(select(subagent_trees).where(
                    subagent_trees.c.id == member["tree_id"],
                ))).mappings().one())
                current_tree["tree_id"] = current_tree["id"]
                await check_host_followup_admission(
                    collaboration.execution, conn, actor, current_tree, member,
                )

            peer_guard = check_peer
            await self.store.work_read(check_peer)
        receipt = await self._deliver(
            caller,
            SendAgentMessage(
                target=member["agent_id"],
                text=text,
                wake=cast(Any, wake),
                new_task=followup,
                task_id=task_id,
                send_key="host:" + str(actor.generation) + ":" + request_key,
            ),
            parent_run_id=tree.get("root_run_id"),
            actor=actor,
            host_guard=peer_guard,
            host_may_reopen=True,
            host_intent=fingerprint({"text": text, "wake": wake,
                                     "new_task": new_task, "task_id": task_id}),
        )
        return {"agent_id": agent_id, "message_id": receipt["message_id"],
                "seq": receipt["seq"], "accepted": True,
                "started": bool(receipt.get("started")),
                "delivery": receipt.get("delivery", "queued")}

    async def host_send_message_scoped(
        self, actor: Any, workspace_id: str, session_id: str, agent_id: str, *,
        text: str, wake: str, task_id: str, activation_id: str, request_key: str,
        guard: Callable[..., Awaitable[None]],
    ) -> dict[str, Any]:
        """Guide only the supplied active instance; never restore or start another."""
        self._enabled()
        await self._authorize_host_input(actor, workspace_id, session_id)
        member = await self.repository.get_agent(agent_id)
        tree = await self.repository.tree(member["tree_id"])
        if (tree["session_id"] != session_id or tree["workspace_id"] != workspace_id
                or tree["owner_id"] != actor.principal_id or member["role"] == "root"):
            raise ServiceError("not_found", 404)
        receipt = await self._deliver(
            Caller(member, tree, None),
            SendAgentMessage(
                target=agent_id, text=text, wake=cast(Any, wake), new_task=False,
                task_id=task_id, send_key="host:" + str(actor.generation) + ":" + request_key,
            ), parent_run_id=tree.get("root_run_id"), actor=actor,
            host_intent=fingerprint({"text": text, "wake": wake, "new_task": False,
                                     "task_id": task_id, "activation_id": activation_id}),
            host_guard=guard, expected_activation_id=activation_id,
        )
        return {"agent_id": agent_id, "message_id": receipt["message_id"],
                "seq": receipt["seq"], "accepted": True, "started": False,
                "delivery": receipt.get("delivery", "queued")}

    async def _inherited_workspace(
        self,
        agent: dict[str, Any],
        profile: SubagentProfileConfiguration,
        tree: dict[str, Any],
    ) -> tuple[Any, Any] | None:
        """续聊新任务继承该 agent 已持久化的隔离 workspace 事实。

        spawn 为 process/isolated_write profile 写入的 assignment/baseline 是
        该 agent 的域事实：续聊任务必须继续在同一个受控目录、针对同一基线
        工作，否则DevelopmentSDKLoop._isolated_assignment 读不到 workspace
        会把 shell.cwd 退回共享根目录。事实只来自该 agent 已持久化的任务输入
        （发送请求没有对应字段，无法伪造），同 agent、同 project、基线与
        assignment 指纹一致才继承；事实缺失时拒绝续派而不是静默降级。
        """
        from .workspace import WorkspaceAssignment, WorkspaceBaseline, validate_assignment

        if not (profile.provider == "process" or profile.workspace == "isolated_write"):
            return None
        tasks = await self.repository.tasks(agent["agent_id"], limit=1)
        for task in reversed(tasks):
            raw_workspace = task["input"].get("workspace")
            raw_baseline = task["input"].get("baseline")
            if raw_workspace is None and raw_baseline is None:
                continue
            if not isinstance(raw_workspace, dict) or not isinstance(raw_baseline, dict):
                raise ServiceError("facts_corrupt")
            try:
                assignment = WorkspaceAssignment.model_validate(raw_workspace)
                baseline = WorkspaceBaseline.model_validate_json(encoded(raw_baseline))
                validate_assignment(assignment, expected_mode=profile.workspace)
            except (ValidationError, ValueError, ServiceError):
                raise ServiceError("facts_corrupt") from None
            if (
                assignment.agent_id != agent["agent_id"]
                or baseline.mode != assignment.mode
                or baseline.input_version != assignment.input_version
                or baseline.project_id != assignment.source_project_id
                or assignment.workspace_project_id != assignment.source_project_id
                or assignment.baseline_fingerprint != baseline.fingerprint
                or assignment.source_project_id != tree["project_id"]
            ):
                raise ServiceError("facts_corrupt")
            return assignment, baseline
        raise SubagentError(
            "subagent_capability",
            accepted=False,
            action=(
                "This worker's profile runs in an isolated workspace, but no persisted "
                "workspace fact exists for this agent; spawn a fresh worker instead."
            ),
        )

    async def _deliver(
        self,
        caller: Caller,
        request: SendAgentMessage,
        *,
        parent_run_id: str | None,
        parent_call_id: str | None = None,
        parent_span_id: str | None = None,
        actor: Any | None = None,
        host_intent: str | None = None,
        host_guard: Callable[..., Awaitable[None]] | None = None,
        host_may_reopen: bool = False,
        expected_activation_id: str | None = None,
    ) -> dict[str, Any]:
        """模型入口与host入口共享的派发逻辑；scope为None表示host入口。

        host入口无run级scope可查，session write授权在入口与提交前各验一次；
        模型入口维持原scope.check与_root_live语义。root离线仅host入口放行，
        且树准入必须仍open。
        """
        target = await self._target_host(caller, request.target)
        if target["role"] == "root" and request.new_task:
            raise SubagentError(
                "invalid_input",
                accepted=False,
                action="Send information to the active root, not a new user task.",
            )
        if len(request.text.encode("utf-8")) > self.configuration.max_message_bytes:
            raise SubagentError("input_limit", accepted=False)
        registration = None
        if target["role"] != "root":
            registration = (
                await self._followup_registration(target)
                if request.new_task and not target["resident"]
                else self._registration(target, cold=not target["resident"])
            )
            if not registration.capabilities.continuable:
                raise SubagentError("subagent_not_continuable", accepted=False)
        sender_id = caller.member["agent_id"] if actor is None else None
        send_key = "message:" + fingerprint(
            {"sender": caller.member["agent_id"] if actor is None else actor.principal_id,
             "key": request.send_key}
        )
        intent = host_intent or fingerprint(request.model_dump(mode="json"))
        replay = await self.repository.message_by_key(
            target["agent_id"], send_key, **({"guard": host_guard} if host_guard else {}),
        )
        if replay is not None:
            if (
                replay["body"].get("request_fingerprint") != intent
                or replay["sender_id"] != sender_id
            ):
                raise ServiceError("key_conflict")
            if request.new_task and replay["body"].get("child_workspace") is not None:
                from krim_agent.collaboration.execution.source_views import ChildWorkspaceFacts

                if self.child_workspace_host is None:
                    raise ServiceError("workspace_contract_required")
                frozen = ChildWorkspaceFacts.model_validate_json(
                    encoded(replay["body"]["child_workspace"]),
                )

                async def replay_guard(conn: Any, *, replay: bool = False) -> None:
                    if host_guard is not None:
                        await host_guard(conn, replay=replay)
                    await self.child_workspace_host.check_followup_in_transaction(
                        conn, caller=caller, target=target, facts=frozen,
                        actor=actor, replay=True, task_id=original_task_id,
                    )

                original_task_id = replay["task_id"]
                checked = await self.repository.message_by_key(
                    target["agent_id"], send_key, guard=replay_guard,
                )
                if checked is None or checked["body"] != replay["body"]:
                    raise ServiceError("facts_corrupt")
            return {
                "accepted": True,
                "message_id": replay["message_id"],
                "seq": replay["seq"],
                "task_id": replay["task_id"],
                "created": False,
                "wake": replay["wake"],
                "scheduled": (target.get("task") or {}).get("status") in ACTIVE_TASK_STATUS,
                "started": False,
                "delivery": ("queued" if replay["wake"] == "queue_only" else
                             "next_input_boundary"),
            }
        body: dict[str, Any] = {
            "text": request.text,
            "request_fingerprint": intent,
            "parent_run_id": parent_run_id,
        }
        if parent_call_id is not None:
            body["parent_call_id"] = parent_call_id
        if parent_span_id is not None:
            body["parent_span_id"] = parent_span_id
        if actor is not None:
            body.update(sender_kind="user", principal_id=actor.principal_id,
                        generation=actor.generation)
        if request.new_task:
            saved = await self.repository.history(target["agent_id"])
            profile = self._profiles[target["profile"]]
            previous = saved["payload"].get("messages", []) if saved is not None else []
            source_run_id = (target.get("task") or {}).get("run_id") or parent_run_id
            if not source_run_id:
                # 无任何真实执行可续：不伪造fork来源，也不编造run身份。
                raise SubagentError(
                    "subagent_task_closed",
                    accepted=False,
                    action="No completed execution to continue; start the worker first.",
                )
            snapshot = fork_context(
                [Message.model_validate(item) for item in previous],
                request.text,
                source_run_id=source_run_id,
                system_prompt=str(registration.provider.descriptor.get("system_prompt", ""))
                if registration is not None
                else "",
                max_bytes=profile.context_max_bytes,
                max_messages=profile.context_max_messages,
            )
            body.update(
                history=[item.model_dump(mode="json") for item in snapshot.messages[1:-1]],
                profile_snapshot=profile.model_dump(mode="json"),
                depth_limit=await self._depth_limit(target),
                snapshot=snapshot.record(),
            )
            inherited = await self._inherited_workspace(target, profile, caller.tree)
            if inherited is not None:
                assignment, baseline = inherited
                body["workspace"] = cast(
                    dict[str, JsonValue], assignment.model_dump(mode="json")
                )
                body["baseline"] = cast(
                    dict[str, JsonValue], baseline.model_dump(mode="json")
                )
                if profile.provider == "process":
                    from .providers.process import build_task_document

                    # process worker 运行前从任务文本解析 workspace 文档。
                    body["text"] = build_task_document(request.text, assignment)
        budget_key = "send:" + fingerprint({"target": target["agent_id"], "send_key": send_key})
        budget_reserved = False
        if request.new_task:
            parent_key = None
            if actor is None and caller.member.get("current_task_id") is not None:
                parent_task = await self.repository.task(caller.member["current_task_id"])
                parent_key = parent_task["input"].get("budget_key")
            await self.budgets.reserve(
                caller.tree["tree_id"],
                budget_key,
                profile.max_steps,
                parent_key=parent_key,
                shared_pool=True,
            )
            body["budget_key"] = budget_key
            budget_reserved = True
        accepted = False
        launch = None
        scheduled = False
        host = actor is not None
        try:
            async with self._lock(caller.tree["tree_id"]):
                if host:
                    await self._authorize_host_input(
                        actor, caller.tree["workspace_id"], caller.tree["session_id"],
                    )
                else:
                    caller.scope.check()
                current_tree = await self.repository.tree(caller.tree["tree_id"])
                if host_guard is not None:
                    await self.store.work_read(lambda conn: host_guard(conn, replay=False))
                if (host_guard is not None and not host_may_reopen
                        and current_tree["status"] != "open"):
                    raise SubagentError("subagent_tree_closed", accepted=False)
                if actor is not None and current_tree["status"] != "open":
                    current_tree = await self.repository.reopen_for_host(
                        current_tree["tree_id"], session_id=current_tree["session_id"],
                        workspace_id=current_tree["workspace_id"],
                        owner_id=actor.principal_id,
                        expected_input_version=current_tree["input_version"],
                    )
                    caller = Caller(caller.member, current_tree, caller.scope)
                await self._root_live_or_closed(current_tree, allow_closed_root=host)
                target = await self.repository.get_agent(target["agent_id"])
                if expected_activation_id is not None and (
                    target.get("activation") is None
                    or target["activation"]["activation_id"] != expected_activation_id
                    or target["activation"]["status"] not in {"starting", "resident"}
                ):
                    raise SubagentError("subagent_activation_closed", accepted=False)
                if (
                    await self._message_count(target["agent_id"])
                    >= self.configuration.max_queued_messages
                ):
                    raise SubagentError(
                        "capacity", accepted=False, status=429, action="The target mailbox is full."
                    )
                current = target.get("task")
                task_id = request.task_id
                if not request.new_task and target["role"] != "root":
                    if current is None or current["status"] not in ACTIVE_TASK_STATUS:
                        raise SubagentError(
                            "subagent_task_closed",
                            accepted=False,
                            action="Use new_task=true for follow-up work.",
                        )
                    if task_id is not None and task_id != current["task_id"]:
                        raise SubagentError("subagent_task_closed", accepted=False)
                    task_id = current["task_id"]
                if request.wake == "auto" and not target["resident"] and target["role"] != "root":
                    target = await self._restore(target, registration)
                followup_facts = None
                workspace_host = self.child_workspace_host
                if request.new_task and workspace_host is not None:
                    async def prepare_followup(conn: Any) -> Any:
                        return await workspace_host.prepare_followup_in_transaction(
                            conn, caller=caller, target=target,
                            profile=self._profiles[target["profile"]], body=body, actor=actor,
                        )
                    followup_facts = await self.store.work_read(prepare_followup)

                async def accept_guard(
                    conn: Any, *, replay: bool = False, task_id: str | None = None,
                ) -> None:
                    if followup_facts is not None:
                        await workspace_host.check_followup_in_transaction(
                            conn, caller=caller, target=target, facts=followup_facts,
                            actor=actor, replay=replay, task_id=task_id,
                        )
                    if caller.scope is not None:
                        caller.scope.check()

                receipt = await self.repository.accept_message(
                    SendMessage(
                        tree_id=caller.tree["tree_id"],
                        target_id=target["agent_id"],
                        sender_id=sender_id,
                        kind="task" if request.new_task else "message",
                        wake=request.wake,
                        body=cast(dict[str, JsonValue], body),
                        send_key=send_key,
                        task_id=task_id,
                    ), **({"guard": host_guard} if host_guard is not None else {}),
                    **({"task_guard": accept_guard} if followup_facts is not None else {}),
                )
                accepted = True
                if request.wake == "auto" and target["role"] != "root":
                    task = await self.repository.task(receipt["task_id"])
                    if task["status"] == "accepted":
                        launch = self._schedule_start(
                            target["agent_id"],
                            task,
                            target["activation"],
                            self._registration(target),
                            caller.tree,
                            require_live_root=not host,
                        )
                        scheduled = True
                    else:
                        scheduled = task["status"] in ACTIVE_TASK_STATUS
            if launch is not None:
                await asyncio.shield(launch)
        except BaseException:
            if not accepted and budget_reserved and self.store.healthy:
                # A lost COMMIT response is verified using the original key.
                found = await self.repository.message_by_key(target["agent_id"], send_key)
                if found is None:
                    await asyncio.shield(self.budgets.release(caller.tree["tree_id"], budget_key))
            raise
        await self.wakeups.publish(target["agent_id"])
        return {
            "accepted": True,
            **receipt,
            "scheduled": scheduled,
            "started": launch is not None,
            "delivery": "started" if launch is not None else "queued"
                        if request.wake == "queue_only" else "next_input_boundary",
            "wake": request.wake,
            "action": (
                "Queued only; no idle worker was started."
                if request.wake == "queue_only"
                else "Accepted for the next safe boundary."
            ),
        }

    async def _root_live_or_closed(self, tree: dict[str, Any], *, allow_closed_root: bool) -> None:
        """提交前tree准入：host入口在root离线时仍可续派活跃成员。

        两种入口都要求树准入open；区别仅在root run存活检查：host续派不依赖
        root运行，也不恢复root的执行权（root重启走既有会话resume）。
        """
        if tree["status"] != "open":
            raise SubagentError(
                "subagent_tree_closed", accepted=False,
                action="Tree admission is closed; new work is not accepted.",
            )
        if not allow_closed_root:
            await self._root_live(tree)

    async def _target_host(self, caller: Caller, target: str) -> dict[str, Any]:
        if caller.scope is None:
            # host入口只允许发给详情确认的成员本身；不做名字/前缀寻址。
            if target != caller.member["agent_id"]:
                raise ServiceError("invalid_input", 422)
            return await self.repository.get_agent(target)
        return await self._target(caller, target)

    async def wait_agent(self, invocation: Invocation, request: WaitAgent) -> dict[str, Any]:
        caller = await self._caller(invocation)

        async def read(cursor: int) -> list[dict[str, Any]]:
            current = await self.repository.get_agent(caller.member["agent_id"])
            inbox = await self.repository.inbox(
                current["agent_id"], after_seq=max(cursor, current["inbox_cursor"])
            )
            notices = await self.repository.notifications(
                caller.tree["tree_id"],
                consumer_id=current["agent_id"],
                after_seq=max(request.after_notification_seq, current["notify_cursor"]),
            )
            return [{"kind": "message", **item} for item in inbox] + [
                {"kind": "result", **item} for item in notices
            ]

        # Waiting is observational. Only the next input checkpoint consumes rows.
        rows = await self.wakeups.wait(
            caller.member["agent_id"],
            request.after_seq,
            read,
            seconds=request.seconds,
            check=caller.scope.check,
        )
        formatted_items: list[dict[str, Any]] = []
        for item in rows:
            entry: dict[str, Any] = {
                key: value
                for key, value in item.items()
                if key in {"kind", "message_id", "notification_id", "task_id", "seq"}
            }
            if item.get("kind") == "result" and isinstance(item.get("task_id"), str):
                res = await self.repository.result(item["task_id"])
                if res is not None:
                    entry["stop_reason"] = res.get("stop_reason")
                    out = res.get("output") if isinstance(res.get("output"), dict) else {}
                    raw_text = out.get("text")
                    if isinstance(raw_text, str) and raw_text:
                        entry["summary"] = (
                            raw_text[:2000] + "…" if len(raw_text) > 2000 else raw_text
                        )
                    if isinstance(out.get("artifact"), dict):
                        entry["artifact"] = out["artifact"]
            formatted_items.append(entry)
        return {
            "items": formatted_items,
            "delivery": "next_input_boundary",
            "timed_out": not rows,
            "after_seq": max(
                [request.after_seq] + [item["seq"] for item in rows if item["kind"] == "message"]
            ),
            "after_notification_seq": max(
                [request.after_notification_seq]
                + [item["seq"] for item in rows if item["kind"] == "result"]
            ),
        }

    async def _validate_model_scope(self, run_id: str, check: Callable[[], None]) -> None:
        self._health()
        check()
        member = await self.member_for_run(run_id)
        if member is not None:
            tree = await self.repository.tree(member["tree_id"])
            await self._root_live(tree)
            if self.session_tools is not None:
                await self.session_tools.by_run(run_id, check)
            task = member.get("task")
            if task is not None and task["source_version"] != tree["input_version"]:
                raise ServiceError("cancelled")
        check()

    async def remember_process_debt(self, run_id: str, operation_id: str, slot: Any) -> None:
        await self.store.append(
            run_id,
            "process_cleanup_debt",
            {
                "operation_id": operation_id,
                "cleanup": "unknown",
            },
            event_id="process-debt:" + fingerprint(operation_id),
        )
        self._process_debts[run_id, operation_id] = slot

    async def reconcile_process_debts(self, run_id: str) -> bool:
        from krim_agent.storage.sandbox_models import sandbox_operations

        snapshot = await self.store.snapshot(run_id)
        pending = [
            event.data["operation_id"]
            for event in snapshot.events
            if event.kind == "process_cleanup_debt"
        ]
        for operation_id in pending:

            async def read(conn: Any, operation_id: str = operation_id) -> Any:
                return (
                    (
                        await conn.execute(
                            select(sandbox_operations).where(
                                sandbox_operations.c.operation_id == operation_id,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )

            record = await self.store.work_read(read)
            receipt = record["result"].get("receipt") if record is not None else None
            if (
                record is None
                or record["status"] != "completed"
                or not isinstance(receipt, dict)
                or receipt.get("cleanup") != "clean"
            ):
                return False
            self._orphan_process_debts.discard((run_id, operation_id))
            slot = self._process_debts.pop((run_id, operation_id), None)
            if slot is not None:
                await slot.__aexit__(None, None, None)
            # The sandbox operation's completed/clean receipt is the durable
            # reconciliation fact. Terminal runs cannot accept new run events.
            if getattr(getattr(snapshot, "run", None), "status", "running") not in {
                "completed", "failed", "aborted", "interrupted",
            }:
                await self.store.append(run_id, "process_cleanup_reconciled", {
                    "operation_id": operation_id, "cleanup": "clean",
                }, event_id="process-reconciled:" + fingerprint(operation_id))
        return True

    @asynccontextmanager
    async def process_slot(self, run_id: str) -> AsyncIterator[None]:
        self._health()
        if self._orphan_process_debts:
            raise ServiceError("subagent_cleanup_failed")
        async with self.processes.slot(run_id):
            self._health()
            yield

    @asynccontextmanager
    async def request_slot(
        self, run_id: str, index: int, check: Callable[[], None]
    ) -> AsyncIterator[None]:
        await self._validate_model_scope(run_id, check)
        member = await self.member_for_run(run_id)
        kind = "child" if member is not None and member["role"] == "agent" else "root"
        async with self.requests.slot(run_id, kind=kind, guard=check):
            await self._validate_model_scope(run_id, check)
            lease_key = None
            if member is not None and member.get("task") is not None:
                task = await self.repository.task(member["task"]["task_id"])
                lease_key = task["input"].get("budget_key")
                if task["status"] == "awaiting_approval":
                    await self.repository.set_task_status(task["task_id"], status="running")
            if member is not None:
                await self.budgets.charge(member["tree_id"], run_id, index, lease_key=lease_key)
            yield

    async def prepare_input(
        self,
        run_id: str,
        history: list[sdk.Message],
        checkpoint: Callable[[Sequence[sdk.Message]], dict[str, Any]],
        *,
        initial: bool,
    ) -> list[sdk.Message]:
        self._health()
        member = await self.member_for_run(run_id)
        if member is None:
            return []
        async with self._lock(member["tree_id"]), self._delivery_gate:
            member = await self.repository.get_agent(member["agent_id"])
            tree = await self.repository.tree(member["tree_id"])
            await self._root_live(tree)
            inbox = await self.repository.inbox(
                member["agent_id"], after_seq=member["inbox_cursor"]
            )
            notices = await self.repository.notifications(
                tree["tree_id"],
                consumer_id=member["agent_id"],
                after_seq=member["notify_cursor"],
            )
            added: list[sdk.Message] = []
            task = member.get("task")
            for item in inbox:
                # The initial task is already the engine's explicit user input.
                if (
                    initial
                    and item["kind"] == "task"
                    and task is not None
                    and item["task_id"] == task["task_id"]
                ):
                    continue
                envelope = {
                    "source": "subagent_message",
                    "message_id": item["message_id"],
                    "sender_id": item["sender_id"],
                    "task_id": item["task_id"],
                    "body": item["body"],
                }
                added.append(sdk.Message(role="user", parts=[sdk.TextPart(text=encoded(envelope))]))
            for notice in notices:
                source_task = await self.repository.task(notice["task_id"])
                envelope = {
                    "source": "subagent_result",
                    "source_input_version": source_task["source_version"],
                    "current_input_version": tree["input_version"],
                    "previous_task": source_task["source_version"] != tree["input_version"],
                    "notification_id": notice["notification_id"],
                    "agent_id": notice["producer_id"],
                    "task_id": notice["task_id"],
                    "result": notice["result"],
                }
                added.append(sdk.Message(role="user", parts=[sdk.TextPart(text=encoded(envelope))]))
            if inbox or notices:
                await self.repository.commit_input(
                    CommitInput(
                        agent_id=member["agent_id"],
                        run_id=run_id,
                        payload=cast(dict[str, JsonValue], checkpoint([*history, *added])),
                        message_ids=[item["message_id"] for item in inbox],
                        notification_ids=[item["notification_id"] for item in notices],
                        expected_inbox_cursor=member["inbox_cursor"],
                        expected_notify_cursor=member["notify_cursor"],
                    )
                )
            return added

    async def commit_step(
        self,
        run_id: str,
        history: list[sdk.Message],
        checkpoint: Callable[[Sequence[sdk.Message]], dict[str, Any]],
    ) -> None:
        self._health()
        member = await self.member_for_run(run_id)
        if member is not None:
            await self.repository.commit_step(member["agent_id"], run_id, checkpoint(history))

    async def workspace_diff(self, caller: Caller, task_id: str) -> dict[str, Any]:
        task = await self.repository.task(task_id)
        if task["tree_id"] != caller.tree["tree_id"] or task["run_id"] is None:
            raise ServiceError("not_found", 404)
        if task["input"].get("child_workspace") is not None:
            if self.child_workspace_host is None:
                raise ServiceError("workspace_contract_required")
            artifact = await self.child_workspace_host.collect_for_parent(
                caller, task_id=task_id, request_key="child-diff-" + task_id,
            )
            caller.scope.check()
            return {"task_id": task_id, "run_id": task["run_id"],
                    "artifact_id": artifact.id, "patch": artifact.patch.model_dump(mode="json"),
                    "baseline": artifact.child_workspace.baseline.model_dump(mode="json")}
        snapshot = await self.store.snapshot(task["run_id"])
        event = next(
            (item for item in reversed(snapshot.events) if item.kind == "workspace_patch"), None
        )
        if event is None:
            raise ServiceError("not_found", 404)
        caller.scope.check()
        return {
            "task_id": task_id,
            "run_id": task["run_id"],
            "event_seq": event.seq,
            "patch": event.data,
            "baseline": task["input"].get("baseline"),
        }

    async def workspace_facts_for_run(
        self, run_id: str, *, prepared: bool = False, for_approval: bool = False,
    ) -> Any:
        host = self.child_workspace_host
        if host is None or self.session_tools is None:
            return None
        scope = (await self.session_tools.policy_scope(run_id) if for_approval
                 else await self.session_tools.by_run(run_id))
        facts = await (host.prepared_for_run(scope) if prepared else host.for_run(scope))
        scope.check()
        return facts

    async def workspace_baseline(self, run_id: str) -> Any:
        from .workspace import WorkspaceBaseline

        member = await self.member_for_run(run_id)
        if member is None or member.get("task") is None:
            raise ServiceError("workspace_contract_required")
        task = await self.repository.task(member["task"]["task_id"])
        if task["run_id"] != run_id:
            raise ServiceError("permission_denied")
        raw = task["input"].get("baseline")
        if not isinstance(raw, dict):
            raise ServiceError("facts_corrupt")
        return WorkspaceBaseline.model_validate_json(encoded(raw))

    async def recover(self) -> dict[str, Any]:
        result = await self.repository.recover()
        from .types import TERMINAL_TASK_STATUS

        async def finished_leases(conn: Any) -> list[tuple[str, str]]:
            from krim_agent.storage.subagent_budget_models import subagent_budget_leases

            active_rows = (
                await conn.execute(
                    select(
                        subagent_budget_leases.c.tree_id,
                        subagent_budget_leases.c.key,
                    ).where(subagent_budget_leases.c.status == "active")
                )
            ).all()
            if not active_rows:
                return []
            active_by_tree: dict[str, set[str]] = {}
            for tid, key in active_rows:
                active_by_tree.setdefault(str(tid), set()).add(str(key))
            rows = (
                await conn.execute(
                    select(subagent_tasks.c.tree_id, subagent_tasks.c.input).where(
                        subagent_tasks.c.tree_id.in_(list(active_by_tree)),
                        subagent_tasks.c.status.in_(TERMINAL_TASK_STATUS),
                    )
                )
            ).all()
            return [
                (str(tree_id), payload["budget_key"])
                for tree_id, payload in rows
                if isinstance(payload, dict)
                and isinstance(payload.get("budget_key"), str)
                and payload["budget_key"] in active_by_tree.get(str(tree_id), ())
            ]

        for tree_id, key in await self.store.work_read(finished_leases):
            await self.budgets.release(tree_id, key)
        from krim_agent.storage.models import run_events

        async def debts(conn: Any) -> list[tuple[str, str]]:
            rows = (
                await conn.execute(
                    select(run_events.c.run_id, run_events.c.data).where(
                        run_events.c.kind == "process_cleanup_debt",
                    )
                )
            ).all()
            return [(str(run_id), str(data["operation_id"])) for run_id, data in rows]

        self._orphan_process_debts.update(await self.store.work_read(debts))
        for run_id in {item[0] for item in self._orphan_process_debts}:
            await self.reconcile_process_debts(run_id)
        return result

    async def _has_work(self, member: dict[str, Any]) -> bool:
        from krim_agent.storage.subagent_models import subagent_messages, subagent_notifications

        async def read(conn: Any) -> bool:
            descendants = (
                select(subagent_members.c.id)
                .where(
                    subagent_members.c.parent_id == member["agent_id"],
                )
                .cte("pending_descendants", recursive=True)
            )
            descendants = descendants.union_all(
                select(subagent_members.c.id).join(
                    descendants,
                    subagent_members.c.parent_id == descendants.c.id,
                )
            )
            auto_task = (
                select(subagent_messages.c.id)
                .where(
                    subagent_messages.c.task_id == subagent_tasks.c.id,
                    subagent_messages.c.wake == "auto",
                )
                .exists()
            )
            tasks = await conn.scalar(
                select(func.count())
                .select_from(subagent_tasks)
                .where(
                    subagent_tasks.c.agent_id.in_(select(descendants.c.id)),
                    (subagent_tasks.c.status.in_({"running", "waiting_input", "awaiting_approval"}))
                    | ((subagent_tasks.c.status == "accepted") & auto_task),
                )
            )
            starting = await conn.scalar(
                select(func.count())
                .select_from(subagent_activations)
                .where(
                    subagent_activations.c.agent_id.in_(select(descendants.c.id)),
                    subagent_activations.c.status == "starting",
                )
            )
            notices = await conn.scalar(
                select(func.count())
                .select_from(subagent_notifications)
                .where(
                    subagent_notifications.c.consumer_id == member["agent_id"],
                    subagent_notifications.c.status == "pending",
                )
            )
            messages = await conn.scalar(
                select(func.count())
                .select_from(subagent_messages)
                .where(
                    subagent_messages.c.target_id == member["agent_id"],
                    subagent_messages.c.checkpoint_id.is_(None),
                    subagent_messages.c.wake == "auto",
                )
            )
            return bool(tasks or starting or notices or messages)

        return await self.store.work_read(read)

    async def _is_plan_mode(self, session_id: str) -> bool:
        try:
            from krim_agent.storage.interaction_models import interaction_modes

            async def read(conn: Any) -> str | None:
                return await conn.scalar(
                    select(interaction_modes.c.mode).where(
                        interaction_modes.c.session_id == session_id
                    )
                )

            return await self.store.work_read(read) == "plan"
        except Exception:
            return False

    async def save_settled_history(self, run_id: str, history: list[sdk.Message]) -> None:
        member = await self.member_for_run(run_id)
        if member is None:
            return
        complete = host_messages(history)
        if not complete:
            return
        await self.repository.save_history(
            member["agent_id"],
            {"messages": [message.model_dump(mode="json") for message in complete]},
        )

    async def finish_or_continue(
        self,
        run_id: str,
        history: list[sdk.Message],
        checkpoint: Callable[[Sequence[sdk.Message]], dict[str, Any]],
        check: Callable[[], None],
    ) -> list[sdk.Message]:
        member = await self.member_for_run(run_id)
        if member is None:
            return []
        complete = host_messages(history)
        await self.repository.save_history(
            member["agent_id"],
            {
                "messages": [message.model_dump(mode="json") for message in complete],
            },
        )
        while True:
            self._health()
            check()
            added = await self.prepare_input(run_id, history, checkpoint, initial=False)
            if added:
                return added
            async with self._lock(member["tree_id"]):
                member = await self.repository.get_agent(member["agent_id"])
                if not await self._has_work(member):
                    if member["role"] == "root":
                        closed = await self.repository.close_root_input(
                            member["tree_id"],
                            consumer_id=member["agent_id"],
                        )
                        if closed["closed"]:
                            return []
                    elif member.get("task") is not None:
                        closed = await self.repository.close_task_input(member["task"]["task_id"])
                        if closed["closed"]:
                            return []
                    else:
                        return []

            async def ready(cursor: int, member: dict[str, Any] = member) -> list[dict[str, Any]]:
                self._health()
                check()
                inbox = await self.repository.inbox(member["agent_id"], after_seq=cursor)
                notices = await self.repository.notifications(
                    member["tree_id"],
                    consumer_id=member["agent_id"],
                    after_seq=member["notify_cursor"],
                )
                if inbox or notices:
                    return [*inbox, *notices]
                return [] if await self._has_work(member) else [{"settled": True}]

            await self.wakeups.wait(
                member["agent_id"], member["inbox_cursor"], ready, seconds=30.0, check=check
            )

    async def on_event(self, run_id: str, event: events.AgentEvent) -> None:
        self._health()
        if isinstance(event, events.HookEvent) and event.hook.status == "pending":
            member = await self.member_for_run(run_id)
            if member is not None and member.get("task") is not None:
                await self.repository.set_task_status(
                    member["task"]["task_id"], status="awaiting_approval"
                )
        if self.event_sink is not None:
            await self.event_sink(run_id, event)

    async def on_settled(self, run_id: str, status: str, code: str | None) -> None:
        member = await self.member_for_run(run_id)
        if member is None:
            return
        if member["role"] == "root":
            if status != "completed":
                await self.on_stopping(run_id)
            await self.drain_descendants(member["agent_id"], close_members=False)
            return

        # A late observer must refer to its own run, never the member's newer task.
        async def read(conn: Any) -> str | None:
            return await conn.scalar(
                select(subagent_child_runs.c.task_id).where(
                    subagent_child_runs.c.run_id == run_id,
                )
            )

        task_id = await self.store.work_read(read)
        if task_id is None:
            return
        previous = await self.repository.result(task_id)
        if previous is not None:
            settled = await self.repository.settle_result(SettleResult(
                task_id=task_id, run_id=run_id,
                stop_reason=previous["stop_reason"], code=previous["code"],
                output=previous["output"], diagnostics=previous["diagnostics"],
            ))
            await self._publish_settled_result(member, task_id, settled)
            return
        saved = await self.store.read_checkpoint(run_id)
        text = ""
        if saved is not None:
            payload, digest = saved
            if fingerprint(payload) != digest:
                raise ServiceError("facts_corrupt")
            for value in reversed(payload.get("messages", [])):
                message = sdk.Message.model_validate(value)
                if message.role == "assistant":
                    text = "".join(
                        part.text for part in message.parts if isinstance(part, sdk.TextPart)
                    )
                    break
        reason = {"completed": "completed", "aborted": "aborted", "interrupted": "interrupted"}.get(
            status,
            "max_tokens"
            if code in {"provider_output_limit", "output_limit"}
            else "refusal"
            if code == "provider_refusal"
            else "error",
        )
        output: dict[str, JsonValue] = {"text": text, "run_id": run_id, "usage_ref": run_id}
        snapshot = await self.store.snapshot(run_id)
        patch_event = next(
            (event for event in reversed(snapshot.events) if event.kind == "workspace_patch"), None
        )
        if patch_event is not None:
            output["artifact"] = {
                "kind": "workspace_patch",
                "run_id": run_id,
                "event_seq": patch_event.seq,
                "fingerprint": (
                    patch_event.data.get("fingerprint")
                    or patch_event.data.get("patch_fingerprint")
                ),
            }
        process_result = next(
            (event.data for event in reversed(snapshot.events) if event.kind == "process_finished"),
            None,
        )
        if process_result is not None:
            output["process"] = process_result
            output["text"] = str(process_result.get("stdout") or "")
            if status == "completed" and (
                process_result.get("status") != "finished" or process_result.get("exit_code") != 0
            ):
                reason = "error"
                code = str(process_result.get("code") or "execution_error")
        try:
            settled = await self.repository.settle_result(
                SettleResult(
                    task_id=task_id,
                    run_id=run_id,
                    stop_reason=reason,
                    code=code,
                    output=output,
                )
            )
        except ServiceError:
            if not self.store.healthy:
                self._faulted = True
                await self.wakeups.close()
                await self.requests.close()
            raise
        await self._publish_settled_result(member, task_id, settled)

    async def _publish_settled_result(
        self, member: dict[str, Any], task_id: str, settled: dict[str, Any],
    ) -> None:
        settled_task = await self.repository.task(task_id)
        lease_key = settled_task["input"].get("budget_key")
        if isinstance(lease_key, str):
            await self.budgets.release(member["tree_id"], lease_key)
        parent_id = settled["notification"]["consumer_id"]
        if parent_id is not None:
            tree = await self.repository.tree(member["tree_id"])
            if tree["status"] != "open":
                await self.repository.suppress_notifications(
                    [settled["notification"]["notification_id"]],
                    reason="root_closed",
                )
            await self.wakeups.publish(parent_id)
        await self.wakeups.publish(member["agent_id"])

    async def on_stopping(self, run_id: str) -> None:
        member = await self.member_for_run(run_id)
        if member is None or member["role"] != "root":
            return
        tree = await self.repository.tree(member["tree_id"])
        async with self._lock(member["tree_id"]):
            if tree["status"] == "open":
                await self.repository.advance_input(
                    tree["tree_id"], expected_input_version=tree["input_version"]
                )
                await self.repository.close_tree(tree["tree_id"], reason="stopped")
        await self.drain_descendants(member["agent_id"], close_members=False)
        await self.wakeups.publish(member["agent_id"])

    async def _reparent(self, agent_id: str) -> dict[str, Any]:
        from .delivery import reparent_pending

        async with self._delivery_gate:
            shifted = await reparent_pending(self.store, agent_id)
        await self.wakeups.publish(shifted["consumer_id"])
        return shifted

    async def on_cancelled(self, run_id: str) -> None:
        await self.on_stopping(run_id)
        member = await self.member_for_run(run_id)
        if member is not None and member["role"] != "root":
            await self._reparent(member["agent_id"])

    async def _controllable(self, caller: Caller, request: ControlAgent) -> dict[str, Any]:
        target = await self._target(caller, request.target)
        if target["agent_id"] == caller.member["agent_id"] or target["role"] == "root":
            raise ServiceError("permission_denied")
        parent_id = target["parent_id"]
        while parent_id is not None and parent_id != caller.member["agent_id"]:
            parent_id = (await self.repository.get_agent(parent_id))["parent_id"]
        if parent_id is None:
            raise ServiceError("permission_denied")
        activation = target.get("activation")
        if request.activation_id is not None and (
            activation is None or activation["activation_id"] != request.activation_id
        ):
            raise SubagentError(
                "subagent_activation_closed",
                accepted=False,
                action="This activation is stale; inspect the current member.",
            )
        if request.task_id is not None and request.task_id != target.get("current_task_id"):
            raise SubagentError("subagent_task_closed", accepted=False)
        return target

    async def interrupt_agent(
        self, invocation: Invocation, request: ControlAgent
    ) -> dict[str, Any]:
        caller = await self._caller(invocation)
        target = await self._controllable(caller, request)
        task = target.get("task")
        activation = target.get("activation")
        if (self.application is not None and task is not None and activation is not None
                and task["status"] in ACTIVE_TASK_STATUS):
            from .scoped import ScopedSubagents
            from .scoped_control import control_domain

            reader = ScopedSubagents(
                self.application, caller.scope.actor, caller.scope.workspace_id,
                caller.scope.session_id, target["agent_id"],
            )
            frozen_activation, frozen_task = activation["activation_id"], task["task_id"]

            async def guard(conn: Any) -> None:
                caller.scope.check()
                checked = await reader.check(conn, operation="write", current=True)
                if (checked["activation_id"] != frozen_activation
                        or checked["task_id"] != frozen_task):
                    raise ServiceError("subagent_activation_closed", 409)
                ancestor = await conn.scalar(select(subagent_members.c.parent_id).where(
                    subagent_members.c.id == target["agent_id"],
                    subagent_members.c.tree_id == caller.tree["tree_id"],
                ))
                seen: set[str] = set()
                while ancestor is not None and ancestor not in seen:
                    if ancestor == caller.member["agent_id"]:
                        caller.scope.check()
                        return
                    seen.add(ancestor)
                    ancestor = await conn.scalar(select(subagent_members.c.parent_id).where(
                        subagent_members.c.id == ancestor,
                        subagent_members.c.tree_id == caller.tree["tree_id"],
                    ))
                raise ServiceError("permission_denied", 403)

            await control_domain(
                self, caller.scope.actor, caller.scope.workspace_id, caller.scope.session_id,
                target["agent_id"], action="interrupt", activation_id=frozen_activation,
                task_id=frozen_task, guard=guard,
            )
        elif (task is not None and task["run_id"] is not None
              and task["status"] in ACTIVE_TASK_STATUS):
            await self._registration(target).provider.interrupt(task["run_id"])
        return {
            "agent_id": target["agent_id"],
            "interrupted": True,
            "continuable": self._registration(target).capabilities.continuable,
        }

    async def control(
        self,
        actor: Any,
        workspace_id: str,
        session_id: str,
        agent_id: str,
        *,
        action: str,
        activation_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        if self.authorize_session is None or action not in {"interrupt", "close"}:
            raise ServiceError("permission_denied")
        await self.authorize_session(actor, workspace_id, session_id, write=True)
        target = await self.repository.get_agent(agent_id)
        tree = await self.repository.tree(target["tree_id"])
        if (
            tree["session_id"] != session_id
            or tree["workspace_id"] != workspace_id
            or tree["owner_id"] != actor.principal_id
        ):
            raise ServiceError("not_found", 404)
        if target["role"] == "root":
            raise ServiceError("permission_denied")
        current = target.get("activation")
        if activation_id is not None and (
            current is None or current["activation_id"] != activation_id
        ):
            raise SubagentError("subagent_activation_closed", accepted=False)
        if task_id is not None and task_id != target.get("current_task_id"):
            raise SubagentError("subagent_task_closed", accepted=False)
        # Recheck the user and current project immediately before the control
        # mutation; stopped/offline roots are deliberately still inspectable.
        await self.authorize_session(actor, workspace_id, session_id, write=True)
        if action == "close":
            return await self._close_target(target, lambda: None)
        task = target.get("task")
        if task is not None and task["status"] in ACTIVE_TASK_STATUS and current is not None:
            from .scoped import ScopedSubagents
            from .scoped_control import control_domain

            application = getattr(self, "application", None)
            if application is not None:
                reader = ScopedSubagents(application, actor, workspace_id, session_id, agent_id)
                frozen_activation = current["activation_id"]
                frozen_task = task["task_id"]

                async def guard(conn: Any) -> None:
                    checked = await reader.check(conn, operation="write", current=True)
                    if (checked["activation_id"] != frozen_activation
                            or checked["task_id"] != frozen_task):
                        raise ServiceError("subagent_activation_closed", 409)

                return await control_domain(
                    self, actor, workspace_id, session_id, agent_id, action="interrupt",
                    activation_id=frozen_activation, task_id=frozen_task, guard=guard,
                )
            if task["run_id"] is not None:
                await self.runtime.cancel_delegate(task["run_id"])
        return {"agent_id": agent_id, "interrupted": True}

    async def control_scoped(
        self, actor: Any, workspace_id: str, session_id: str, agent_id: str, *,
        action: Any, activation_id: str, task_id: str,
        guard: Callable[..., Awaitable[None]],
    ) -> dict[str, Any]:
        from .scoped_control import control_domain

        return await control_domain(
            self, actor, workspace_id, session_id, agent_id, action=action,
            activation_id=activation_id, task_id=task_id, guard=guard,
        )

    async def approval_reply_scoped(
        self, actor: Any, workspace_id: str, session_id: str, agent_id: str,
        run_id: str, request_id: str, reply: Any, *,
        guard: Callable[..., Awaitable[None]],
    ) -> dict[str, JsonValue]:
        from krim_agent.contracts import ApprovalReply

        self._enabled()
        actor.member(workspace_id, approve=True)
        if self.authorize_session is None:
            raise ServiceError("permission_denied", 403)
        await self.authorize_session(actor, workspace_id, session_id, write=False)
        parsed = reply if isinstance(reply, ApprovalReply) else ApprovalReply.model_validate(reply)

        async def checked(conn: Any, *, replay: bool = False) -> None:
            actor.member(workspace_id, approve=True)
            await guard(conn, replay=replay)
            found = await conn.scalar(select(subagent_child_runs.c.run_id).where(
                subagent_child_runs.c.run_id == run_id,
                subagent_child_runs.c.agent_id == agent_id,
                subagent_child_runs.c.owner_session_id == session_id,
            ))
            if found is None:
                raise ServiceError("not_found", 404)

        return cast(dict[str, JsonValue], await self.runtime.reply_approval(
            run_id, request_id, parsed, guard=checked,
        ))

    async def approval_reply(
        self,
        actor: Any,
        workspace_id: str,
        session_id: str,
        agent_id: str,
        request_id: str,
        reply: Any,
    ) -> dict[str, JsonValue]:
        """UI host入口批准/拒绝子代理child run的挂起审批。

        只答复真实approval_request事件：先核对请求确实挂在该成员自身的child
        run上，再复用既有RunService.reply_approval完成停靠批校验与恢复驱动。
        不伪造Invocation，不产生新授权面。
        """
        from krim_agent.contracts import ApprovalReply

        self._enabled()
        if self.session_tools is None:
            raise ServiceError("permission_denied")
        actor.member(workspace_id, approve=True)
        from krim_agent.storage import sessions as session_sql
        session = await session_sql.get_session(self.store, session_id)
        if session.workspace_id != workspace_id or session.status != "open":
            raise ServiceError("session_closed", 409)
        actor.owns(workspace_id, session.owner_id, approve=True)
        if self.authorize_session is None:
            raise ServiceError("permission_denied")
        await self.authorize_session(actor, workspace_id, session_id, write=False)
        member = await self.repository.get_agent(agent_id)
        tree = await self.repository.tree(member["tree_id"])
        if (
            tree["session_id"] != session_id
            or tree["workspace_id"] != workspace_id
            or tree["owner_id"] != actor.principal_id
        ):
            raise ServiceError("not_found", 404)
        if not isinstance(reply, ApprovalReply):
            reply = ApprovalReply.model_validate(reply)

        async def read(conn: Any) -> list[str]:
            return list(
                (
                    await conn.execute(
                        select(subagent_child_runs.c.run_id).where(
                            subagent_child_runs.c.agent_id == agent_id,
                        )
                    )
                ).scalars()
            )

        run_ids = await self.store.work_read(read)
        for run_id in run_ids:
            pending = await self.runtime.approvals(run_id)
            recorded = any(
                event.kind == "approval_request" and event.data.get("request_id") == request_id
                for event in (await self.store.snapshot(run_id)).events
            )
            if recorded or any(record.get("request_id") == request_id for record in pending):
                return cast(
                    dict[str, JsonValue],
                    await self.runtime.reply_approval(run_id, request_id, reply),
                )
        raise ServiceError("not_found", 404)

    async def _descendant_ids(self, agent_id: str) -> list[str]:
        async def read(conn: Any) -> list[str]:
            descendants = (
                select(subagent_members.c.id)
                .where(
                    subagent_members.c.parent_id == agent_id,
                )
                .cte("closing_descendants", recursive=True)
            )
            descendants = descendants.union_all(
                select(subagent_members.c.id).join(
                    descendants,
                    subagent_members.c.parent_id == descendants.c.id,
                )
            )
            return list((await conn.execute(select(descendants.c.id))).scalars())

        return await self.store.work_read(read)

    async def close_agent(self, invocation: Invocation, request: ControlAgent) -> dict[str, Any]:
        caller = await self._caller(invocation)
        target = await self._controllable(caller, request)
        return await self._close_target(target, caller.scope.check)

    async def _close_target(
        self, target: dict[str, Any], check: Callable[[], None]
    ) -> dict[str, Any]:
        from sqlalchemy import update

        async with self._lock(target["tree_id"]):
            check()
            ids = [target["agent_id"], *await self._descendant_ids(target["agent_id"])]

            async def close_members(conn: Any) -> dict[str, Any]:
                import time

                await conn.execute(
                    update(subagent_members)
                    .where(
                        subagent_members.c.id.in_(ids),
                        subagent_members.c.status == "active",
                    )
                    .values(
                        status="closed",
                        closed_at=time.time(),
                        revision=subagent_members.c.revision + 1,
                    )
                )

                return {"closed": list(ids)}

            async def confirm_closed() -> dict[str, Any] | None:
                async def read_closed(conn: Any) -> int:
                    return int(
                        await conn.scalar(
                            select(func.count())
                            .select_from(
                                subagent_members,
                            )
                            .where(
                                subagent_members.c.id.in_(ids),
                                subagent_members.c.status == "closed",
                            )
                        )
                    )

                count = await self.store.work_read(read_closed)
                return {"closed": list(ids)} if count == len(ids) else None

            await self.store.work_write(close_members, confirm_closed)
        from .delivery import settle_unstarted

        for identity in reversed(ids):
            await settle_unstarted(
                self.store, self.repository, self.budgets, identity, "member_closed"
            )
            await self._reparent(identity)
        cleanup = await self.drain_descendants(target["agent_id"], close_members=False)
        if target.get("activation") is not None:
            cleanup.append(await self.dispose(target["activation"]["activation_id"]))
        return {"agent_id": target["agent_id"], "closed": True, "cleanup": cleanup}

    async def dispose(self, activation_id: str) -> dict[str, Any]:
        cleanup = self._disposals.get(activation_id)
        if cleanup is None:
            cleanup = asyncio.create_task(
                self._dispose(activation_id), name="krim-subagent-dispose-" + activation_id
            )
            self._disposals[activation_id] = cleanup
        try:
            return await asyncio.shield(cleanup)
        finally:
            if cleanup.done() and self._disposals.get(activation_id) is cleanup:
                self._disposals.pop(activation_id, None)

    async def _dispose(self, activation_id: str) -> dict[str, Any]:
        async def read(conn: Any) -> tuple[dict[str, Any], list[str]]:
            row = (
                (
                    await conn.execute(
                        select(subagent_activations).where(
                            subagent_activations.c.id == activation_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ServiceError("not_found", 404)
            active = list(
                (
                    await conn.execute(
                        select(subagent_child_runs.c.run_id).where(
                            subagent_child_runs.c.activation_id == activation_id,
                        )
                    )
                ).scalars()
            )
            return dict(row), active

        activation, active_runs = await self.store.work_read(read)
        if activation["status"] == "released":
            return {"activation_id": activation_id, "released": True}
        if activation["status"] != "closing":
            await self.repository.transition_activation(
                activation_id,
                expected_status=activation["status"],
                status="closing",
            )
        member = await self.repository.get_agent(activation["agent_id"])
        from .delivery import settle_unstarted

        await settle_unstarted(
            self.store, self.repository, self.budgets, member["agent_id"], "member_closed"
        )
        try:
            for run_id in active_runs:
                snapshot = await self.store.snapshot(run_id)
                if snapshot.run.status in {"queued", "running", "awaiting"}:
                    await self.runtime.cancel_delegate(run_id)
                if not await self.reconcile_process_debts(run_id):
                    raise ServiceError("subagent_cleanup_failed")
            if member["role"] != "root":
                registration = self._activations.get(activation_id)
                if registration is None:
                    registration = self._registration(member, cold=True)
                await registration.provider.dispose(activation_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            code = error.code if isinstance(error, ServiceError) else "subagent_cleanup_failed"
            await self.repository.transition_activation(
                activation_id,
                expected_status="closing",
                status="closing",
                cleanup_code=code,
            )
            _LOG.warning("Subagent cleanup remains pending: type=%s", type(error).__name__)
            return {"activation_id": activation_id, "released": False, "cleanup_code": code}
        await self.repository.transition_activation(
            activation_id,
            expected_status="closing",
            status="released",
        )
        self._activations.pop(activation_id, None)
        if member["role"] != "root":
            await self._reparent(member["agent_id"])
            cleanup_fn = getattr(self.sandbox_service, "cleanup_subagent_workspace", None)
            if callable(cleanup_fn):
                try:
                    tree = await self.repository.tree(member["tree_id"])
                    project_id = tree.get("project_id")
                    if project_id:
                        from krim_agent.workspace_isolation.paths import workspace_directory

                        await cleanup_fn(project_id, workspace_directory(member["agent_id"]))
                except Exception:
                    _LOG.debug("Subagent workspace cleanup skipped", exc_info=True)
        if (member.get("activation") or {}).get("activation_id") == activation_id:
            await self.wakeups.close(member["agent_id"])
        return {"activation_id": activation_id, "released": True}

    async def drain_descendants(
        self, agent_id: str, *, close_members: bool = False
    ) -> list[dict[str, Any]]:
        identities = await self._descendant_ids(agent_id)
        if not identities:
            return []

        async def read(conn: Any) -> list[str]:
            return list(
                (
                    await conn.execute(
                        select(subagent_activations.c.id).where(
                            subagent_activations.c.agent_id.in_(identities),
                            subagent_activations.c.status.in_({"starting", "resident", "closing"}),
                        )
                    )
                ).scalars()
            )

        activation_ids = await self.store.work_read(read)
        if close_members:
            for descendant_id in identities:
                try:
                    desc = await self.repository.get_agent(descendant_id)
                    if desc.get("status") != "closed":
                        await self.repository.close_member(
                            descendant_id, expected_revision=int(desc["revision"]),
                        )
                except ServiceError:
                    pass
        if not activation_ids:
            return []
        return list(
            await asyncio.gather(*(self.dispose(identity) for identity in reversed(activation_ids)))
        )

    async def drain(self) -> list[dict[str, Any]]:
        self._closed = True
        await self.requests.close()
        await self.processes.close()
        await self.wakeups.close()

        async def read(conn: Any) -> tuple[list[str], list[str]]:
            trees = list(
                (
                    await conn.execute(
                        select(subagent_trees.c.id).where(
                            subagent_trees.c.status == "open",
                        )
                    )
                ).scalars()
            )
            activations = list(
                (
                    await conn.execute(
                        select(subagent_activations.c.id).where(
                            subagent_activations.c.status.in_({"starting", "resident", "closing"}),
                        )
                    )
                ).scalars()
            )
            return trees, activations

        trees, activations = await self.store.work_read(read)
        for tree_id in trees:
            await self.repository.close_tree(tree_id, reason="host_shutdown")
        launches = list(self._launches.values())
        if launches:
            await asyncio.gather(*launches, return_exceptions=True)
        if not activations:
            return []
        return list(await asyncio.gather(*(self.dispose(aid) for aid in activations)))
