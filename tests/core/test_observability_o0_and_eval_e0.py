"""可观测性 O0（诊断、成本、Langfuse v3 OTel）与评测 E0（safe-eval/2 & Workbench）测试。"""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from krim_agent.context.types import ContextPolicy, ContextSnapshot, SessionContext
from krim_agent.contracts import RunEvent, RunRequest, RunView, ServiceError
from krim_agent.evaluation.adapters.krim_workbench import KrimWorkbenchAdapter
from krim_agent.evaluation.domain import (
    Budget,
    CaseSpec,
    SessionExecutionContext,
    TrialSpec,
    execution_conditions,
    neutral_fingerprint,
)
from krim_agent.observability import project_trace
from krim_agent.observation_diagnostics import ModelPricing, PricingTable
from krim_agent.observation_views import CompactionRecord, project_detail
from krim_agent.otel_mapper import (
    build_otlp_export_payload,
    langfuse_otlp_headers,
    langfuse_trace_url,
)
from krim_agent.runtime.contracts import RunSnapshot
from krim_agent.security import Membership, PrincipalContext


def _sample_snapshot() -> RunSnapshot:
    run = RunView(
        id="run-o0-1",
        request_key="req-o0-1",
        status="completed",
        trace_id="a" * 32,
        root_span_id="b" * 16,
        created_at=100.0,
        finished_at=110.0,
        code=None,
    )
    request = RunRequest(text="fix bug", request_key="req-o0-1", target="target-development")
    target: dict[str, Any] = {
        "key": "target-development",
        "version": "agent-v2",
        "provider": {
            "behavior_version": "http-sse/1",
            "implementation_digest": "c" * 64,
            "config": {
                "model": "claude-sonnet-4-5",
                "wire_api": "responses",
                "reasoning_effort": "high",
                "thinking": "enabled",
                "endpoint_fingerprint": "d" * 64,
                "model_gateway": {
                    "principal_id": "alice",
                    "revision": 3,
                    "selection": {
                        "gateway_id": "gw-prod",
                        "model_id": "claude-sonnet-4-5",
                        "reasoning_level": "high",
                    },
                },
            },
        },
        "limits": {"http": {"max_output_tokens": 8192}},
        "prompt_fingerprint": "e" * 64,
        "limits_fingerprint": "f" * 64,
    }
    events = [
        RunEvent(
            run_id=run.id,
            seq=0,
            event_id="ev-0",
            kind="run_started",
            data={"span_id": run.root_span_id},
            at=100.0,
        ),
        RunEvent(
            run_id=run.id,
            seq=1,
            event_id="ev-1",
            kind="model_start",
            data={"span_id": "1" * 16, "step_index": 0},
            at=100.1,
        ),
        RunEvent(
            run_id=run.id,
            seq=2,
            event_id="ev-2",
            kind="usage",
            data={
                "step_index": 0,
                "final": True,
                "usage": {
                    "input_tokens": 2000,
                    "cached_input_tokens": 1000,
                    "output_tokens": 500,
                    "total_tokens": 2500,
                },
            },
            at=101.0,
        ),
        RunEvent(
            run_id=run.id,
            seq=3,
            event_id="ev-3",
            kind="model_end",
            data={
                "span_id": "1" * 16,
                "step_index": 0,
                "elapsed_ms": 900.0,
                "first_text_ms": 180.0,
                "tool_calls": [
                    {"id": "pc-1", "name": "dev_file_read", "arguments": {"path": "a.py"}},
                    {"id": "pc-2", "name": "dev_file_write", "arguments": {"path": "a.py"}},
                ],
            },
            at=101.0,
        ),
        RunEvent(
            run_id=run.id,
            seq=4,
            event_id="ev-4",
            kind="tool_start",
            data={
                "span_id": "2" * 16,
                "call_id": "call-1",
                "provider_call_id": "pc-1",
                "step_index": 0,
                "name": "dev_file_read",
                "arguments": {"path": "a.py"},
                "status": "unknown",
                "decision": "allow",
            },
            at=101.1,
        ),
        RunEvent(
            run_id=run.id,
            seq=5,
            event_id="ev-5",
            kind="tool_end",
            data={
                "span_id": "2" * 16,
                "call_id": "call-1",
                "provider_call_id": "pc-1",
                "step_index": 0,
                "name": "dev_file_read",
                "arguments": {"path": "a.py"},
                "status": "failed",
                "code": "invalid_input",
                "decision": "allow",
                "outcome_version": "tool-outcome/1",
                "failure_origin": "tool",
                "failure_disposition": "model_continue",
                "executor_started": True,
                "result_available": True,
            },
            at=101.22,
        ),
        RunEvent(
            run_id=run.id,
            seq=6,
            event_id="ev-6",
            kind="approval_requested",
            data={"call_id": "call-2"},
            at=102.0,
        ),
        RunEvent(
            run_id=run.id,
            seq=7,
            event_id="ev-7",
            kind="approval_resolved",
            data={"call_id": "call-2"},
            at=107.0,
        ),
        RunEvent(
            run_id=run.id,
            seq=8,
            event_id="ev-8",
            kind="tool_start",
            data={
                "span_id": "3" * 16,
                "call_id": "call-2",
                "provider_call_id": "pc-2",
                "step_index": 0,
                "name": "dev_file_write",
                "arguments": {"path": "a.py"},
                "status": "unknown",
                "decision": "allow",
            },
            at=102.0,
        ),
        RunEvent(
            run_id=run.id,
            seq=9,
            event_id="ev-9",
            kind="tool_end",
            data={
                "span_id": "3" * 16,
                "call_id": "call-2",
                "provider_call_id": "pc-2",
                "step_index": 0,
                "name": "dev_file_write",
                "arguments": {"path": "a.py"},
                "status": "ok",
                "decision": "allow",
                "executor_started": True,
                "result_available": True,
            },
            at=107.3,
        ),
        RunEvent(
            run_id=run.id,
            seq=10,
            event_id="ev-10",
            kind="text",
            data={"text": "done"},
            at=109.5,
        ),
        RunEvent(
            run_id=run.id,
            seq=11,
            event_id="ev-11",
            kind="terminal",
            data={"status": "completed", "code": None},
            at=110.0,
        ),
    ]
    return RunSnapshot(
        run=run,
        request=request,
        target=target,
        events=tuple(events),
        session_context=SessionContext(
            workspace_id="ws-1",
            session_id="sess-1",
            turn_id="turn-1",
            context=ContextSnapshot(
                messages=(),
                sources=(),
                policy=ContextPolicy(),
                tool_fingerprint="1" * 64,
                builder_fingerprint="2" * 64,
                input_bytes=0,
                estimated_tokens=0,
                source_fingerprint="3" * 64,
            ),
        ),
    )


def test_o0_observability_diagnostics_and_langfuse_otel_mapping() -> None:
    snapshot = _sample_snapshot()
    trace = project_trace(snapshot)
    assert trace.complete is True
    root_span = next(span for span in trace.spans if span.kind == "run")
    assert root_span.attributes["target_key"] == "target-development"
    assert root_span.attributes["gateway_id"] == "gw-prod"
    assert root_span.attributes["reasoning_effort"] == "high"
    failed_tool_span = next(span for span in trace.spans if span.span_id == "2" * 16)
    assert failed_tool_span.attributes["failure_origin"] == "tool"
    assert failed_tool_span.attributes["failure_disposition"] == "model_continue"

    pricing = PricingTable(
        version="local-2026-12",
        models=(
            ModelPricing(
                model_pattern="claude-sonnet-*",
                input_per_1m=3.0,
                cached_input_per_1m=0.3,
                output_per_1m=15.0,
            ),
        ),
    )
    detail = project_detail(
        snapshot,
        session_id="sess-1",
        turn_id="turn-1",
        compactions=(
            CompactionRecord(pass_index=0, status="complete", created_at=101.5, finished_at=101.6),
            CompactionRecord(pass_index=1, status="complete", created_at=101.7, finished_at=101.8),
            CompactionRecord(pass_index=2, status="complete", created_at=101.9, finished_at=102.0),
        ),
        history_turns=4,
        pricing=pricing,
    )
    assert detail.cost is None and detail.cost_status == "unpriced"
    assert detail.configuration is not None
    assert detail.configuration.gateway_id == "gw-prod"
    assert detail.configuration.gateway_revision == 3
    assert detail.configuration.wire_api == "responses"
    assert detail.configuration.execution_environment == "development"

    assert detail.tools[0].failure_origin == "tool"
    assert detail.tools[0].failure_disposition == "model_continue"
    assert detail.tools[1].approval_wait_ms == pytest.approx(5000.0)
    assert detail.tools[1].exec_ms == pytest.approx(300.0)

    diag = detail.diagnostics
    assert diag is not None
    assert diag.time.wall_clock_ms == pytest.approx(10000.0)
    assert diag.time.human_wait_ms == pytest.approx(5000.0)
    assert diag.time.active_duration_ms == pytest.approx(5000.0)
    assert diag.failure_origins == {"tool": 1}
    assert diag.recovery.model_continue_failures == 1
    assert diag.recovery.recovered_count == 1
    assert diag.recovery.self_recovery_rate == 1.0
    assert "compaction_storm" in diag.thrashing_flags
    assert diag.cache_read_ratio == 0.5
    assert diag.estimated_cost is not None
    assert diag.estimated_cost.complete is True
    # 1000 regular input * 3 + 1000 cached * 0.3 + 500 output * 15 = 10800 / 1e6 = 0.0108
    assert diag.estimated_cost.usd == pytest.approx(0.0108)

    payload = build_otlp_export_payload(
        [detail],
        workflow_id="wf-1",
        child_links={"run-o0-1": ("9" * 32, "8" * 16)},
        agent_paths={"run-o0-1": "root/worker-1"},
    )
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(spans) == 1 + 1 + 2 + 3  # run + 1 model + 2 tools + 3 compactions
    assert all(span["traceId"] == "9" * 32 for span in spans)
    assert spans[0]["parentSpanId"] == "8" * 16
    root_attrs = {item["key"]: item["value"] for item in spans[0]["attributes"]}
    assert root_attrs["langfuse.session.id"]["stringValue"] == "wf-1"
    assert root_attrs["krim.model.name"]["stringValue"] == "claude-sonnet-4-5"
    assert "gen_ai.request.model" not in root_attrs
    model_attrs = {item["key"]: item["value"] for item in spans[1]["attributes"]}
    assert model_attrs["gen_ai.request.model"]["stringValue"] == "claude-sonnet-4-5"
    assert root_attrs["krim.diagnostics.self_recovery_rate"]["doubleValue"] == 1.0

    headers = langfuse_otlp_headers("pk-lf-1", "sk-lf-2")
    expected_basic = base64.b64encode(b"pk-lf-1:sk-lf-2").decode("ascii")
    assert headers["Authorization"] == f"Basic {expected_basic}"
    assert (
        langfuse_trace_url("http://127.0.0.1:3000/", "proj-1", "a" * 32)
        == f"http://127.0.0.1:3000/project/proj-1/traces/{'a' * 32}"
    )


def test_e0_domain_contracts_backward_compatible_and_v2_unblocked() -> None:
    # Default Budget preserves exact v1 wire shape (no extra null fields).
    default_budget = Budget().model_dump(mode="json")
    assert set(default_budget) == {
        "repetitions",
        "concurrency",
        "item_timeout_seconds",
        "scorer_timeout_seconds",
        "batch_timeout_seconds",
    }
    v2_budget = Budget(
        repetitions=3,
        concurrency=4,
        item_timeout_seconds=900,
        scorer_timeout_seconds=120,
        batch_timeout_seconds=3600,
        max_estimated_cost_usd=2.5,
    )
    assert v2_budget.max_estimated_cost_usd == 2.5

    # v1 CaseSpec still enforces 4KB instruction ceiling; workbench/2 allows up to 16KB.
    with pytest.raises(ValueError):
        CaseSpec(case_id="legacy-big", instruction="x" * 5000, files={})
    wb_case = CaseSpec(
        case_id="wb-big",
        instruction="x" * 6000,
        files={f"dir/f{i}.py": "print(1)\n" for i in range(20)},
        verifier="workbench/2",
    )
    assert len(wb_case.files) == 20

    # SessionExecutionContext v1 omits v2 keys; v2 unlocks target-development + model_selection.
    v1_ctx = SessionExecutionContext(
        principal_id="alice",
        principal_generation=1,
        workspace_id="ws-1",
        target_key="target-http",
        binding_fingerprint="a" * 64,
    )
    assert "model_selection" not in v1_ctx.model_dump(mode="json")
    with pytest.raises(ValueError):
        SessionExecutionContext(
            schema_version="session-execution/1",
            principal_id="alice",
            principal_generation=1,
            workspace_id="ws-1",
            target_key="target-development",
            binding_fingerprint="a" * 64,
        )
    v2_ctx = SessionExecutionContext(
        schema_version="session-execution/2",
        principal_id="alice",
        principal_generation=1,
        workspace_id="ws-1",
        target_key="target-development",
        binding_fingerprint="a" * 64,
        environment="development",
        project_id="proj-dev-1",
        model_selection={"gateway_id": "gw-prod", "model_id": "gpt-5", "reasoning_level": "high"},
    )
    assert v2_ctx.target_key == "target-development"
    assert v2_ctx.environment == "development"


@pytest.mark.asyncio
async def test_e0_krim_workbench_adapter_supports_dev_gateway_files_and_hidden_verifier(
    tmp_path: Path,
) -> None:
    snapshot = _sample_snapshot()
    principal = PrincipalContext("alice", 1, (Membership(workspace_id="ws-1", role="admin"),))

    class FakeBinding:
        descriptor_json = '{"key":"target-development","tools":[{"name":"dev_file_read"}]}'
        settings = SimpleNamespace(run_timeout=600.0)
        loop = SimpleNamespace(provider=SimpleNamespace())

        def assert_current(self) -> None:
            return None

    class FakeGatewayRuntime:
        def _template(self, key: str) -> Any:
            return FakeBinding() if key == "target-development" else None

    class FakeRuns:
        bindings: dict[str, Any] = {}  # Simulate model: null host boot!
        model_gateway = FakeGatewayRuntime()

    class FakeStore:
        async def snapshot(self, run_id: str) -> RunSnapshot:
            assert run_id == snapshot.run.id
            return snapshot

    created_sessions: list[Any] = []

    class FakeSessions:
        def __init__(self) -> None:
            self._sessions: dict[str, Any] = {}
            self._turns: dict[str, Any] = {}

        def _owner_principal(self, principal_id: str) -> PrincipalContext:
            assert principal_id == principal.principal_id
            return principal

        def _live_principal(self, p: PrincipalContext) -> PrincipalContext:
            return p

        async def by_key(self, p: PrincipalContext, ws: str, key: str) -> Any:
            if key not in self._sessions:
                raise ServiceError("not_found", 404)
            return self._sessions[key]

        async def create(self, p: PrincipalContext, ws: str, req: Any) -> Any:
            created_sessions.append(req)
            sess = SimpleNamespace(
                id="sess-1",
                owner_id=p.principal_id,
                workspace_id=ws,
                target_key=req.target_key,
                revision=0,
                status="open",
            )
            self._sessions[req.request_key] = sess
            return sess

        async def turn_by_key(self, p: PrincipalContext, ws: str, sid: str, key: str) -> Any:
            if key not in self._turns:
                raise ServiceError("not_found", 404)
            return self._turns[key]

        async def submit(self, p: PrincipalContext, ws: str, sid: str, req: Any) -> Any:
            turn = SimpleNamespace(
                id="turn-1",
                owner_id=p.principal_id,
                text=req.text,
                status="completed",
                code=None,
                context_fingerprint="a" * 64,
                run_id=snapshot.run.id,
            )
            self._turns[req.request_key] = turn
            return turn

        async def wait(self, p: PrincipalContext, ws: str, sid: str, tid: str) -> Any:
            return next(iter(self._turns.values()))

        async def get(self, p: PrincipalContext, ws: str, sid: str, write: bool = False) -> Any:
            return next(iter(self._sessions.values()))

        async def control(
            self, p: PrincipalContext, ws: str, sid: str, kind: str, req: Any, **_: Any
        ) -> Any:
            sess = next(iter(self._sessions.values()))
            if kind == "close":
                sess.status = "closed"
            return None

    observed_workdirs: list[Path] = []

    def hidden_verifier(
        trial: TrialSpec, workdir: Path | None, draft: dict[str, Any]
    ) -> dict[str, Any]:
        assert workdir is not None
        observed_workdirs.append(workdir)
        assert (workdir / "src/app.py").read_text(encoding="utf-8") == "x = 1\n"
        assert draft["diagnostics"]["recovery"]["self_recovery_rate"] == 1.0
        return {"passed": True, "checks": {"file_staged": True, "self_recovered": True}}

    adapter = KrimWorkbenchAdapter(
        cast(Any, FakeStore()),
        cast(Any, FakeRuns()),
        cast(Any, FakeSessions()),
        key="target-development",
        workspace_root=tmp_path / "staged",
        verifier=hidden_verifier,
    )
    descriptor = adapter.descriptor()
    assert descriptor["kind"] == "krim-workbench"
    assert execution_conditions(descriptor["execution_conditions"])["schema_version"] == (
        "krim-workbench/2"
    )
    assert descriptor["execution_conditions"]["public_runtime_conditions"]["gateway_backed"] is True

    ctx = SessionExecutionContext(
        schema_version="session-execution/2",
        principal_id="alice",
        principal_generation=1,
        workspace_id="ws-1",
        target_key="target-development",
        binding_fingerprint=neutral_fingerprint(descriptor),
        environment="development",
        project_id="proj-1",
        model_selection={"gateway_id": "gw-prod", "model_id": "claude-sonnet-4-5"},
    )
    trial = TrialSpec(
        task_id="task-1",
        case_id="case-dev-1",
        repetition=0,
        case={
            "case_id": "case-dev-1",
            "instruction": "Fix app.py",
            "files": {"src/app.py": "x = 1\n"},
            "verifier": "workbench/2",
            "reference": {},
        },
        target=descriptor,
        execution_context=ctx,
    )
    prepared = await adapter.prepare(trial)
    assert prepared.directory is not None
    assert "src/app.py" in (prepared.initial or {})

    ref = await adapter.execute(prepared)
    assert created_sessions[0].target_key == "target-development"
    assert created_sessions[0].environment == "development"
    assert created_sessions[0].project_id == "proj-1"
    assert created_sessions[0].model_selection == {
        "gateway_id": "gw-prod",
        "model_id": "claude-sonnet-4-5",
    }

    obs = await adapter.collect(ref)
    assert obs["cleanup"] == "closed"
    assert obs["verification"]["passed"] is True
    assert obs["target_result"]["schema_version"] == "krim-workbench/2"
    assert obs["target_result"]["diagnostics"]["time"]["human_wait_ms"] == pytest.approx(5000.0)
    assert not observed_workdirs[0].exists()
