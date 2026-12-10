"""现代 Krim Workbench 评测适配器（E0）：解封 target-development、model_gateway 与文件/隐藏验收。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import JsonValue

from krim_agent.contracts import ServiceError, fingerprint, parse_json
from krim_agent.observation_views import project_detail
from krim_agent.runtime.facts import project_facts
from krim_agent.security import PrincipalContext
from krim_agent.sessions.types import ControlRequest, SessionCreate, TurnRequest

if TYPE_CHECKING:
    from krim_agent.runtime.service import RunBinding, RunService
    from krim_agent.sessions.service import SessionService
    from krim_agent.storage.sqlite import SQLiteStore

from ..domain import (
    CleanupResult,
    ExecutionRef,
    Observation,
    PreparedTrial,
    SessionExecutionContext,
    TrialSpec,
    neutral_fingerprint,
    relative_file,
)
from ..trace_cases import observe_snapshot

HiddenVerifier = Callable[
    [TrialSpec, Path | None, dict[str, Any]],
    dict[str, JsonValue] | Awaitable[dict[str, JsonValue]],
]

_SUPPORTED_TARGETS: frozenset[str] = frozenset({"target-http", "target-development"})
_RETIRED_VERIFIERS: frozenset[str] = frozenset({"krim-script/1"})


def _stage_trial_files(
    root: Path,
    files: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """把用例初态文件安全写入独立 trial 目录，返回各文件 SHA-256 基线。"""
    initial: dict[str, dict[str, Any]] = {}
    base = root.resolve()
    for rel, content in sorted(files.items()):
        clean = relative_file(rel)
        dest = (base / clean).resolve()
        if base != dest and base not in dest.parents:
            raise ServiceError("invalid_input", 422)
        dest.parent.mkdir(parents=True, exist_ok=True)
        raw = content.encode("utf-8")
        dest.write_bytes(raw)
        initial[clean] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
        }
    return initial


class KrimWorkbenchAdapter:
    """支持 target-http / target-development、model_gateway、工作区文件与外部隐藏 Verifier。"""

    def __init__(
        self,
        store: SQLiteStore,
        runs: RunService,
        sessions: SessionService,
        key: Literal["target-http", "target-development"] = "target-http",
        *,
        neutral_key: str | None = None,
        default_environment: Literal["sandbox", "development"] | None = None,
        default_model_selection: dict[str, JsonValue] | None = None,
        workspace_root: Path | None = None,
        verifier: HiddenVerifier | None = None,
        max_concurrency: int = 4,
    ) -> None:
        if key not in _SUPPORTED_TARGETS:
            raise ValueError(f"unsupported workbench target: {key}")
        self.store = store
        self.runs = runs
        self.sessions = sessions
        self.key: Literal["target-http", "target-development"] = key
        self.neutral_key = neutral_key or (
            "krim-workbench-dev" if key == "target-development" else "krim-workbench-http"
        )
        self.default_environment = default_environment or (
            "development" if key == "target-development" else None
        )
        self.default_model_selection = (
            dict(default_model_selection) if default_model_selection is not None else None
        )
        self.workspace_root = workspace_root
        self.verifier = verifier
        self.max_concurrency = max(1, min(max_concurrency, 8))
        self.jobs: dict[str, dict[str, Any]] = {}
        self.active: set[str] = set()
        self.observations: dict[str, dict[str, Any]] = {}
        self.closed = False
        self.execute_calls = 0

    def _resolve_binding(self) -> tuple[RunBinding, bool]:
        """优先读取公共 bindings；model:null 时回退到 model_gateway 宿主模板。"""
        binding = self.runs.bindings.get(self.key)
        gateway_backed = False
        if binding is None and self.runs.model_gateway is not None:
            template_fn = getattr(self.runs.model_gateway, "_template", None)
            if callable(template_fn):
                binding = template_fn(self.key)
                gateway_backed = binding is not None
        if binding is None:
            raise ServiceError("provider_not_configured", 503)
        binding.assert_current()
        provider_type = type(binding.loop.provider)
        if not gateway_backed and (
            provider_type.__name__ == "UnconfiguredProvider"
            or provider_type.__module__
            in {"krim_agent.providers.fake", "krim_agent.providers.eval_script"}
        ):
            # 若挂有 model_gateway，则允许以动态模型选择执行。
            if self.runs.model_gateway is None:
                raise ServiceError("provider_not_configured", 503)
            gateway_backed = True
        return binding, gateway_backed

    def descriptor(self) -> dict[str, Any]:
        binding, gateway_backed = self._resolve_binding()
        original = cast(dict[str, Any], parse_json(binding.descriptor_json))
        original_fingerprint = fingerprint(original)
        compact = dict(original)
        schemas = compact.get("tools")
        if isinstance(schemas, list):
            compact["tools"] = {
                "count": len(schemas),
                "fingerprint": fingerprint(schemas),
                "names": sorted(
                    item["name"]
                    for item in schemas
                    if isinstance(item, dict) and isinstance(item.get("name"), str)
                ),
            }
        return {
            "key": self.neutral_key,
            "version": "krim-workbench/2",
            "kind": "krim-workbench",
            "max_concurrency": self.max_concurrency,
            "execution_conditions": {
                "schema_version": "krim-workbench/2",
                "run_target_key": self.key,
                "binding_descriptor": compact,
                "binding_fingerprint": original_fingerprint,
                "public_runtime_conditions": {
                    "run_timeout": binding.settings.run_timeout,
                    "submission": "SessionService.create-submit/2",
                    "gateway_backed": gateway_backed,
                    "default_environment": self.default_environment,
                },
                "budget": {"item": 1800, "task": 7200},
                "capabilities": {
                    "supports_files": True,
                    "supports_model_gateway": self.runs.model_gateway is not None,
                    "supports_hidden_verifier": self.verifier is not None,
                    "supports_development_target": self.key == "target-development",
                },
            },
        }

    def assert_current(self, frozen: dict[str, Any]) -> None:
        if self.closed or fingerprint(self.descriptor()) != fingerprint(frozen):
            raise ServiceError("target_binding_changed")

    def _principal(self, context: SessionExecutionContext) -> PrincipalContext:
        principal = self.sessions._owner_principal(context.principal_id)
        if principal.generation != context.principal_generation:
            raise ServiceError("permission_denied", 403)
        principal = self.sessions._live_principal(principal)
        principal.member(context.workspace_id, write=True)
        return principal

    @staticmethod
    def _keys(trial: TrialSpec) -> tuple[str, str]:
        base = f"eval.wb.{trial.task_id}.{trial.case_id}.{trial.repetition}"
        return base + ".session", base + ".turn"

    async def prepare(self, trial: TrialSpec) -> PreparedTrial:
        self.assert_current(trial.target)
        context = trial.execution_context
        if (
            context is None
            or context.target_key != self.key
            or context.binding_fingerprint != neutral_fingerprint(trial.target)
        ):
            raise ServiceError("permission_denied", 403)
        self._principal(context)
        if trial.case.get("verifier") in _RETIRED_VERIFIERS:
            raise ServiceError("target_retired", 410)

        files = trial.case.get("files") or {}
        if not isinstance(files, dict):
            raise ServiceError("invalid_input", 422)

        directory: str | None = None
        initial: dict[str, Any] | None = None
        if files or self.workspace_root is not None:
            if self.workspace_root is not None:
                self.workspace_root.mkdir(parents=True, exist_ok=True)
                workdir = Path(
                    tempfile.mkdtemp(
                        prefix=f"krim-wb-{trial.case_id}-r{trial.repetition}-",
                        dir=str(self.workspace_root),
                    )
                )
            else:
                workdir = Path(
                    tempfile.mkdtemp(prefix=f"krim-wb-{trial.case_id}-r{trial.repetition}-")
                )
            initial = _stage_trial_files(workdir, cast(dict[str, str], files))
            directory = str(workdir)
        return PreparedTrial(trial, directory=directory, initial=initial)

    async def _session(
        self,
        principal: PrincipalContext,
        context: SessionExecutionContext,
        key: str,
    ) -> Any:
        try:
            return await self.sessions.by_key(principal, context.workspace_id, key)
        except ServiceError as error:
            if error.code != "not_found":
                raise
        environment = context.environment or self.default_environment
        selection = (
            dict(context.model_selection)
            if context.model_selection is not None
            else (
                dict(self.default_model_selection)
                if self.default_model_selection is not None
                else None
            )
        )
        try:
            return await self.sessions.create(
                principal,
                context.workspace_id,
                SessionCreate(
                    request_key=key,
                    title=f"Krim workbench eval ({self.key})",
                    target_key=context.target_key,
                    environment=environment,
                    project_id=context.project_id,
                    model_selection=selection,
                ),
            )
        except Exception as error:
            try:
                return await self.sessions.by_key(principal, context.workspace_id, key)
            except Exception as lookup_error:
                if isinstance(error, ServiceError):
                    raise error from None
                raise ServiceError("execution_unknown") from lookup_error

    async def execute(self, prepared: PreparedTrial) -> ExecutionRef:
        trial = prepared.spec
        self.assert_current(trial.target)
        context = trial.execution_context
        if context is None:
            raise ServiceError("permission_denied", 403)
        principal = self._principal(context)
        session_key, turn_key = self._keys(trial)
        session = await self._session(principal, context, session_key)
        if (
            session.owner_id != context.principal_id
            or session.workspace_id != context.workspace_id
            or session.target_key != self.key
        ):
            raise ServiceError("facts_corrupt")
        try:
            turn = await self.sessions.turn_by_key(
                principal, context.workspace_id, session.id, turn_key
            )
        except ServiceError as error:
            if error.code != "not_found":
                raise
            if session.revision != 0:
                raise ServiceError("key_conflict") from None
            self.execute_calls += 1
            try:
                turn = await self.sessions.submit(
                    principal,
                    context.workspace_id,
                    session.id,
                    TurnRequest(
                        request_key=turn_key,
                        text=trial.case["instruction"],
                        expected_revision=session.revision,
                    ),
                )
            except Exception as error:
                try:
                    turn = await self.sessions.turn_by_key(
                        principal, context.workspace_id, session.id, turn_key
                    )
                except Exception as lookup_error:
                    if isinstance(error, ServiceError):
                        raise error from None
                    raise ServiceError("execution_unknown") from lookup_error
        if turn.text != trial.case["instruction"] or turn.owner_id != context.principal_id:
            raise ServiceError("key_conflict")
        self.jobs[turn.id] = {
            "trial": trial,
            "context": context,
            "session_id": session.id,
            "turn_id": turn.id,
            "task_id": trial.task_id,
            "case_id": trial.case_id,
            "repetition": trial.repetition,
            "directory": prepared.directory,
            "initial": prepared.initial,
        }
        self.active.add(turn.id)
        return ExecutionRef(turn.id)

    async def _close_session(
        self,
        principal: PrincipalContext,
        context: SessionExecutionContext,
        record: dict[str, Any],
    ) -> Any:
        session = await self.sessions.get(
            principal, context.workspace_id, record["session_id"], write=True
        )
        if session.status == "open":
            await self.sessions.control(
                principal,
                context.workspace_id,
                session.id,
                "close",
                ControlRequest(
                    request_key=(
                        f"eval-wb-close.{record['task_id']}.{record['case_id']}."
                        f"{record['repetition']}"
                    ),
                    expected_revision=session.revision,
                ),
            )
            session = await self.sessions.get(
                principal, context.workspace_id, record["session_id"], write=True
            )
        return session

    async def _run_hidden_verifier(
        self,
        record: dict[str, Any],
        draft: dict[str, Any],
    ) -> dict[str, JsonValue] | None:
        if self.verifier is None:
            return None
        workdir = Path(record["directory"]) if record.get("directory") else None
        outcome = self.verifier(cast(TrialSpec, record["trial"]), workdir, draft)
        if inspect.isawaitable(outcome):
            return await outcome
        return outcome

    @staticmethod
    def _cleanup_workdir(record: dict[str, Any]) -> None:
        directory = record.get("directory")
        if isinstance(directory, str) and directory:
            shutil.rmtree(directory, ignore_errors=True)
            record["directory"] = None

    async def collect(self, ref: ExecutionRef) -> dict[str, Any]:
        cached = self.observations.get(ref.id)
        if cached is not None:
            return cached
        record = self.jobs.get(ref.id)
        if record is None:
            raise ServiceError("permission_denied", 403)
        context = cast(SessionExecutionContext, record["context"])
        principal = self._principal(context)
        turn = await self.sessions.wait(
            principal, context.workspace_id, record["session_id"], record["turn_id"]
        )
        snapshot = None if turn.run_id is None else await self.store.snapshot(turn.run_id)
        observed = facts = detail = None
        tools = None
        artifacts: dict[str, Any] = {}
        if snapshot is not None:
            linked = snapshot.session_context
            if (
                linked is None
                or linked.session_id != record["session_id"]
                or linked.turn_id != record["turn_id"]
                or linked.workspace_id != context.workspace_id
                or snapshot.run.id != turn.run_id
            ):
                raise ServiceError("facts_corrupt")
            observed = observe_snapshot(snapshot)
            facts = project_facts(snapshot)
            detail = project_detail(
                snapshot,
                session_id=record["session_id"],
                turn_id=record["turn_id"],
                compactions=(),
                history_turns=None,
            )
            tools = [
                {
                    "seq": event.seq,
                    "event_id": event.event_id,
                    "kind": event.kind,
                    "receipt": event.data,
                }
                for event in snapshot.events
                if event.kind in {"tool_start", "tool_end"}
            ] or None
            if record.get("initial") is not None:
                artifacts["initial_files"] = record["initial"]
            refs = [
                {"event_id": event.event_id, "field": field, "id": event.data[field]}
                for event in snapshot.events
                for field in ("artifact_revision_id", "revision_id", "artifact_id")
                if isinstance(event.data.get(field), str)
            ]
            if refs:
                artifacts["references"] = refs

        cleanup: Literal["closed", "persistent", "unknown"] = "unknown"
        session_status = "unknown"
        try:
            final_session = await self._close_session(principal, context, record)
            session_status = final_session.status
            cleanup = "closed" if session_status == "closed" else "unknown"
        except ServiceError:
            pass

        run = None if snapshot is None else snapshot.run
        target_result: dict[str, Any] = {
            "schema_version": "krim-workbench/2",
            "target_key": self.key,
            "session_id": record["session_id"],
            "session_status": session_status,
            "session_record_retained": True,
            "turn_id": turn.id,
            "turn_status": turn.status,
            "turn_code": turn.code,
            "context_fingerprint": turn.context_fingerprint,
            "run_id": None if run is None else run.id,
            "trace_id": None if run is None else run.trace_id,
            "status": turn.status if run is None else run.status,
            "code": turn.code if run is None else run.code,
            "text": None if observed is None else observed.text,
            "model_steps": None if observed is None else observed.model_steps,
            "tools": tools,
            "diagnostics": (
                None
                if detail is None or detail.diagnostics is None
                else detail.diagnostics.model_dump(mode="json")
            ),
            "configuration": (
                None
                if detail is None or detail.configuration is None
                else detail.configuration.model_dump(mode="json")
            ),
            "host_runtime": {"ownership": "borrowed", "retained": True},
        }
        verification: dict[str, JsonValue] | None = None
        try:
            verification = await self._run_hidden_verifier(record, target_result)
        finally:
            self._cleanup_workdir(record)

        output = Observation(
            execution_ref=ref.id,
            exit_code=None,
            stdout=None,
            stderr=None,
            artifacts=artifacts,
            process=None,
            cleanup=cleanup,
            token_usage=None if facts is None else facts.token_usage,
            usage_complete=False if facts is None else facts.usage_complete,
            verification=verification,
            target_result=target_result,
        ).model_dump(mode="json")
        self.active.discard(ref.id)
        self.observations[ref.id] = output
        return output

    async def cancel(self, ref: ExecutionRef) -> CleanupResult:
        record = self.jobs.get(ref.id)
        if record is None:
            raise ServiceError("permission_denied", 403)
        context = cast(SessionExecutionContext, record["context"])
        principal = self._principal(context)
        session = await self.sessions.get(
            principal, context.workspace_id, record["session_id"], write=True
        )
        turn = await self.sessions.turn(
            principal, context.workspace_id, record["session_id"], record["turn_id"]
        )
        if turn.status in {"queued", "running"}:
            await self.sessions.control(
                principal,
                context.workspace_id,
                session.id,
                "cancel_turn",
                ControlRequest(
                    request_key=(
                        f"eval-wb-cancel.{record['task_id']}.{record['case_id']}."
                        f"{record['repetition']}"
                    ),
                    expected_revision=session.revision,
                ),
                turn_id=turn.id,
            )
        observation = await self.collect(ref)
        closed = observation["cleanup"] == "closed"
        return CleanupResult(closed, None if closed else "cleanup_unknown", observation=observation)

    async def close(self) -> CleanupResult:
        outcomes = await asyncio.gather(
            *(self.cancel(ExecutionRef(identity)) for identity in tuple(self.active)),
            return_exceptions=True,
        )
        for record in self.jobs.values():
            self._cleanup_workdir(record)
        closed = all(isinstance(value, CleanupResult) and value.closed for value in outcomes)
        self.closed = True
        return CleanupResult(closed, None if closed else "cleanup_unknown")
