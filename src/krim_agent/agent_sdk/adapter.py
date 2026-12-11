"""Narrow, in-process SDK probe using the existing executor and RunStore ports.

Agent.loop, ToolRunner, schema validation, tool results, hook events and replay
are owned by ai==0.9.0. This module only adds response admission, ordered host
execution, durable operation lookup and the host's park/stop fences.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal, cast
from uuid import uuid4

import ai
from ai import events, messages
from ai import experimental_telemetry as telemetry
from ai.agents import Context as SDKContext
from ai.agents import HookDeferredException, HookRegistry, ToolRunner, deferred_tool_result
from ai.types.tools import ToolApproval
from ai.types.tools import ToolSpec as SDKToolSpec
from pydantic import JsonValue, ValidationError

from krim_agent.config import DEFAULT_TOOL_PARALLELISM
from krim_agent.contracts import (
    TERMINAL,
    ServiceError,
    ToolObservation,
    encoded,
    fingerprint,
    parse_json,
)
from krim_agent.development.contracts import (
    EnvironmentHandle,
    OperationIdentity,
    OperationReceipt,
    OperationStore,
    RunOwnership,
)
from krim_agent.interaction.contracts import RequestPending
from krim_agent.runtime.contracts import RunStore, settled
from krim_agent.tools.core import Invocation
from krim_agent.tools.executor import Admission, StartupHandoff, ToolContext, ToolExecutor
from krim_agent.tools.input_errors import ToolInputError, blocked_batch_result
from krim_agent.tools.outcomes import VERSION, is_fatal, model_result

from .host import CURRENT_OPERATION, HostExecution, sdk_lifetime
from .media import DEFAULT_MEDIA_LIMITS, MediaLimits, authorize_history
from .response import CompleteResponseProvider

INPUT_TOOLS = frozenset({"ask_user", "exit_plan_mode"})


class ProbeStopped(RuntimeError):
    """Host stop won over SDK continuation."""


@dataclass(frozen=True)
class HostBoundaryStop:
    """Host evidence that this closed tool step ends the current normal Turn."""

    continuation_id: str
    revision: int
    evidence_fingerprint: str


@dataclass(frozen=True)
class HostBoundaryPark:
    """Host evidence that this closed step must await an exact external effect."""

    wait_id: str
    evidence_fingerprint: str


@dataclass(frozen=True)
class ProbeResult:
    status: str
    messages: list[messages.Message]
    events: list[events.AgentEvent]
    boundary_stop: HostBoundaryStop | None = None


@dataclass(frozen=True)
class StepBoundary:
    """Read-only host view at a safe SDK step boundary.

    Delivered after a completed step's assistant and tool-result messages are
    closed in the agent history and before the next model sampling. Never
    delivered for the initial input of a ``run()`` (the host already decided
    it), for a finished response, or while the run parks on a deferred hook;
    on resume, the replayed batch closes first. The host may checkpoint its
    own state here and return already-accepted inbox messages (in order) to
    append before the next request; raising from the callback vetoes the
    next sampling.
    """

    run_id: str
    step: int
    messages: tuple[messages.Message, ...]


StepBoundaryCallback = Callable[
    [StepBoundary],
    Awaitable[
        Sequence[messages.Message] | messages.Message | HostBoundaryStop | HostBoundaryPark | None
    ],
]
StepCommitCallback = Callable[["StepCommit"], Awaitable[None]]
EventCallback = Callable[[events.AgentEvent], Awaitable[None]]
RecoverToolCallback = Callable[[Invocation], Awaitable[JsonValue | None]]


@dataclass(frozen=True)
class StepCommit:
    """A complete model response that passed admission and was committed.

    Delivered once per successful sampling, after the complete-response checks
    and the tool-call checkpoint (if any), before the step's events reach the
    consumer. ``messages`` is the request history the response was formed
    from (including any boundary injections); ``response`` is the accepted
    complete assistant message. Replay iterations never emit it. The host can
    mark notifications attached to these inputs as parent-step committed.
    """

    run_id: str
    step: int
    messages: tuple[messages.Message, ...]
    response: messages.Message


@dataclass
class _Entry:
    invocation: Invocation
    admission: Admission
    identity: OperationIdentity | None
    gate: asyncio.Event
    predecessors: tuple[asyncio.Event, ...] = ()
    input_request: dict[str, Any] | None = None
    startup_gate: asyncio.Lock | None = None
    slot_held: bool = False
    input_error: dict[str, JsonValue] | None = None
    # 会话启动闸门：ordered() 在最新判定前获取；execute() 移交 StartupHandoff
    # 后置 None，executor 在 entered 边界释放。停靠/异常路径由 ordered() 兜底。
    # 锁序不变量：永远先获取 _ExecutionSlots 槽位再获取 startup_gate，绝不持有
    # startup_gate 时等待 slots.enter()，彻底避免并发 AB-BA 死锁。


class _ExecutionSlots:
    """Gate SDK-owned tool tasks with a fair exclusive-call barrier."""

    def __init__(self, width: int, entries: Sequence[_Entry]) -> None:
        self.width = width
        self.entries = tuple(entries)
        self.order = {id(entry): index for index, entry in enumerate(entries)}
        self.condition = asyncio.Condition()
        self.ready = {
            id(entry) for entry in entries if entry.admission.decision == "allow"
        }
        self.active: set[int] = set()

    @staticmethod
    def parallel(entry: _Entry) -> bool:
        return (
            entry.invocation.name not in INPUT_TOOLS
            and entry.admission.spec.concurrency == "parallel"
        )

    async def enter(self, entry: _Entry, check_stop: Callable[[], Awaitable[None]]) -> None:
        key = id(entry)
        async with self.condition:
            self.ready.add(key)
            while True:
                earlier_exclusive = any(
                    id(candidate) in self.ready
                    and self.order[id(candidate)] < self.order[key]
                    and not self.parallel(candidate)
                    for candidate in self.entries
                )
                active_exclusive = any(
                    not self.parallel(next(item for item in self.entries if id(item) == active))
                    for active in self.active
                )
                if self.parallel(entry):
                    admitted = (
                        not active_exclusive
                        and len(self.active) < self.width
                        and not earlier_exclusive
                    )
                else:
                    waiting = sorted(
                        (item for item in self.entries if id(item) in self.ready),
                        key=lambda item: self.order[id(item)],
                    )
                    admitted = not self.active and bool(waiting) and waiting[0] is entry
                if admitted:
                    self.ready.discard(key)
                    self.active.add(key)
                    self.condition.notify_all()
                    return
                try:
                    await asyncio.wait_for(self.condition.wait(), timeout=0.25)
                except TimeoutError:
                    await check_stop()

    async def leave(self, entry: _Entry) -> None:
        async with self.condition:
            self.ready.discard(id(entry))
            self.active.discard(id(entry))
            self.condition.notify_all()

    async def skip(self, entry: _Entry) -> None:
        async with self.condition:
            self.ready.discard(id(entry))
            self.condition.notify_all()


class _OrderedAgent(ai.Agent):
    """Keep SDK's entire loop; wrap only the public resolve dispatch seam."""

    def __init__(self, owner: SDKAdapter, tools: Sequence[ai.AgentTool]) -> None:
        super().__init__(tools=tools)
        self.owner = owner

    def resolve(self, part: Any) -> Any:
        if isinstance(part, Sequence) and not isinstance(part, messages.ToolCallPart):
            return [self.resolve(item) for item in part]
        native = super().resolve(part)
        owner = self.owner
        entry = owner.entries[part.tool_call_id]

        async def ordered() -> events.ToolCallResult:
            try:
                for predecessor in entry.predecessors:
                    await predecessor.wait()
                await owner.check_stop()
                if entry.input_error is not None:
                    if part.cached_result is not None:
                        return cast(events.ToolCallResult, await native())
                    result = await owner.reject_input(entry)
                    result_part = messages.ToolResultPart(
                        tool_call_id=part.tool_call_id, tool_name=part.tool_name,
                        result=result, result_kind="error",
                    )
                    message = messages.Message(role="tool", parts=[result_part])
                    return events.ToolCallResult(message=message, results=message.tool_results)
                if owner.deferred and (
                    owner.deferred.metadata.get("interaction_request_id")
                    or not owner.batch_approvals
                    or entry.admission.decision != "ask"
                ):
                    # Approval prompts may batch, but later effects cannot cross an
                    # unresolved declaration-order barrier.
                    return deferred_tool_result(
                        owner.deferred,
                        tool_call_id=part.tool_call_id,
                        tool_name=part.tool_name,
                    )
                if (
                    owner._slots is not None
                    and part.cached_result is None
                    and entry.admission.decision == "allow"
                ):
                    await owner._slots.enter(entry, owner.check_stop)
                    entry.slot_held = True
                startup_gate = owner.dispatch_gate()
                if startup_gate is not None and part.cached_result is None:
                    # 会话启动闸门：与模式CAS提交同锁排序，覆盖最新判定重读、
                    # 确认决议与started标记交接；entered 后即释放，不持有整段执行。
                    await startup_gate.acquire()
                    entry.startup_gate = startup_gate
                try:
                    if part.cached_result is None and entry.admission.decision != "deny":
                        # 模式热切换可能落在准入与派发之间：队列→实际执行边界按
                        # 最新持久策略重验，不信任冻结 Admission。
                        entry.admission = await owner.revalidate(entry)
                    # BoundToolCall catches ordinary tool exceptions. The wrapper is
                    # outside it so HookDeferredException can become SDK's own
                    # deferred result rather than a generic error result.
                    if entry.admission.decision == "ask" and part.cached_result is None:
                        try:
                            approval = await ai.hook(
                                f"approve_{entry.invocation.call_id}",
                                payload=ToolApproval,
                                metadata={
                                    "tool": part.tool_name,
                                    "call_id": entry.invocation.call_id,
                                },
                                tool_call_id=part.tool_call_id,
                            )
                        except HookDeferredException as error:
                            owner.deferred = error.hook
                            return deferred_tool_result(
                                error.hook,
                                tool_call_id=part.tool_call_id,
                                tool_name=part.tool_name,
                            )
                        await owner.check_stop()
                        entry.admission = replace(
                            entry.admission,
                            approved=approval.granted,
                            decision="ask" if approval.granted else "deny",
                            code=None if approval.granted else "approval_denied",
                        )
                        if approval.granted:
                            if owner._slots is not None and not entry.slot_held:
                                # 保持单调锁序：先释放 startup_gate 再等待槽位，避免 AB-BA 死锁。
                                held_lock, entry.startup_gate = entry.startup_gate, None
                                if held_lock is not None:
                                    held_lock.release()
                                await owner._slots.enter(entry, owner.check_stop)
                                entry.slot_held = True
                                if startup_gate is not None:
                                    await startup_gate.acquire()
                                    entry.startup_gate = startup_gate
                            # 批准回程不覆盖新权限：放行前按当前项目访问重验，
                            # 停靠期间撤权时该调用以 deny 落账，不重放副作用。
                            entry.admission = await owner.revalidate(
                                entry, after_approval=True,
                            )
                    if entry.invocation.name in INPUT_TOOLS and part.cached_result is None:
                        try:
                            result = await owner.execute(entry)
                        except RequestPending as pending:
                            entry.input_request = dict(pending.request)
                            try:
                                await ai.hook(
                                    "input_" + str(pending.request["id"]), payload=ToolApproval,
                                    metadata={
                                        "interaction_request_id": pending.request["id"],
                                        "call_id": entry.invocation.call_id,
                                        "tool": entry.invocation.name,
                                    }, tool_call_id=part.tool_call_id,
                                )
                            except HookDeferredException as error:
                                owner.deferred = error.hook
                                return deferred_tool_result(error.hook,
                                    tool_call_id=part.tool_call_id, tool_name=part.tool_name)
                            raise ServiceError("interaction_pending") from None
                        result_part = messages.ToolResultPart(
                            tool_call_id=part.tool_call_id, tool_name=part.tool_name,
                            result=result, result_kind="json",
                        )
                        message = messages.Message(role="tool", parts=[result_part])
                        return events.ToolCallResult(message=message, results=message.tool_results)
                    resolved = cast(events.ToolCallResult, await native())
                    if any(isinstance(item.result, dict)
                           and item.result.get("outcome_version") == VERSION
                           and item.result.get("status") != "ok"
                           for item in resolved.results):
                        parts = [item.model_copy(update={"result_kind": "error"})
                                 if isinstance(item, messages.ToolResultPart)
                                 and isinstance(item.result, dict)
                                 and item.result.get("outcome_version") == VERSION
                                 and item.result.get("status") != "ok" else item
                                 for item in resolved.message.parts]
                        message = resolved.message.model_copy(update={"parts": parts})
                        return events.ToolCallResult(message=message, results=message.tool_results)
                    return resolved
                finally:
                    startup_lock, entry.startup_gate = entry.startup_gate, None
                    if startup_lock is not None:
                        # execute() 已移交交接单元时为 None；停靠/异常在此兜底释放。
                        startup_lock.release()
            finally:
                if owner._slots is not None:
                    if entry.slot_held:
                        entry.slot_held = False
                        await settled(owner._slots.leave(entry))
                    else:
                        await settled(owner._slots.skip(entry))
                entry.gate.set()

        # The SDK runner deduplicates by this id *within this run only*.
        # Operation identity below is independently allocated and persisted.
        ordered.id = part.tool_call_id  # type: ignore[attr-defined]
        return ordered

    async def loop(self, context: SDKContext) -> AsyncGenerator[events.AgentEvent]:
        """ai 0.9.0's native step loop plus the host boundary between steps.

        The body mirrors ``Agent.loop`` exactly; the only addition runs after
        the previous step's assistant and tool-result messages are closed in
        the context and before the next sampling. ``keep_running`` is
        evaluated first, so a finished response or a deferred-hook park never
        consumes the boundary, and a resumed run's replay iteration closes its
        interrupted batch before this invocation's first boundary. The
        callback runs inside the SDK loop task: it may checkpoint, inject
        accepted inbox messages, or raise to veto the next sampling. Messages
        being sampled are never modified: the injection happens strictly
        outside the ``models.stream`` block, at a structural boundary rather
        than a consumer-timing one.
        """
        owner = self.owner
        boundary = owner.step_boundary
        step_closed = False
        while True:
            if not context.keep_running():
                return
            if step_closed:
                step_closed = False
                if boundary is not None:
                    injected = await boundary(StepBoundary(
                        run_id=owner.run_id, step=owner.step,
                        messages=tuple(context.messages),
                    ))
                    if isinstance(injected, (HostBoundaryStop, HostBoundaryPark)):
                        owner.host_boundary_stop = (
                            injected if isinstance(injected, HostBoundaryStop) else None
                        )
                        owner.host_boundary_park = (
                            injected if isinstance(injected, HostBoundaryPark) else None
                        )
                        return
                    if injected is not None:
                        # A bare Message is accepted for convenience; a pydantic
                        # Message would otherwise iterate into its parts.
                        batch = (
                            [injected] if isinstance(injected, messages.Message)
                            else list(injected)
                        )
                        for message in batch:
                            if not isinstance(message, messages.Message) or message.replay:
                                raise ValueError(
                                    "step boundary may only inject non-replay SDK messages",
                                )
                        context.add(batch)
            async with (
                telemetry.span(telemetry.LoopTurnSpanData()),
                ai.models.stream(context=context) as stream,
                ToolRunner() as tr,
                ai.util.merge(stream, tr.events()) as merged,
            ):
                async for event in merged:
                    yield event

                    if isinstance(event, events.ToolEnd):
                        tool = self.resolve(event.tool_call)
                        tr.schedule(tool)

                context.add(stream.message)
                # This adds the tool message to the history, which
                # also has the effect of causing another turn through
                # the loop.
                context.add(tr.get_tool_message())
                step_closed = True


class SDKAdapter:
    """One host run bridged to the pinned SDK's native loop and ToolRunner.

    Development writes use the existing OperationStore. Other targets use the
    host's durable intent/result events. Neither path re-executes uncertain work.
    Approval replies supplied to run() must already be authorized by the host.
    """

    CHECKPOINT = "sdk-probe-v1"

    def __init__(
        self,
        *,
        store: RunStore,
        operations: OperationStore | None = None,
        executor: ToolExecutor,
        tools: Sequence[ai.AgentTool],
        environment: EnvironmentHandle | None = None,
        ownership: RunOwnership | None = None,
        run_id: str | None = None,
        read_parallelism: int = DEFAULT_TOOL_PARALLELISM,
        batch_approvals: bool = False,
        fail_on_tool_error: bool = False,
        read_result: Callable[[str], Awaitable[JsonValue]],
        approval_request: Callable[[Invocation, float | None], Awaitable[dict[str, JsonValue]]],
        host: HostExecution | None = None,
        authorize_media: Callable[[messages.FilePart], Awaitable[None]] | None = None,
        media_limits: MediaLimits = DEFAULT_MEDIA_LIMITS,
        startup_gate: Callable[[], asyncio.Lock | None] | None = None,
        step_boundary: StepBoundaryCallback | None = None,
        on_step_commit: StepCommitCallback | None = None,
        on_event: EventCallback | None = None,
        max_events: int | None = None,
        recover_tool: RecoverToolCallback | None = None,
    ) -> None:
        if operations is not None:
            if (environment is None or ownership is None
                    or environment.owner_id != ownership.owner_id):
                raise ValueError("environment ownership mismatch")
            if run_id is not None and run_id != ownership.run_id:
                raise ValueError("run ownership mismatch")
            run_id = ownership.run_id
        elif environment is not None or ownership is not None or host is None:
            raise ValueError("generic SDK runs require a host and no development identity")
        if not run_id or read_parallelism < 1:
            raise ValueError("missing run or invalid read parallelism")
        if max_events is not None and (type(max_events) is not int or max_events < 1):
            raise ValueError("invalid event retention")
        self._run_id = run_id
        self.read_parallelism = read_parallelism
        self.batch_approvals = batch_approvals
        self.fail_on_tool_error = fail_on_tool_error
        self.batch_expires: float | None = None
        self.store, self.operations, self.executor = store, operations, executor
        self.environment, self.ownership = environment, ownership
        self.read_result = read_result
        self.approval_request = approval_request
        self.host = host
        self.startup_gate = startup_gate
        # Host-safe seams between complete steps: the boundary callback runs
        # before the next sampling (never for the initial input), on_step_commit
        # reports each accepted complete response, on_event mirrors every
        # delivered event in real time, and max_events bounds only the events
        # retained in ProbeResult. All default to the previous single-agent
        # behavior.
        self.step_boundary, self.on_step_commit = step_boundary, on_step_commit
        self.host_boundary_stop: HostBoundaryStop | None = None
        self.host_boundary_park: HostBoundaryPark | None = None
        self.on_event, self.max_events = on_event, max_events
        # 失联恢复缝：generic event ledger 围栏命中（intent/失败 tool_end 且无旧
        # ok）时，先问宿主的持久接受回执（domain 只查 spawn/send/Team 已接受
        # 记录、不执行）。有回执回填真实 ok 观测并补 tool_end；None 维持
        # facts_corrupt。默认 None 保持原行为；restore 同步方法不联网。
        self.recover_tool = recover_tool
        self.authorize_media, self.media_limits = authorize_media, media_limits
        self.entries: dict[str, _Entry] = {}
        self._slots: _ExecutionSlots | None = None
        self.replies: dict[str, bool] = {}
        self.denial_feedback: dict[str, str] = {}
        self.deferred: messages.HookPart[Any] | None = None
        self.step = 0
        self.failure: Exception | None = None
        descriptors = executor.registry.schemas()
        self.tool_fingerprint = fingerprint(descriptors)
        schemas = {str(item["name"]): item["input_schema"] for item in descriptors}
        specs = {spec.name: spec for spec, _ in executor.registry._frozen}
        bridged: list[ai.AgentTool] = []
        for tool in tools:
            spec = specs.get(tool.name)
            if spec is None:
                raise ServiceError("unknown_tool")

            async def invoke(**kwargs: Any) -> JsonValue:
                # The SDK has validated kwargs; the host's strict admission was
                # already applied to the entire response before dispatch.
                call = ai.current_tool_call()
                try:
                    return await self.execute(self.entries[call.id])
                except Exception as error:
                    self.failure = error
                    raise

            # Reuse the existing schema rather than nesting parameters or
            # generating another model-visible command/tool vocabulary.
            declaration = tool.tool.model_copy(
                update={
                    "spec": SDKToolSpec(
                        description=spec.description or None,
                        params=cast(dict[str, Any], schemas[tool.name]),
                    ),
                    "require_approval": False,
                }
            )
            bridged.append(replace(tool, fn=invoke, tool=declaration, validator=spec.parameters))
        executor.registry.assert_current()
        if len({tool.name for tool in bridged}) != len(bridged):
            raise ValueError("duplicate tool registration")
        self.tool_names = frozenset(tool.name for tool in bridged)
        self.agent = _OrderedAgent(self, bridged)

    @property
    def run_id(self) -> str:
        return self._run_id

    def dispatch_gate(self) -> asyncio.Lock | None:
        """当前调用的会话启动闸门；非会话运行无执行模式，不设闸门。"""
        return self.startup_gate() if self.startup_gate is not None else None

    async def check_stop(self) -> None:
        if self.host is not None:
            self.host.context.assert_target_current()
            if self.host.context.scope is not None:
                self.host.context.scope.check()
        if self.failure is not None:
            raise self.failure
        snapshot = await self.store.snapshot(self.run_id)
        if snapshot.run.stop_requested or snapshot.run.status in TERMINAL:
            raise ProbeStopped("run stopped")

    def context(self) -> ToolContext:
        async def emit(kind: str, data: dict[str, JsonValue]) -> Any:
            if kind == "tool_intent":
                await self.check_stop()
            event = (await self.host.context.emit(kind, data) if self.host is not None
                     else await self.store.append(self.run_id, kind, data))
            if kind == "tool_intent":
                await self.check_stop()
            return event

        async def unexpected_approval(
            invocation: Invocation, timeout_seconds: float | None,
        ) -> bool:
            raise RuntimeError("approval must pass through SDK hook before execution")

        if self.host is not None:
            return replace(self.host.context, emit=emit, approve=unexpected_approval)
        return ToolContext(emit=emit, approve=unexpected_approval, timeout=5.0)

    def order(self, entries: Sequence[_Entry]) -> None:
        """Fence SDK tasks by declaration; the gate never creates or schedules tasks."""
        self._slots = _ExecutionSlots(self.read_parallelism, entries)
        prior_exclusive: list[asyncio.Event] = []
        for entry in entries:
            entry.predecessors = tuple(prior_exclusive)
            is_parallel = (
                self._slots.parallel(entry) and entry.admission.decision != "ask"
            )
            if entry.admission.decision != "deny" and not is_parallel:
                # A pending approval is a barrier but never owns an execution slot.
                prior_exclusive.append(entry.gate)

    async def revalidate(self, entry: _Entry, *, after_approval: bool = False) -> Admission:
        """队列→实际执行边界（及批准回程后）的会话策略重验（ADR-0015 热切换）。

        冻结 Admission 只保留参数与工具绑定事实；确认语义每次从权威存储
        重读。规则：
        - 冻结 deny（用户拒绝/取消、项目拒绝）永不因模式切换复活；
        - 最新判定 deny：停靠期间的撤权/规则变化硬否决未启动调用，
          也覆盖刚获得的批准；
        - 最新判定 ask：未获批的调用改走确认停靠，已批准的按批准放行；
        - 最新判定 allow 且原为待批：模式热切换放行，先记录独立的
          execution_policy_allow 事件（不伪记用户 approval_reply）再执行，
          已有用户批复的调用仍走原批复决议，不重复记录。
        """
        admission = entry.admission
        if admission.decision == "deny":
            return admission
        scope = self.host.context.scope if self.host is not None else None
        fresh = await self.executor.redecide(entry.invocation, admission.spec, scope)
        if fresh == "deny":
            return replace(admission, decision="deny", code="permission_denied")
        if after_approval:
            return admission
        if fresh == "ask":
            if admission.approved:
                return admission
            return replace(admission, decision="ask", code=None)
        if (admission.decision == "ask" and not admission.approved
                and entry.invocation.call_id not in self.replies):
            await self.store.append(
                self.run_id,
                "execution_policy_allow",
                {
                    "call_id": entry.invocation.call_id,
                    "span_id": entry.invocation.span_id,
                    "step_index": entry.invocation.step_index,
                    "name": entry.invocation.name,
                    "tool_hash": entry.invocation.tool_hash,
                    "arguments_hash": fingerprint(parse_json(entry.invocation.arguments_json)),
                    "reason": "session_mode",
                },
                event_id="execution-policy-allow:" + entry.invocation.call_id,
            )
            return replace(admission, decision="allow", code=None)
        return admission

    async def prepare(self, calls: Sequence[messages.ToolCallPart]) -> None:
        await self.check_stop()
        self.step = self.host.model_step() if self.host is not None else self.step + 1
        prepared: dict[str, _Entry] = {}
        self.batch_expires = None
        for call in calls:
            if call.tool_call_id in self.entries:
                raise ValueError("provider reused a call id")
            if call.tool_name not in self.tool_names:
                if self.operations is None:
                    raise ServiceError("unknown_tool")
                raise ValueError("tool is not exposed to this agent")
            # Resolve every name and strict argument set before releasing even
            # the first ToolEnd to Agent's eager dispatcher.
            spec = self.executor.registry.get(call.tool_name)
            args = parse_json(call.tool_args)
            if not isinstance(args, dict):
                raise ValueError("tool arguments must be an object")
            invocation = Invocation(
                run_id=self.run_id,
                call_id=f"call-{uuid4().hex}",
                span_id=f"span-{uuid4().hex}",
                step_index=self.step,
                name=call.tool_name,
                arguments_json=encoded(args),
                tool_hash=spec.fingerprint,
                provider_call_id=call.tool_call_id,
            )
            context = self.context()
            input_error = None
            try:
                admission = await self.executor.admit(
                    invocation, context, timeout_seconds=context.timeout,
                )
            except ToolInputError as error:
                # Only schema validation before hooks/policy/dispatch is recoverable.
                # Binding, authorization, hook, cancellation and storage errors still fail closed.
                admission = Admission(spec, None, "deny", code="invalid_input")
                input_error = error.details
            prepared[call.tool_call_id] = _Entry(
                invocation, replace(admission, start_emitted=True), None,
                asyncio.Event(), input_error=input_error,
            )
        invalid_batch = any(entry.input_error is not None for entry in prepared.values())
        for entry in prepared.values():
            if invalid_batch:
                if entry.input_error is None and entry.admission.decision != "deny":
                    entry.input_error = blocked_batch_result()
                    entry.admission = replace(
                        entry.admission, decision="deny", code="batch_not_executed",
                    )
            if (entry.input_error is None and entry.admission.spec.risk != "read"
                    and self.operations is not None and entry.invocation.name not in INPUT_TOOLS):
                assert self.environment is not None and self.ownership is not None
                entry.identity = OperationIdentity(
                    operation_id=f"op-{uuid4().hex}",
                    call_id=entry.invocation.call_id,
                    environment=self.environment, ownership=self.ownership,
                    request_digest=fingerprint({
                        "name": entry.invocation.name,
                        "args": parse_json(entry.invocation.arguments_json),
                        "tool_hash": entry.invocation.tool_hash,
                    }),
                )
        self.executor.registry.assert_current()
        await self.check_stop()
        self.order(list(prepared.values()))
        # Full-response validation still precedes every executable call. Invalid
        # batches receive paired pre-dispatch failures, never partial side effects.
        for entry in prepared.values():
            await self.store.append(
                self.run_id,
                "tool_start",
                ToolObservation(
                    call_id=entry.invocation.call_id,
                    provider_call_id=entry.invocation.provider_call_id,
                    name=entry.invocation.name, step_index=entry.invocation.step_index,
                    span_id=entry.invocation.span_id,
                    arguments=cast(dict[str, JsonValue],
                                   parse_json(entry.invocation.arguments_json)),
                    status="unknown", decision=entry.admission.decision,
                    executor_started=False, result_available=False,
                    code=entry.admission.code,
                ).model_dump(mode="json"),
            )
        self.entries.update(prepared)
        await self.check_stop()

    async def reject_input(self, entry: _Entry) -> dict[str, JsonValue]:
        """Record a known pre-dispatch failure without invoking SDK validation or a tool."""
        await self.check_stop()
        self.executor.registry.assert_current()
        if entry.input_error is None or entry.identity is not None:
            raise ServiceError("facts_corrupt")
        invocation = entry.invocation
        observation = ToolObservation(
            call_id=invocation.call_id, provider_call_id=invocation.provider_call_id,
            span_id=invocation.span_id, step_index=invocation.step_index,
            name=invocation.name,
            arguments=cast(dict[str, JsonValue], parse_json(invocation.arguments_json)),
            status="failed", decision="deny", executor_started=False,
            result_available=True, value=entry.input_error,
            code=cast(str, entry.input_error["code"]),
        )
        # A checkpoint may precede this write, or already contain its result.
        # Reuse only the exact persisted observation; never dispatch on replay.
        snapshot = await self.store.snapshot(self.run_id)
        prior = [event for event in getattr(snapshot, "events", ())
                 if event.data.get("call_id") == invocation.call_id
                 and event.kind in {"tool_intent", "tool_end"}]
        if prior:
            if (len(prior) != 1 or prior[0].kind != "tool_end"
                    or prior[0].data != observation.model_dump(mode="json")):
                raise ServiceError("facts_corrupt")
        else:
            await self.context().emit("tool_end", observation.model_dump(mode="json"))
        await self.check_stop()
        return observation.model_dump(mode="json", exclude={"arguments"})

    async def execute(self, entry: _Entry) -> JsonValue:
        await self.check_stop()
        handoff_gate, entry.startup_gate = entry.startup_gate, None
        handoff = StartupHandoff(handoff_gate) if handoff_gate is not None else None
        identity = entry.identity
        input_intent = None
        if identity is not None and entry.admission.decision != "deny":
            assert self.operations is not None
            receipt = await self.operations.lookup(identity)
            if receipt is None:
                await self.check_stop()
                admission = await self.operations.admit(identity)
                receipt = admission.receipt
                execute = admission.execute
            else:
                execute = False
            if receipt.identity != identity:
                raise ValueError("operation receipt binding changed")
            if not execute:
                if receipt.result_ref is not None:
                    raw = (await self.host.read_receipt(receipt) if self.host is not None
                           else await self.read_result(receipt.result_ref))
                    observed = self._validate_result(entry, raw)
                    return self._model_result(observed)
                # tool_end commits before the operation's result reference. A
                # crash between them repairs only that reference, never dispatch.
                snapshot = await self.store.snapshot(self.run_id)
                prior = [event for event in getattr(snapshot, "events", ())
                         if event.kind == "tool_end"
                         and event.data.get("call_id") == entry.invocation.call_id]
                if prior:
                    observed = self._validate_result(entry, prior[-1].data)
                else:
                    invocation = entry.invocation
                    observed = ToolObservation(
                        call_id=invocation.call_id,
                        provider_call_id=invocation.provider_call_id,
                        span_id=invocation.span_id, step_index=invocation.step_index,
                        name=invocation.name,
                        arguments=cast(dict[str, JsonValue],
                                       parse_json(invocation.arguments_json)),
                        status="unknown", executor_started=None, result_available=None,
                        value={"operation_id": identity.operation_id, "state": receipt.state},
                        code="operation_not_replayed", decision=entry.admission.decision,
                        outcome_version=VERSION, failure_origin="tool",
                        failure_disposition="model_continue",
                    )
                    await self.context().emit("tool_end", observed.model_dump(mode="json"))
                await self.operations.save_receipt(self._receipt(identity, observed))
                await self.check_stop()
                return self._model_result(observed)
            await self.check_stop()
        if self.operations is None or entry.invocation.name in INPUT_TOOLS:
            # The existing event ledger is the operation fence for non-development
            # targets. An intent or any terminal observation forbids dispatch on
            # resume, including an executor that crashed before recording output.
            snapshot = await self.store.snapshot(self.run_id)
            prior = [event for event in snapshot.events
                     if event.data.get("call_id") == entry.invocation.call_id
                     and event.kind in {"tool_intent", "tool_end"}]
            if prior:
                last = prior[-1]
                if last.kind == "tool_end":
                    observed = ToolObservation.model_validate(last.data)
                    if (observed.name != entry.invocation.name
                            or observed.provider_call_id != entry.invocation.provider_call_id
                            or observed.step_index != entry.invocation.step_index):
                        raise ServiceError("facts_corrupt")
                    observed = self._validate_result(entry, last.data)
                    if (observed.status == "ok" and observed.result_available is True
                            or observed.outcome_version == VERSION):
                        return self._model_result(observed)
                if entry.invocation.name not in INPUT_TOOLS:
                    # 已 started（intent/失败 tool_end）且拿不回旧 ok：先查宿主
                    # 持久回执；不重派副作用，不白名单普通工具。
                    recovered = await self._recover_started(entry, prior)
                    if recovered is not None:
                        return recovered
                    raise ServiceError("facts_corrupt")
                intents = [event for event in prior if event.kind == "tool_intent"]
                if entry.invocation.name in INPUT_TOOLS and intents:
                    if len(intents) != 1:
                        raise ServiceError("facts_corrupt")
                    invocation = entry.invocation
                    starts = [event for event in snapshot.events
                              if event.kind == "tool_start"
                              and event.data.get("call_id") == invocation.call_id]
                    if (len(starts) != 1
                            or starts[0].data.get("name") != invocation.name
                            or starts[0].data.get("provider_call_id") != invocation.provider_call_id
                            or starts[0].data.get("span_id") != invocation.span_id
                            or starts[0].data.get("step_index") != invocation.step_index):
                        raise ServiceError("facts_corrupt")
                    input_intent = intents[0]
        if self.operations is None and entry.admission.decision == "deny":
            # A denied legacy batch item never entered execute/wrap. Preserve
            # that boundary, including an explicit rejected approval observation.
            invocation = entry.invocation
            observation = ToolObservation(
                call_id=invocation.call_id, provider_call_id=invocation.provider_call_id,
                span_id=invocation.span_id, step_index=invocation.step_index,
                name=invocation.name,
                arguments=cast(dict[str, JsonValue], parse_json(invocation.arguments_json)),
                status="denied", executor_started=False, result_available=False,
                decision="ask" if entry.admission.code == "approval_denied" else "deny",
                code=entry.admission.code or "permission_denied",
            )
            await self.context().emit("tool_end", observation.model_dump(mode="json"))
            await self.check_stop()
            payload = observation.model_dump(mode="json")
            if observation.code == "approval_denied":
                feedback = self.denial_feedback.get(observation.call_id)
                if feedback:
                    payload["user_feedback"] = feedback
            return payload
        slots = self._slots
        acquired_here = False
        needs_slot = entry.admission.decision != "deny" and not entry.slot_held
        if needs_slot:
            if slots is None:
                raise ValueError("tool execution has no response admission gate")
            # 兜底防御：直接调用 execute() 时若持有 startup_gate，先释放再等槽位。
            reacquire_lock: asyncio.Lock | None = None
            if handoff is not None and handoff.gate is not None:
                reacquire_lock, handoff.gate = handoff.gate, None
                reacquire_lock.release()
            await slots.enter(entry, self.check_stop)
            acquired_here = True
            if reacquire_lock is not None:
                await reacquire_lock.acquire()
                handoff = StartupHandoff(reacquire_lock)
        token = CURRENT_OPERATION.set(identity)
        try:
            await self.check_stop()
            dispatch_context = self.context()
            if input_intent is not None:
                original_emit = dispatch_context.emit
                saved_intent = input_intent

                async def resume_input_emit(kind: str, data: dict[str, JsonValue]) -> Any:
                    if kind == "tool_intent":
                        await self.check_stop()
                        if data != saved_intent.data:
                            raise ServiceError("facts_corrupt")
                        return saved_intent
                    return await original_emit(kind, data)

                # A parked input resumes the same tool invocation, not a new
                # dispatch. Keep its original intent and strict event pairing.
                dispatch_context = replace(dispatch_context, emit=resume_input_emit)
            if handoff is not None:
                dispatch_context = replace(dispatch_context, startup_gate=handoff)
            observation = await self.executor.execute(
                entry.invocation, dispatch_context, entry.admission,
            )
        finally:
            CURRENT_OPERATION.reset(token)
            try:
                if handoff is not None and handoff.gate is not None:
                    # executor 未到达 entered 边界（lookup 短路/前置异常）：兜底释放。
                    unreleased, handoff.gate = handoff.gate, None
                    unreleased.release()
            finally:
                if acquired_here and slots is not None:
                    await settled(slots.leave(entry))
        # Existing RunStore tool_end is the result record; the C0 receipt stores
        # only its reference. A crash before this receipt leaves accepted/unknown,
        # which lookup will not dispatch again.
        if identity is not None and entry.admission.decision != "deny":
            assert self.operations is not None
            await self.operations.save_receipt(self._receipt(identity, observation))
        await self.check_stop()
        return self._model_result(observation)

    def _model_result(self, observation: ToolObservation) -> dict[str, JsonValue]:
        if observation.outcome_version == VERSION:
            fatal = is_fatal(observation)
        else:
            fatal = (self.fail_on_tool_error and observation.status != "ok"
                     and observation.decision != "deny")
        if fatal:
            raise ServiceError(observation.code or "tool_error")
        result = model_result(observation)
        if observation.code == "approval_denied":
            feedback = self.denial_feedback.get(observation.call_id)
            if feedback:
                result["user_feedback"] = feedback
        return result

    @staticmethod
    def _receipt(identity: OperationIdentity, observed: ToolObservation) -> OperationReceipt:
        # A failed invocation is a recorded result even when its filesystem
        # effects remain unknown. Referencing that result permits readback only.
        state: Literal["completed", "cancelled", "failed", "unknown"] = (
                 "completed" if observed.status == "ok" else "cancelled"
                 if observed.status == "cancelled" else "failed"
                 if observed.executor_started is False or observed.result_available is True
                 else "unknown")
        return OperationReceipt(identity=identity, state=state,
                                result_ref=observed.call_id, error_code=observed.code)

    @staticmethod
    def _validate_result(entry: _Entry, raw: JsonValue) -> ToolObservation:
        try:
            observed = ToolObservation.model_validate(raw)
        except (ValidationError, TypeError, ValueError):
            raise ServiceError("facts_corrupt") from None
        invocation = entry.invocation
        if (observed.call_id != invocation.call_id
                or observed.name != invocation.name
                or observed.provider_call_id != invocation.provider_call_id
                or observed.step_index != invocation.step_index
                or observed.span_id != invocation.span_id
                or observed.arguments != parse_json(invocation.arguments_json)):
            raise ServiceError("facts_corrupt")
        return observed

    async def _recover_started(
        self, entry: _Entry, prior: list[Any],
    ) -> dict[str, JsonValue] | None:
        """Backfill a started-but-resultless call from the host's receipts.

        Only reached on the event-ledger fence when the old ok result cannot be
        replayed. The host answers from accepted control records only (never by
        executing anything); a receipt becomes a real ok observation plus the
        missing tool_end without re-dispatching the tool. None keeps the
        facts_corrupt fence. Denials and complete ok results are never rewritten.
        """
        if self.recover_tool is None:
            return None
        if prior and prior[-1].kind == "tool_end":
            observed = ToolObservation.model_validate(prior[-1].data)
            if observed.status == "denied" or (
                observed.status == "ok" and observed.result_available is True
            ):
                return None
        receipt = await self.recover_tool(entry.invocation)
        if receipt is None:
            return None
        observation = ToolObservation(
            call_id=entry.invocation.call_id,
            provider_call_id=entry.invocation.provider_call_id,
            span_id=entry.invocation.span_id, step_index=entry.invocation.step_index,
            name=entry.invocation.name,
            arguments=cast(dict[str, JsonValue], parse_json(entry.invocation.arguments_json)),
            status="ok", executor_started=True, result_available=True,
            value=receipt, code=None, decision=entry.admission.decision,
        )
        await self.context().emit("tool_end", observation.model_dump(mode="json"))
        await self.check_stop()
        return observation.model_dump(mode="json")

    async def prepare_input(self, history: Sequence[messages.Message]) -> list[messages.Message]:
        await self.check_stop()
        prepared = await authorize_history(history, self.authorize_media, self.media_limits)
        await self.check_stop()
        return prepared

    async def commit_response(
        self,
        history: list[messages.Message],
        complete: messages.Message,
    ) -> None:
        if complete.tool_calls:
            checkpoint = self.checkpoint([*history, complete])
            await self.store.write_checkpoint(
                self.run_id, checkpoint,
                fingerprint(checkpoint) if self.host is not None else self.tool_fingerprint,
            )
        if self.on_step_commit is not None:
            # Only reached for a validated complete response; replay iterations
            # bypass the provider and therefore never re-emit a commit.
            await self.on_step_commit(StepCommit(
                run_id=self.run_id, step=self.step,
                messages=tuple(history), response=complete,
            ))
        await self.check_stop()

    def checkpoint(self, history: Sequence[messages.Message]) -> dict[str, Any]:
        return {
            "format": self.CHECKPOINT if self.operations is not None else "sdk-host-v2",
            "run_id": self.run_id,
            "response_complete": True,
            "tool_fingerprint": self.tool_fingerprint,
            "environment": self.environment.model_dump(mode="json") if self.environment else None,
            "ownership": self.ownership.model_dump(mode="json") if self.ownership else None,
            "step": self.step,
            "budget_remaining": self.host.budget.remaining if self.host is not None else None,
            "host_state": self.host.checkpoint_state() if self.host is not None else None,
            "messages": [message.model_dump(mode="json") for message in history],
            "entries": {
                call_id: {
                    "invocation": asdict(entry.invocation),
                    "identity": entry.identity.model_dump(mode="json") if entry.identity else None,
                    "decision": entry.admission.decision,
                    "code": entry.admission.code,
                    "input_request": entry.input_request,
                    **({"input_error": entry.input_error} if entry.input_error is not None else {}),
                }
                for call_id, entry in self.entries.items()
            },
        }

    def restore(
        self, checkpoint: dict[str, Any], stored_fingerprint: str
    ) -> list[messages.Message]:
        if (
            checkpoint.get("format") != (
                self.CHECKPOINT if self.operations is not None else "sdk-host-v2"
            )
            or checkpoint.get("run_id", self.run_id) != self.run_id
            or checkpoint.get("response_complete") is not True
            or checkpoint.get("tool_fingerprint", self.tool_fingerprint) != self.tool_fingerprint
            or stored_fingerprint != (
                fingerprint(checkpoint) if self.host is not None else self.tool_fingerprint
            )
            or checkpoint.get("environment") != (
                self.environment.model_dump(mode="json") if self.environment else None
            )
            or checkpoint.get("ownership") != (
                self.ownership.model_dump(mode="json") if self.ownership else None
            )
        ):
            raise ValueError("checkpoint binding changed")
        self.step = checkpoint["step"]
        if self.host is not None:
            state = checkpoint.get("host_state")
            if not isinstance(state, dict):
                raise ValueError("checkpoint lost host counters")
            self.host.restore_state(state)
        self.entries.clear()
        for call_id, item in checkpoint["entries"].items():
            invocation = Invocation(**item["invocation"])
            spec = self.executor.registry.get(invocation.name)
            if spec.fingerprint != invocation.tool_hash or invocation.run_id != self.run_id:
                raise ValueError("tool binding changed")
            input_error = item.get("input_error")
            parsed = None
            try:
                parsed = spec.parameters.model_validate(
                    parse_json(invocation.arguments_json), strict=True,
                )
            except ValidationError as error:
                expected = ToolInputError(error, spec.parameters.model_json_schema()).details
                if input_error != expected:
                    raise ValueError("checkpoint input rejection changed") from None
            else:
                if input_error is not None and input_error != blocked_batch_result():
                    raise ValueError("checkpoint input rejection changed")
            if input_error is not None and (
                item["decision"] != "deny" or item["code"] != input_error.get("code")
            ):
                raise ValueError("checkpoint input rejection binding changed")
            identity = (
                OperationIdentity.model_validate(item["identity"]) if item["identity"] else None
            )
            if (input_error is None and spec.risk != "read" and self.operations is not None
                    and spec.name not in INPUT_TOOLS) != (identity is not None):
                raise ValueError("checkpoint lost operation identity")
            if identity is not None and (
                identity.environment != self.environment
                or identity.ownership != self.ownership
                or identity.call_id != invocation.call_id
                or identity.request_digest
                != fingerprint(
                    {
                        "name": invocation.name,
                        "args": parse_json(invocation.arguments_json),
                        "tool_hash": spec.fingerprint,
                    }
                )
            ):
                raise ValueError("checkpoint operation binding changed")
            admission = Admission(spec, parsed, item["decision"], item["code"], start_emitted=True)
            self.entries[call_id] = _Entry(
                invocation, admission, identity, asyncio.Event(),
                input_request=item.get("input_request"), input_error=input_error,
            )
        history = [messages.Message.model_validate(item) for item in checkpoint["messages"]]
        # Only the final incomplete assistant batch will be replayed by the SDK.
        pending: set[str] = set()
        for message in history[-2:]:
            if message.role != "assistant":
                continue
            for part in message.tool_calls:
                entry = self.entries.get(part.tool_call_id)
                if (
                    entry is None
                    or entry.invocation.name != part.tool_name
                    or parse_json(entry.invocation.arguments_json) != parse_json(part.tool_args)
                ):
                    raise ValueError("checkpoint message binding changed")
                pending.add(part.tool_call_id)
        self.order([entry for call_id, entry in self.entries.items() if call_id in pending])
        for call_id, entry in self.entries.items():
            if call_id not in pending:
                entry.gate.set()
        return history

    async def append_input_request(self, hook: messages.HookPart[Any]) -> None:
        entry = self.entries.get(hook.tool_call_id or "")
        if entry is None or entry.invocation.name not in INPUT_TOOLS:
            raise ServiceError("facts_corrupt")
        request = entry.input_request
        if (not isinstance(request, dict)
                or request.get("id") != hook.metadata.get("interaction_request_id")
                or request.get("run_id") != self.run_id
                or hook.metadata.get("call_id") != entry.invocation.call_id
                or hook.metadata.get("tool") != entry.invocation.name):
            raise ServiceError("facts_corrupt")
        await self.check_stop()
        await self.store.append(self.run_id, "user_input_request", {
            "request_id": request["id"], "hook_id": hook.hook_id,
            "call_id": entry.invocation.call_id, "name": entry.invocation.name,
            "request": request,
        }, event_id="user-input:" + str(request["id"]))
        await self.check_stop()

    async def append_approval_request(self, hook: messages.HookPart[Any]) -> None:
        """Use the host's existing approval event and verify its invocation binding."""
        entry = self.entries.get(hook.tool_call_id or "")
        if entry is None:
            raise ValueError("approval hook binding changed")
        invocation = entry.invocation
        if (
            hook.metadata.get("call_id") != invocation.call_id
            or hook.metadata.get("tool") != invocation.name
        ):
            raise ValueError("approval hook binding changed")
        await self.check_stop()
        remaining = self.host.budget.remaining if self.host is not None else None
        data = await self.approval_request(invocation, remaining)
        expires_at = data.get("expires_at") if isinstance(data, dict) else None
        batch_window = self.context().approval_timeout
        if self.batch_approvals and isinstance(expires_at, (float, int)):
            if self.batch_expires is None:
                # 无产品倒计时（approval_timeout=None）时只收敛同一批准回程内
                # 的既有expires；两者皆无则保持None，批复/取消是唯一定稿路径。
                self.batch_expires = (
                    min(expires_at, time.time() + batch_window)
                    if isinstance(batch_window, (int, float))
                    and not isinstance(batch_window, bool)
                    else expires_at
                )
            data["expires_at"] = min(expires_at, self.batch_expires)
        expected = {
            "run_id": invocation.run_id,
            "call_id": invocation.call_id,
            "step_index": invocation.step_index,
            "name": invocation.name,
            "tool_hash": invocation.tool_hash,
            "arguments_hash": fingerprint(parse_json(invocation.arguments_json)),
        }
        if not isinstance(data, dict) or any(
            data.get(key) != value for key, value in expected.items()
        ):
            raise ValueError("approval request binding changed")
        if fingerprint(data.get("arguments")) != expected["arguments_hash"]:
            raise ValueError("approval request arguments changed")
        expires = data.get("expires_at")
        # expires_at=None 表示该请求不带产品倒计时，只按用户批复与取消定稿。
        expiry_valid = expires is None or (
            isinstance(expires, (int, float))
            and not isinstance(expires, bool)
            and math.isfinite(expires)
        )
        if (
            not isinstance(data.get("request_id"), str)
            or not data["request_id"]
            or not expiry_valid
            or "budget_remaining" not in data
        ):
            raise ValueError("incomplete host approval request")
        await self.check_stop()
        await self.store.append(
            self.run_id,
            "approval_request",
            {
                **data,
                "hook_id": hook.hook_id,
            },
        )
        await self.check_stop()

    async def run(
        self,
        model: ai.Model,
        history: list[messages.Message] | None = None,
        *,
        resume: bool = False,
        replies: Mapping[str, bool] | None = None,
        resume_input: list[messages.Message] | None = None,
    ) -> ProbeResult:
        """Run the SDK, deferring approval to a durable checkpoint when necessary.

        replies map *host call IDs* to pre-authorized decisions. The application
        must use its existing reply_approval binding/expiry checks before here.
        """
        await self.check_stop()
        self.host_boundary_stop = None
        self.host_boundary_park = None
        if resume:
            saved = await self.store.read_checkpoint(self.run_id)
            if saved is None:
                raise ValueError("missing checkpoint")
            history = self.restore(*saved)
            if self.host is None:
                await self.store.set_running(self.run_id)
            elif (await self.store.snapshot(self.run_id)).run.status != "running":
                raise ProbeStopped("host has not claimed the run")
        if history is None:
            raise ValueError("missing history")
        if resume_input:
            if not resume or any(message.replay for message in resume_input):
                raise ValueError("host resume input requires a restored checkpoint")
            history = [*history, *resume_input]
        # SDK replay bypasses the provider; authorize before entering Agent.run
        # as well as at each real model request. No checkpoint implies permission.
        history = await self.prepare_input(history)
        self.deferred = None
        # 用户批复是派发重验的边界：已有批复的调用不因模式切换被重判放行。
        self.replies = {str(call_id): bool(granted) for call_id, granted in (replies or {}).items()}
        self.denial_feedback = {}
        registry = HookRegistry()
        for call_id, granted in (replies or {}).items():
            ai.resolve_hook(f"approve_{call_id}", {"granted": granted}, registry=registry)
        snapshot = await self.store.snapshot(self.run_id)
        for event in getattr(snapshot, "events", ()):
            if event.kind == "user_input_reply":
                ai.resolve_hook("input_" + str(event.data["request_id"]),
                                {"granted": True}, registry=registry)
            elif event.kind == "approval_reply":
                reply_data = event.data.get("reply")
                if isinstance(reply_data, dict) and reply_data.get("allow") is False:
                    denied_call_id = reply_data.get("call_id")
                    feedback = reply_data.get("feedback")
                    if (
                        isinstance(denied_call_id, str)
                        and isinstance(feedback, str)
                        and feedback.strip()
                    ):
                        self.denial_feedback[denied_call_id] = feedback.strip()
        model = ai.Model(
            id=model.id,
            provider=CompleteResponseProvider(
                model,
                self.prepare,
                commit=self.commit_response,
                guard=self.check_stop,
                prepare_input=self.prepare_input,
            ),
        )
        # The outlet is real time and independent of retention: on_event sees
        # every delivered event in order, while max_events only bounds how
        # many of them ProbeResult keeps (most recent; None keeps all).
        retained: list[events.AgentEvent] | deque[events.AgentEvent] = (
            deque(maxlen=self.max_events) if self.max_events is not None else []
        )
        async with sdk_lifetime(), self.agent.run(model, history, hook_registry=registry) as stream:
            async for event in stream:
                if self.on_event is not None:
                    await self.on_event(event)
                retained.append(event)
                if isinstance(event, events.HookEvent) and event.hook.status == "pending":
                    if event.hook.metadata.get("interaction_request_id"):
                        await self.append_input_request(event.hook)
                    else:
                        await self.append_approval_request(event.hook)
                    ai.defer_hook(event.hook, registry=registry)
            current = list(stream.messages)
        collected = list(retained)
        await self.check_stop()
        if self.deferred is not None:
            checkpoint = self.checkpoint(current)
            await self.store.write_checkpoint(
                self.run_id, checkpoint,
                fingerprint(checkpoint) if self.host is not None else self.tool_fingerprint,
            )
            if self.host is None and not await self.store.set_awaiting(self.run_id):
                raise ProbeStopped("stop won awaiting transition")
            await self.check_stop()
            return ProbeResult("awaiting", current, collected)
        if self.host_boundary_park is not None:
            # The host callback already wrote the canonical checkpoint bound to
            # its wait marker; replay reads it without re-executing the batch.
            await self.check_stop()
            return ProbeResult("awaiting", current, collected)
        if self.host_boundary_stop is not None:
            return ProbeResult("host_completed", current, collected, self.host_boundary_stop)
        return ProbeResult("completed", current, collected)
