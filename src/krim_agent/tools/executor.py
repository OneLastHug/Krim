"""唯一工具责任链：校验、否决、许可、审批、意图、执行、输出、审计。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import asdict, dataclass, replace
from typing import cast

from pydantic import BaseModel, JsonValue, ValidationError

from krim_agent.contracts import (
    RunEvent,
    ServiceError,
    ToolObservation,
    encoded,
    fingerprint,
    parse_json,
)
from krim_agent.interaction.contracts import RequestPending
from krim_agent.runtime.contracts import ExecutionBudget, settled

from .core import Decision, Invocation, Policy, PostHook, PreHook, ToolSpec
from .input_errors import ToolInputError
from .mcp_schema import MCPContract
from .outcomes import VERSION, FailureOrigin, HostToolError, disposition
from .output import OutputContract
from .pipeline import CURRENT, Middleware, Scope, Wrap, _calling
from .registry import ToolRegistry
from .session import SESSION_RISKS

type Emit = Callable[[str, dict[str, JsonValue]], Awaitable[RunEvent]]
type Approve = Callable[[Invocation, float | None], Awaitable[bool]]


@dataclass
class StartupHandoff:
    """会话启动闸门的交接单元（ADR-0015 热切换）。

    派发方在闸门内完成最新策略判定后把锁放进此单元；executor 在 entered
    边界（started 标记落定、真实执行即将派发）把 ``gate`` 置 None 并释放
    锁。置 None 即"已交接"，保证 acquire 与 release 恰好各一次。
    """

    gate: asyncio.Lock | None


@dataclass(frozen=True)
class ToolContext:
    emit: Emit
    approve: Approve
    timeout: float | None
    assert_target_current: Callable[[], None] = lambda: None
    scope: Scope | None = None
    approval_timeout: float | None = None
    startup_gate: StartupHandoff | None = None


type EffectScope = Callable[
    [Invocation, ToolSpec, BaseModel, ToolContext], AbstractAsyncContextManager[None]
]


@dataclass(frozen=True)
class Admission:
    """入场判定结果（ADR-0015）：工具档案、已校验参数、策略判定。

    deny 时 code 给出稳定错误码；ask 表示需要人工批准（当前版本仍在
    执行核内等待，停靠化后由引擎接管）。start_emitted 表示引擎已按
    声明序集中发射过 tool_start，执行段不再重复发射。
    """

    spec: ToolSpec
    parsed: BaseModel | None
    decision: Decision
    code: str | None = None
    start_emitted: bool = False
    approved: bool = False  # ask 已经人工批准（停靠恢复执行时置位，不再等待）


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        policy: Policy | None,
        pre: PreHook | None = None,
        post: PostHook | None = None,
        *,
        middleware: tuple[Middleware, ...] = (),
        wrap: Wrap | None = None,
        effect_scope: EffectScope | None = None,
    ) -> None:
        self.registry, self.policy, self.pre, self.post = registry, policy, pre, post
        self.middleware, self.wrap = tuple(middleware), wrap
        self.effect_scope = effect_scope

    async def _decision(self, invocation: Invocation, spec: ToolSpec) -> Decision:
        if self.policy is None:
            return "deny"
        decisions = [await self.policy(invocation)]
        if spec.binding_target is not None:
            target = spec.binding_target
            projected = replace(invocation, name=target.name, tool_hash=target.fingerprint)
            # A binding target is a host-validated second policy check. Give it
            # its own matching call scope rather than weakening session resolve
            # to accept arbitrary model-supplied names on an existing call.
            with _calling(projected):
                current = CURRENT.get()
                token = CURRENT.set(replace(current, invocation=projected)
                                    if current is not None else None)
                try:
                    decisions.append(await self.policy(projected))
                finally:
                    CURRENT.reset(token)
        if any(value not in {"allow", "ask"} for value in decisions):
            return "deny"
        return "ask" if "ask" in decisions else "allow"

    async def redecide(
        self, invocation: Invocation, spec: ToolSpec, scope: Scope | None = None,
    ) -> Decision:
        """队列→实际执行边界的最新策略重读（ADR-0015 热切换）。

        不信任冻结 Admission：会话执行模式、项目访问与本会话允许规则每次
        都从权威存储重读。deny/参数/registry 校验仍由 execute 内的 check()
        与冻结 Admission 负责，这里只重跑策略链（含 binding target 的
        独立二次判定）。
        """
        with _calling(invocation):
            token = CURRENT.set(
                replace(scope, invocation=invocation) if scope is not None else None)
            try:
                return await self._decision(invocation, spec)
            finally:
                CURRENT.reset(token)

    async def admit(
        self, invocation: Invocation, context: ToolContext, *, timeout_seconds: float | None
    ) -> Admission:
        """入场判定（ADR-0015）：指纹核对、严格入参校验、pre 钩子、middleware、策略判定。

        workspace 策略依赖 pipeline 的 CURRENT 上下文（无 scope 即拒绝），
        因此这里同样设置 CURRENT。硬失败抛 ServiceError；策略 deny 是软
        结论，返回带 code 的判定（由调用方决定终止或回传）。
        """
        with _calling(invocation):
            token = CURRENT.set(replace(context.scope,
                invocation=invocation) if context.scope is not None else None)
            try:
                async with asyncio.timeout(timeout_seconds):
                    self.registry.assert_current()
                    context.assert_target_current()
                    if context.scope is not None:
                        context.scope.check()
                    spec = self.registry.get(invocation.name)
                    if spec.fingerprint != invocation.tool_hash:
                        raise ServiceError("tool_binding_changed")
                    try:
                        parsed = spec.parameters.model_validate(
                            parse_json(invocation.arguments_json), strict=True)
                    except ValidationError as error:
                        raise ToolInputError(error, spec.parameters.model_json_schema()) from None
                    except ValueError:
                        raise ServiceError("invalid_input") from None

                    async def inspected(hook: PreHook, *, middleware: bool = False) -> str | None:
                        snapshot = replace(invocation)
                        before = asdict(snapshot)
                        try:
                            verdict = await hook(snapshot)
                            if asdict(snapshot) != before or (verdict is not None
                                and not isinstance(verdict, str)):
                                raise ValueError("Hook不得修改参数或伪造结果")
                        except Exception:
                            raise ServiceError(
                                "middleware_error" if middleware else "pre_hook_error") from None
                        self.registry.assert_current()
                        context.assert_target_current()
                        if context.scope is not None:
                            context.scope.check()
                        return verdict

                    if self.pre is not None and await inspected(self.pre) is not None:
                        raise ServiceError("hook_denied")
                    for middleware in self.middleware:
                        if await inspected(middleware, middleware=True) is not None:
                            raise ServiceError("middleware_error")
                    decision = await self._decision(invocation, spec)
                    if decision not in {"allow", "deny", "ask"}:
                        decision = "deny"
                    return Admission(
                        spec, parsed, decision,
                        "permission_denied" if decision == "deny" else None)
            finally:
                CURRENT.reset(token)

    async def execute(
        self, invocation: Invocation, context: ToolContext, admission: Admission | None = None
    ) -> ToolObservation:
        with _calling(invocation):
            fields = {
                key: value
                for key, value in asdict(invocation).items()
                if key in ToolObservation.model_fields
            }
            fields["arguments"] = parse_json(invocation.arguments_json)
            outcome = ToolObservation.model_validate(fields)
            clock = asyncio.get_running_loop().time
            deadline = (clock() + context.timeout
                        if context.scope is not None and context.timeout is not None else None)
            tool_budget: ExecutionBudget | None = None
            decision = "deny"
            entering = returned = available = cancelled = False
            value: JsonValue = None
            code: str | None = None
            origin: FailureOrigin = "admission"
            first: asyncio.Task[JsonValue] | None = None
            repeated = False
            handoff = context.startup_gate if admission is not None else None

            def release_handoff() -> None:
                # entered 边界（started 标记落定）后模式切换不再约束本次执行；
                # 未交接（deny/确认停靠/异常）路径由 finally 兜底释放。
                nonlocal handoff
                if handoff is not None and handoff.gate is not None:
                    lock, handoff.gate = handoff.gate, None
                    lock.release()

            token = CURRENT.set(replace(context.scope,
                invocation=invocation) if context.scope is not None else None)

            def check() -> None:
                try:
                    self.registry.assert_current()
                    context.assert_target_current()
                    if context.scope is not None:
                        context.scope.check()
                except ServiceError as error:
                    raise HostToolError(error.code, error.status) from error
                if first is not None and repeated:
                    raise HostToolError("wrap_reentry", origin="middleware")

            async def emit(kind: str, data: dict[str, JsonValue]) -> RunEvent:
                try:
                    return await context.emit(kind, data)
                except ServiceError as error:
                    raise HostToolError(
                        error.code, error.status, origin="persistence",
                    ) from error
                except Exception as error:
                    raise HostToolError("storage_unavailable", origin="persistence") from error

            try:
                if admission is None:
                    # 直接调用路径：入场判定内联完成（引擎路径先 admit 再 execute）。
                    try:
                        admission = await self.admit(
                            invocation, context, timeout_seconds=context.timeout)
                    except ToolInputError:
                        raise
                    except ServiceError as error:
                        raise HostToolError(error.code, error.status) from error
                spec = admission.spec
                parsed = admission.parsed
                decision = admission.decision
                if not admission.start_emitted and context.scope is None:
                    # legacy的tool_start仍在原工具timeout之外。
                    await emit("tool_start", outcome.model_dump(mode="json"))
                if context.scope is None and context.timeout is not None:
                    deadline = clock() + context.timeout
                tool_budget = ExecutionBudget(deadline)
                tool_timeout = asyncio.timeout_at(deadline)
                tool_budget.bind(tool_timeout)
                async with tool_timeout:
                    if not admission.start_emitted and context.scope is not None:
                        await emit("tool_start", outcome.model_dump(mode="json"))
                    check()

                    async def security() -> JsonValue:
                        nonlocal entering, returned, available, value, origin
                        check()
                        if decision == "deny":
                            origin = "denial"
                            raise ServiceError(admission.code or "permission_denied")
                        if parsed is None:
                            raise ServiceError("invalid_input")
                        if decision == "ask" and not admission.approved:
                            assert tool_budget is not None
                            with tool_budget.pause():
                                approved = await context.approve(
                                    invocation, context.approval_timeout)
                            check()
                            if not approved:
                                origin = "denial"
                                raise ServiceError("approval_denied")
                        check()
                        await emit("tool_intent", {
                            "call_id": invocation.call_id, "span_id": invocation.span_id,
                            "step_index": invocation.step_index, "decision": decision,
                        })
                        check()
                        # Resource waiting must not retain the session startup gate.
                        release_handoff()
                        origin = "resource"
                        async with (
                            self.effect_scope(invocation, spec, parsed, context)
                            if self.effect_scope is not None else nullcontext()
                        ):
                            check()
                            entering = True
                            origin = "tool"
                            if spec.external_executor is not None:
                                raw = await spec.external_executor(invocation, parsed)
                            elif spec.scoped_executor is None:
                                raw = await spec.executor(parsed)
                            elif context.scope is None and spec.capability not in SESSION_RISKS:
                                entering = False
                                raise ServiceError("workspace_contract_required")
                            else:
                                raw = await spec.scoped_executor(invocation, parsed, context)
                            returned = True
                            origin = "output"
                            try:
                                value = parse_json(encoded(raw))
                                contract = (MCPContract(spec.output_schema)
                                    if spec.source is not None and spec.source.kind == "mcp"
                                    else OutputContract(spec.output_schema))
                                contract.validate(value)
                                available = True
                            except (TypeError, ValueError, RecursionError):
                                raise HostToolError("invalid_output", origin="output") from None
                            origin = "resource"
                        origin = "tool"
                        if not returned:
                            raise ServiceError("execution_error")
                        # 已发生结果先固定；fence失败不能抹除写入和已知结果。
                        check()
                        return parse_json(encoded(value))

                    def next_once() -> Awaitable[JsonValue]:
                        nonlocal first, repeated
                        if first is not None:
                            repeated = True
                            raise HostToolError("wrap_reentry", origin="middleware")
                        # 同步置位先于首次await；所有者始终join这一个真实内核Task。
                        first = asyncio.create_task(security())
                        return first

                    try:
                        if self.wrap is None:
                            # 无wrap时保留原调用Task身份（包括legacy self_wait边界）。
                            await security()
                        else:
                            snapshot = replace(invocation)
                            before = asdict(snapshot)
                            try:
                                response = await self.wrap(snapshot, next_once)
                            except RequestPending:
                                raise
                            except ServiceError as error:
                                if (first is not None and first.done() and not first.cancelled()
                                        and first.exception() is error):
                                    raise
                                raise HostToolError(error.code, error.status,
                                                    origin="middleware") from error
                            except Exception:
                                raise HostToolError("middleware_error",
                                                    origin="middleware") from None
                            check()
                            if first is None or not first.done() or asdict(snapshot) != before:
                                raise HostToolError("middleware_error", origin="middleware")
                            actual = first.result()
                            if encoded(response) != encoded(actual):
                                raise HostToolError("middleware_error", origin="middleware")
                    finally:
                        if first is not None:
                            if not first.done():
                                first.cancel()
                            await settled(asyncio.gather(first, return_exceptions=True))
                    check()
                    if self.post is not None:
                        original = outcome.model_copy(update={"status": "ok",
                            "executor_started": True,
                            "result_available": True, "value": value, "decision": decision})
                        snapshot_result = original.model_copy(deep=True)
                        snapshot_invocation = replace(invocation)
                        before_result = fingerprint(snapshot_result.model_dump(mode="json"))
                        try:
                            post_response = await cast(Callable[[Invocation, ToolObservation],
                                Awaitable[object]], self.post)(snapshot_invocation, snapshot_result)
                            if post_response is not None or fingerprint(
                                snapshot_result.model_dump(
                                mode="json")) != before_result or asdict(
                                snapshot_invocation) != asdict(invocation):
                                raise ValueError("Hook不得修改结果")
                        except Exception:
                            raise HostToolError("post_hook_error", origin="middleware") from None
                        check()
            except RequestPending:
                # Durable user input yields without recording a failed tool result.
                release_handoff()
                CURRENT.reset(token)
                raise
            except asyncio.CancelledError:
                cancelled, code, origin = True, "cancelled", "cancelled"
            except TimeoutError:
                code, origin = "tool_timeout", "timeout"
            except HostToolError as error:
                code, origin = error.code, error.origin
            except ServiceError as error:
                code = error.code
            except Exception:
                code = "tool_error"
            try:
                if code is not None and not cancelled:
                    # A task/path failure does not waive the current host fences.
                    # Policy resolution rechecks async grants as well as the
                    # synchronous scope. A newly denied authority cannot be
                    # mistaken for the original recoverable tool exception.
                    try:
                        check()
                        if (origin in {"tool", "timeout", "resource"}
                                and admission is not None
                                and admission.decision != "deny"):
                            current = await self.redecide(invocation, admission.spec, context.scope)
                            check()
                            if current == "deny":
                                code, origin = "permission_denied", "authority"
                    except ServiceError as error:
                        code, origin = error.code, "authority"
                started: bool | None = True if returned else None if entering else False
                result_available: bool | None = (
                    True if available else None if entering and not returned else False
                )
                if (context.scope is not None and entering and not returned
                        and disposition(code, origin) != "host_fatal"):
                    try:
                        observed = await settled(context.scope.operations.observe(invocation))
                    except HostToolError:
                        raise
                    except ServiceError as error:
                        if disposition(error.code, "observation") == "host_fatal":
                            raise
                        observed = None
                    if observed is not None:
                        # Output/log completeness is not tool-result completeness.
                        result_available = (True if observed.get("result_available") is True
                                            else None)
                        value = observed
                        available = True
                    check()
                outcome = ToolObservation(call_id=invocation.call_id,
                    outcome_version=VERSION if code is not None else None,
                    failure_origin=origin if code is not None else None,
                    failure_disposition=disposition(code, origin) if code is not None else None,
                    provider_call_id=invocation.provider_call_id,
                    arguments=cast(dict[str, JsonValue], parse_json(invocation.arguments_json)),
                    span_id=invocation.span_id, step_index=invocation.step_index,
                    name=invocation.name,
                    status="ok" if code is None else "cancelled" if cancelled else "denied"
                    if code in {"permission_denied", "approval_denied",
                    "approval_expired"} else "failed",
                    executor_started=started, result_available=result_available,
                    value=value if available else None, code=code, decision=cast("Decision",
                    decision))
                await settled(context.emit("tool_end", outcome.model_dump(mode="json")))
                if cancelled:
                    raise asyncio.CancelledError
                return outcome
            finally:
                release_handoff()
                CURRENT.reset(token)
