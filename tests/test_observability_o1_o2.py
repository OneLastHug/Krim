"""可观测性 O1（4 层因果 Trace 树与工作区聚合）与 O2（Langfuse v3 OTLP 导出与配置）测试。"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from krim_agent.context.types import ContextPolicy, ContextSnapshot, SessionContext
from krim_agent.contracts import RunEvent, RunRequest, RunView
from krim_agent.observation_diagnostics import ModelPricing, PricingTable
from krim_agent.observation_tree import (
    project_analytics,
    project_workflow_trace,
    workflow_to_otlp_payload,
)
from krim_agent.observation_views import TurnObservation, project_detail
from krim_agent.otel_exporter import (
    LangfuseOtlpConfig,
    LangfuseOtlpExporter,
    OtlpLifecycleObserver,
)
from krim_agent.otel_mapper import (
    build_otlp_export_payload,
    extract_snapshot_io,
    observation_to_otel_spans,
)
from krim_agent.runtime.contracts import RunSnapshot


def _pricing() -> PricingTable:
    return PricingTable(
        version="test-2026-12",
        models=(
            ModelPricing(
                model_pattern="claude-sonnet-*",
                input_per_1m=3.0,
                cached_input_per_1m=0.3,
                output_per_1m=15.0,
            ),
            ModelPricing(
                model_pattern="gpt-5*",
                input_per_1m=2.0,
                cached_input_per_1m=0.2,
                output_per_1m=10.0,
            ),
        ),
    )


def _make_obs(
    *,
    run_id: str,
    trace_id: str,
    root_span_id: str,
    turn_id: str,
    model: str = "claude-sonnet-4-5",
    gateway_id: str = "gw-main",
    status: str = "completed",
    start_at: float = 100.0,
    end_at: float = 105.0,
    tool_name: str | None = None,
    tool_span_id: str = "2" * 16,
    tool_failed: bool = False,
    input_tokens: int = 1000,
    cached_tokens: int = 400,
    output_tokens: int = 200,
) -> TurnObservation:
    run = RunView(
        id=run_id,
        request_key=f"req-{run_id}",
        status=status,  # type: ignore[arg-type]
        trace_id=trace_id,
        root_span_id=root_span_id,
        created_at=start_at,
        finished_at=None if status == "awaiting" else end_at,
        code="tool_error" if status == "failed" else None,
    )
    events: list[RunEvent] = [
        RunEvent(
            run_id=run_id,
            seq=0,
            event_id=f"{run_id}-0",
            kind="run_started",
            data={"span_id": root_span_id},
            at=start_at,
        ),
        RunEvent(
            run_id=run_id,
            seq=1,
            event_id=f"{run_id}-1",
            kind="model_start",
            data={"span_id": f"{run_id[:8]}11111111"[:16], "step_index": 0},
            at=start_at + 0.1,
        ),
        RunEvent(
            run_id=run_id,
            seq=2,
            event_id=f"{run_id}-2",
            kind="usage",
            data={
                "step_index": 0,
                "final": True,
                "usage": {
                    "input_tokens": input_tokens,
                    "cached_input_tokens": cached_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                },
            },
            at=start_at + 1.0,
        ),
        RunEvent(
            run_id=run_id,
            seq=3,
            event_id=f"{run_id}-3",
            kind="model_end",
            data={
                "span_id": f"{run_id[:8]}11111111"[:16],
                "step_index": 0,
                "elapsed_ms": 900.0,
                "tool_calls": (
                    [{"id": f"pc-{run_id}", "name": tool_name, "arguments": {}}]
                    if tool_name
                    else []
                ),
            },
            at=start_at + 1.0,
        ),
    ]
    seq = 4
    if tool_name:
        events.append(
            RunEvent(
                run_id=run_id,
                seq=seq,
                event_id=f"{run_id}-{seq}",
                kind="tool_start",
                data={
                    "span_id": tool_span_id,
                    "call_id": f"call-{run_id}",
                    "provider_call_id": f"pc-{run_id}",
                    "step_index": 0,
                    "name": tool_name,
                    "arguments": {},
                    "status": "unknown",
                    "decision": "allow",
                },
                at=start_at + 1.1,
            )
        )
        seq += 1
        end_data: dict[str, Any] = {
            "span_id": tool_span_id,
            "call_id": f"call-{run_id}",
            "provider_call_id": f"pc-{run_id}",
            "step_index": 0,
            "name": tool_name,
            "arguments": {},
            "status": "failed" if tool_failed else "ok",
            "decision": "allow",
            "executor_started": True,
            "result_available": True,
        }
        if tool_failed:
            end_data.update(
                {
                    "code": "tool_error",
                    "outcome_version": "tool-outcome/1",
                    "failure_origin": "tool",
                    "failure_disposition": "model_continue",
                }
            )
        events.append(
            RunEvent(
                run_id=run_id,
                seq=seq,
                event_id=f"{run_id}-{seq}",
                kind="tool_end",
                data=end_data,
                at=end_at - 0.5,
            )
        )
        seq += 1
    if status != "awaiting":
        events.append(
            RunEvent(
                run_id=run_id,
                seq=seq,
                event_id=f"{run_id}-{seq}",
                kind="terminal",
                data={"status": status, "code": run.code},
                at=end_at,
            )
        )
    snap = RunSnapshot(
        run=run,
        request=RunRequest(text="task", request_key=run.request_key, target="target-development"),
        target={
            "key": "target-development",
            "version": "agent-v2",
            "provider": {
                "behavior_version": "http-sse/1",
                "implementation_digest": "a" * 64,
                "config": {
                    "model": model,
                    "wire_api": "responses",
                    "model_gateway": {
                        "principal_id": "alice",
                        "revision": 1,
                        "selection": {"gateway_id": gateway_id, "model_id": model},
                    },
                },
            },
        },
        events=tuple(events),
        session_context=SessionContext(
            workspace_id="ws-1",
            session_id="sess-1",
            turn_id=turn_id,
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
    return project_detail(
        snap,
        session_id="sess-1",
        turn_id=turn_id,
        compactions=(),
        history_turns=None,
        pricing=_pricing(),
    )


def test_o1_workflow_trace_tree_stitches_goals_subagents_and_otlp() -> None:
    root_obs = _make_obs(
        run_id="run-root-1",
        trace_id="a" * 32,
        root_span_id="b" * 16,
        turn_id="turn-0",
        start_at=100.0,
        end_at=110.0,
        tool_name="subagent_spawn",
        tool_span_id="c" * 16,
    )
    cont_obs = _make_obs(
        run_id="run-cont-2",
        trace_id="d" * 32,
        root_span_id="e" * 16,
        turn_id="turn-1",
        start_at=111.0,
        end_at=115.0,
        tool_name="dev_file_read",
        tool_failed=True,
    )
    child_obs = _make_obs(
        run_id="run-child-1",
        trace_id="f" * 32,
        root_span_id="1" * 16,
        turn_id="turn-0",
        model="gpt-5-mini",
        start_at=102.0,
        end_at=108.0,
        tool_name="dev_file_write",
    )

    tree = project_workflow_trace(
        workspace_id="ws-1",
        session_id="sess-1",
        root_turns=[(0, root_obs), (1, cont_obs)],
        goal_row={
            "goal_id": "goal-42",
            "status": "active",
            "revision": 3,
            "completion_criteria": ["tests pass", "docs updated"],
            "evidence_refs": [{"kind": "test", "ref": "pytest"}],
            "origin_turn_id": "turn-0",
            "origin_run_id": "run-root-1",
        },
        continuations=[
            {"turn_id": "turn-1", "progressed": False},
            {"turn_id": "turn-2", "progressed": False},
        ],
        subagent_members=[
            {
                "id": "ag-1",
                "tree_id": "tree-1",
                "parent_id": None,
                "path": "root/coder-1",
                "role": "agent",
                "provider": "sdk",
                "profile": "coder",
                "depth": 1,
                "status": "active",
            }
        ],
        subagent_tasks=[
            {
                "id": "task-1",
                "agent_id": "ag-1",
                "tree_id": "tree-1",
                "ordinal": 1,
                "status": "completed",
                "run_id": "run-child-1",
                "parent_run_id": "run-root-1",
                "created_at": 102.0,
            }
        ],
        child_observations={"run-child-1": child_obs},
        external_url_builder=lambda tid: f"http://127.0.0.1:3000/project/p1/traces/{tid}",
    )

    assert tree.workflow_id == "goal-42"
    assert tree.workflow_trace_id == "a" * 32
    assert tree.external_trace_url == f"http://127.0.0.1:3000/project/p1/traces/{'a' * 32}"
    assert tree.summary.workflow_kind == "hybrid"
    assert tree.summary.turn_count == 2
    assert tree.summary.child_run_count == 1
    assert tree.summary.agent_count == 1
    assert tree.summary.max_depth == 1
    assert "goal_no_progress_spin" in tree.summary.thrashing_flags
    assert tree.summary.failure_origins == {"tool": 1}
    assert tree.summary.estimated_cost_usd is not None and tree.summary.estimated_cost_usd > 0

    child_node = next(n for n in tree.nodes if n.node_kind == "subagent_child")
    assert child_node.parent_span_id == "c" * 16  # 匹配到父 subagent_spawn 工具 span
    cont_node = next(n for n in tree.nodes if n.node_id == "run-cont-2")
    assert cont_node.node_kind == "goal_continuation"

    otlp = workflow_to_otlp_payload(tree)
    spans = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert all(span["traceId"] == "a" * 32 for span in spans)
    child_root_span = next(span for span in spans if span["name"] == "agent.run:root/coder-1")
    assert child_root_span["parentSpanId"] == "c" * 16


def test_o1_workspace_analytics_rollup() -> None:
    obs_ok = _make_obs(
        run_id="r1",
        trace_id="1" * 32,
        root_span_id="1" * 16,
        turn_id="t1",
        model="claude-sonnet-4-5",
        status="completed",
        start_at=10.0,
        end_at=14.0,
    )
    obs_fail = _make_obs(
        run_id="r2",
        trace_id="2" * 32,
        root_span_id="2" * 16,
        turn_id="t2",
        model="gpt-5",
        status="failed",
        start_at=20.0,
        end_at=30.0,
        tool_name="dev_file_read",
        tool_failed=True,
    )
    obs_wait = _make_obs(
        run_id="r3",
        trace_id="3" * 32,
        root_span_id="3" * 16,
        turn_id="t3",
        model="claude-sonnet-4-5",
        status="awaiting",
        start_at=40.0,
        end_at=45.0,
    )

    report = project_analytics("ws-1", [obs_ok, obs_fail, obs_wait])
    assert report.sampled_runs == 3
    assert report.completed_runs == 1
    assert report.failed_runs == 1
    assert report.awaiting_runs == 1
    assert report.success_rate == 0.5
    assert report.p50_active_ms == pytest.approx(7000.0)
    assert report.failure_origins == {"tool": 1}
    assert report.cache_read_ratio == pytest.approx(0.4)
    assert report.total_estimated_cost_usd is not None and report.total_estimated_cost_usd > 0
    assert {row.model for row in report.by_model} == {"claude-sonnet-4-5", "gpt-5"}


def test_o2_langfuse_exporter_delivery_retry_auth_and_backpressure() -> None:
    obs = _make_obs(
        run_id="run-lf-1",
        trace_id="a" * 32,
        root_span_id="b" * 16,
        turn_id="turn-1",
    )
    requests_seen: list[httpx.Request] = []
    responses = [
        httpx.Response(503, text="busy"),
        httpx.Response(200, json={"ok": True}),
        httpx.Response(401, text="unauthorized"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return responses.pop(0)

    cfg = LangfuseOtlpConfig(
        enabled=True,
        endpoint="http://127.0.0.1:3000/api/public/otel/v1/traces",
        public_key=SecretStr("pk-lf-test"),
        secret_key=SecretStr("sk-lf-secret"),
        project_id="proj-abc",
        max_retries=2,
        retry_backoff_seconds=0.0,
        max_queue_size=2,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    exporter = LangfuseOtlpExporter(cfg, client=client)

    assert (
        exporter.trace_url("a" * 32)
        == f"http://127.0.0.1:3000/project/proj-abc/traces/{'a' * 32}"
    )

    # 队列背压：容量 2，第 3 条安全丢弃并计数，不抛异常
    assert exporter.enqueue_observation(obs) is True
    assert exporter.enqueue_observation(obs) is True
    assert exporter.enqueue_observation(obs) is False
    assert exporter.dropped_items == 1

    # 驱动 flush 协程（第 1 次 503 自动重试，第 2 次 200 成功）
    def drive(coro: Any) -> Any:
        try:
            coro.send(None)
        except StopIteration as stop:
            return stop.value
        raise AssertionError("mock transport coroutine yielded unexpectedly")

    flushed = drive(exporter.flush())
    assert flushed == 1
    assert exporter.sent_batches == 1
    assert exporter.sent_spans == 4  # 2 merged observations * (run + model)
    expected_auth = "Basic " + base64.b64encode(b"pk-lf-test:sk-lf-secret").decode("ascii")
    assert requests_seen[0].headers["Authorization"] == expected_auth
    assert json.loads(requests_seen[0].content)["resourceSpans"]

    # 401 不重试，记录错误码且状态不泄露明文密钥
    assert exporter.enqueue_observation(obs) is True
    flushed_fail = drive(exporter.flush())
    assert flushed_fail == 0
    assert exporter.failed_batches == 1
    assert exporter.last_error_code == "http_401"
    status_json = exporter.status().model_dump_json()
    assert "sk-lf-secret" not in status_json
    assert "pk-lf-test" not in status_json


@pytest.mark.skipif(sys.platform == "win32", reason="configuration.py 间接依赖 Linux fcntl")
def test_o2_configuration_loads_observability_pricing_and_langfuse_secrets(tmp_path: Path) -> None:
    from krim_agent.configuration import load_configuration

    yaml_path = tmp_path / "krim.yaml"
    yaml_path.write_text(
        """
schema_version: 1
model: null
evaluation:
  enabled: true
  workbench_enabled: true
observability:
  pricing:
    version: "local-2026-12"
    models:
      "claude-sonnet-*":
        input_per_1m: 3.0
        cached_input_per_1m: 0.3
        output_per_1m: 15.0
  langfuse:
    enabled: true
    endpoint: "http://127.0.0.1:3000/api/public/otel/v1/traces"
    public_key:
      env: "KRIM_LF_PK"
    secret_key:
      env: "KRIM_LF_SK"
    project_id: "proj-1"
    redaction_level: "redacted_io"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    yaml_path.chmod(0o600)
    loaded = load_configuration(
        yaml_path,
        environment={"KRIM_LF_PK": "pk-real-1", "KRIM_LF_SK": "sk-real-2"},
    )
    assert loaded.settings.workbench_eval_enabled is True
    assert loaded.observability.pricing is not None
    assert loaded.observability.pricing.version == "local-2026-12"
    assert loaded.observability.pricing.match("claude-sonnet-4-5") is not None
    assert loaded.observability.langfuse is not None
    assert loaded.observability.langfuse.enabled is True
    assert loaded.observability.langfuse.public_key.get_secret_value() == "pk-real-1"
    assert loaded.observability.langfuse.secret_key.get_secret_value() == "sk-real-2"
    assert loaded.observability.langfuse.redaction_level == "redacted_io"
    # 快照只保留 env 引用名，绝不包含明文密钥
    snapshot_text = json.dumps(loaded.snapshot)
    assert "pk-real-1" not in snapshot_text
    assert "sk-real-2" not in snapshot_text
    assert "KRIM_LF_PK" in snapshot_text


def _make_rich_snapshot(run_id: str = "run-io-1") -> RunSnapshot:
    run = RunView(
        id=run_id,
        request_key=f"req-{run_id}",
        status="completed",
        trace_id="9" * 32,
        root_span_id="8" * 16,
        created_at=100.0,
        finished_at=120.0,
    )
    events = (
        RunEvent(
            run_id=run_id,
            seq=0,
            event_id="e0",
            kind="run_started",
            data={"span_id": "8" * 16},
            at=100.0,
        ),
        RunEvent(
            run_id=run_id,
            seq=1,
            event_id="e1",
            kind="model_start",
            data={"span_id": "m" * 16, "step_index": 0},
            at=100.5,
        ),
        RunEvent(
            run_id=run_id,
            seq=2,
            event_id="e2",
            kind="text",
            data={
                "text": (
                    "Using Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload "
                    "and sk-ant-1234567890abcdef"
                )
            },
            at=101.0,
        ),
        RunEvent(
            run_id=run_id,
            seq=3,
            event_id="e3",
            kind="model_end",
            data={
                "span_id": "m" * 16,
                "step_index": 0,
                "elapsed_ms": 1000.0,
                "tool_calls": [
                    {"id": "pc-1", "name": "shell", "arguments": {"api_key": "supersecret"}}
                ],
            },
            at=101.5,
        ),
        RunEvent(
            run_id=run_id,
            seq=4,
            event_id="e4",
            kind="tool_start",
            data={
                "span_id": "a" * 16,
                "call_id": "call-shell-1",
                "step_index": 0,
                "name": "shell",
                "arguments": {
                    "cmd": "curl https://user:mypassword@api.example.com",
                    "authorization": "Bearer secret-header-val",
                },
                "status": "unknown",
                "decision": "ask",
            },
            at=102.0,
        ),
        # 真实 Krim 审批停靠事件：approval_reply 只带 request_id，不带 call_id
        RunEvent(
            run_id=run_id,
            seq=5,
            event_id="e5",
            kind="approval_request",
            data={
                "request_id": "req-appr-1",
                "call_id": "call-shell-1",
                "name": "shell",
            },
            at=102.5,
        ),
        RunEvent(
            run_id=run_id,
            seq=6,
            event_id="e6",
            kind="approval_reply",
            data={
                "request_id": "req-appr-1",
                "reply": {"allow": True, "scope": "once"},
            },
            at=107.5,
        ),
        RunEvent(
            run_id=run_id,
            seq=7,
            event_id="e7",
            kind="tool_end",
            data={
                "span_id": "a" * 16,
                "call_id": "call-shell-1",
                "step_index": 0,
                "name": "shell",
                "status": "ok",
                "decision": "ask",
                "executor_started": True,
                "result_available": True,
                "value": {"stdout": "token=ghp_1234567890abcdefghij", "exit_code": 0},
            },
            at=108.5,
        ),
        # 真实 Krim 交互问答停靠事件（ask_user）
        RunEvent(
            run_id=run_id,
            seq=8,
            event_id="e8",
            kind="tool_start",
            data={
                "span_id": "b" * 16,
                "call_id": "call-ask-1",
                "step_index": 1,
                "name": "ask_user",
                "arguments": {"questions": [{"id": "q1", "prompt": "confirm?"}]},
                "status": "unknown",
                "decision": "allow",
            },
            at=109.0,
        ),
        RunEvent(
            run_id=run_id,
            seq=9,
            event_id="e9",
            kind="user_input_request",
            data={
                "request_id": "req-ask-1",
                "call_id": "call-ask-1",
                "name": "ask_user",
                "request": {"id": "req-ask-1", "kind": "user_input"},
            },
            at=109.2,
        ),
        RunEvent(
            run_id=run_id,
            seq=10,
            event_id="e10",
            kind="user_input_reply",
            data={"request_id": "req-ask-1", "status": "answered"},
            at=115.2,
        ),
        RunEvent(
            run_id=run_id,
            seq=11,
            event_id="e11",
            kind="tool_end",
            data={
                "span_id": "b" * 16,
                "call_id": "call-ask-1",
                "step_index": 1,
                "name": "ask_user",
                "status": "ok",
                "decision": "allow",
                "executor_started": True,
                "result_available": True,
                "value": {"status": "answered"},
            },
            at=115.5,
        ),
        RunEvent(
            run_id=run_id,
            seq=12,
            event_id="e12",
            kind="terminal",
            data={"status": "completed", "code": None},
            at=120.0,
        ),
    )
    return RunSnapshot(
        run=run,
        request=RunRequest(
            text="Connect with api_key=sk-1234567890abcdef123456",
            request_key=run.request_key,
            target="target-development",
        ),
        target={"key": "target-development", "version": "development/1"},
        events=events,
        session_context=SessionContext(
            workspace_id="ws-1",
            session_id="sess-io",
            turn_id="turn-io",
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


def test_o2_three_level_redaction_and_real_human_wait_spans() -> None:
    snap = _make_rich_snapshot()
    obs = project_detail(
        snap,
        session_id="sess-io",
        turn_id="turn-io",
        compactions=(),
        history_turns=None,
        pricing=_pricing(),
    )
    assert obs.diagnostics is not None
    # 审批等待 5000ms + 交互问答等待 6000ms = 11000ms，总墙钟 20000ms -> 活跃耗时 9000ms
    assert obs.diagnostics.time.approval_wait_ms == pytest.approx(5000.0)
    assert obs.diagnostics.time.interaction_wait_ms == pytest.approx(6000.0)
    assert obs.diagnostics.time.human_wait_ms == pytest.approx(11000.0)
    assert obs.diagnostics.time.active_duration_ms == pytest.approx(9000.0)
    shell_tool = next(t for t in obs.tools if t.call_id == "call-shell-1")
    assert shell_tool.approval_wait_ms == pytest.approx(5000.0)
    assert shell_tool.exec_ms == pytest.approx(1500.0)  # 6500ms - 5000ms
    ask_tool = next(t for t in obs.tools if t.call_id == "call-ask-1")
    assert ask_tool.exec_ms == pytest.approx(500.0)  # 6500ms - 6000ms 问答等待

    # 1. metadata_only：严禁出现任何 input/output 载荷
    assert extract_snapshot_io(snap, level="metadata_only") is None
    meta_spans = observation_to_otel_spans(obs, redaction_level="metadata_only", snapshot=snap)
    meta_json = json.dumps(meta_spans)
    assert "langfuse.observation.input" not in meta_json
    assert "langfuse.observation.output" not in meta_json
    assert "supersecret" not in meta_json
    # 但 human.wait Span 仍完整投影
    wait_names = {s["name"] for s in meta_spans if s["name"].startswith("human.wait:")}
    assert wait_names == {"human.wait:approval:shell", "human.wait:user_input"}

    # 2. redacted_io：存在 IO 但所有密钥、Bearer、URL 密码、GitHub/Anthropic Token 全部脱敏
    redacted_spans = observation_to_otel_spans(obs, redaction_level="redacted_io", snapshot=snap)
    redacted_json = json.dumps(redacted_spans)
    assert "langfuse.observation.input" in redacted_json
    assert "langfuse.observation.output" in redacted_json
    assert "langfuse.trace.input" in redacted_json
    for secret in (
        "sk-1234567890abcdef123456",
        "sk-ant-1234567890abcdef",
        "eyJhbGciOiJIUzI1NiJ9.secretpayload",
        "secret-header-val",
        "mypassword",
        "ghp_1234567890abcdefghij",
        "supersecret",
    ):
        assert secret not in redacted_json
    assert "[REDACTED" in redacted_json

    # 3. full_debug：保留完整原始 IO 供本地排障
    full_payload = build_otlp_export_payload(
        [obs],
        redaction_level="full_debug",
        snapshots_by_run={snap.run.id: snap},
    )
    full_json = json.dumps(full_payload)
    assert "sk-1234567890abcdef123456" in full_json
    assert "ghp_1234567890abcdefghij" in full_json


def test_o2_lifecycle_observer_auto_enqueues_and_absorbs_errors() -> None:
    snap = _make_rich_snapshot("run-auto-1")

    class FakeStore:
        schema_version = 1

        async def snapshot(self, run_id: str) -> RunSnapshot:
            if run_id == "run-broken":
                raise RuntimeError("boom")
            return snap

    cfg = LangfuseOtlpConfig(
        enabled=True,
        endpoint="http://127.0.0.1:3000/api/public/otel/v1/traces",
        redaction_level="redacted_io",
    )
    exporter = LangfuseOtlpExporter(cfg)
    observer = OtlpLifecycleObserver(FakeStore(), exporter, pricing_table=_pricing())

    def drive(coro: Any) -> Any:
        try:
            coro.send(None)
        except StopIteration as stop:
            return stop.value
        raise AssertionError("unexpected yield")

    drive(observer.on_settled("run-auto-1", "completed", None))
    assert exporter.status().queued_items == 1

    # 即使 store 异常也绝不向 Run 结算主链抛出错误
    drive(observer.on_settled("run-broken", "failed", "execution_error"))
    assert exporter.status().queued_items == 1


def test_o1_explicit_parent_call_id_and_collaboration_ping_pong() -> None:
    # 构造并发两个 spawn_agent 工具调用在同一毫秒，验证 parent_call_id 精确区分父 Span
    run_id = "run-concurrent"
    run = RunView(
        id=run_id,
        request_key="req-conc",
        status="completed",
        trace_id="1" * 32,
        root_span_id="2" * 16,
        created_at=100.0,
        finished_at=110.0,
    )
    events = (
        RunEvent(
            run_id=run_id,
            seq=0,
            event_id="c0",
            kind="run_started",
            data={"span_id": "2" * 16},
            at=100.0,
        ),
        RunEvent(
            run_id=run_id,
            seq=1,
            event_id="c1",
            kind="tool_start",
            data={
                "span_id": "a" * 16,
                "call_id": "call-spawn-A",
                "step_index": 0,
                "name": "spawn_agent",
                "arguments": {"name": "a"},
                "status": "unknown",
                "decision": "allow",
            },
            at=101.0,
        ),
        RunEvent(
            run_id=run_id,
            seq=2,
            event_id="c2",
            kind="tool_start",
            data={
                "span_id": "b" * 16,
                "call_id": "call-spawn-B",
                "step_index": 0,
                "name": "spawn_agent",
                "arguments": {"name": "b"},
                "status": "unknown",
                "decision": "allow",
            },
            at=101.0,
        ),
        RunEvent(
            run_id=run_id,
            seq=3,
            event_id="c3",
            kind="terminal",
            data={"status": "completed", "code": None},
            at=110.0,
        ),
    )
    root_snap = RunSnapshot(
        run=run,
        request=RunRequest(text="parallel", request_key="req-conc", target="target-http"),
        target={"key": "target-http", "version": "agent-v2"},
        events=events,
    )
    root_obs = project_detail(
        root_snap, session_id="sess-p", turn_id="t0", compactions=(), history_turns=None
    )
    child_a = _make_obs(
        run_id="run-ch-a", trace_id="3" * 32, root_span_id="4" * 16, turn_id="t0"
    )
    child_b = _make_obs(
        run_id="run-ch-b", trace_id="5" * 32, root_span_id="6" * 16, turn_id="t0"
    )
    collab_peer = _make_obs(
        run_id="run-peer-1", trace_id="7" * 32, root_span_id="8" * 16, turn_id="t-peer"
    )

    tree = project_workflow_trace(
        workspace_id="ws-1",
        session_id="sess-p",
        root_turns=[(0, root_obs)],
        subagent_members=[
            {
                "id": "ag-a",
                "tree_id": "tr-1",
                "parent_id": None,
                "path": "lead/a",
                "role": "agent",
                "provider": "sdk",
                "profile": "coder",
                "depth": 1,
                "status": "active",
            },
            {
                "id": "ag-b",
                "tree_id": "tr-1",
                "parent_id": None,
                "path": "lead/b",
                "role": "agent",
                "provider": "sdk",
                "profile": "reviewer",
                "depth": 1,
                "status": "active",
            },
        ],
        subagent_tasks=[
            {
                "id": "tk-a",
                "agent_id": "ag-a",
                "tree_id": "tr-1",
                "ordinal": 1,
                "status": "completed",
                "run_id": "run-ch-a",
                "parent_run_id": run_id,
                "input": {"parent_call_id": "call-spawn-A"},
                "created_at": 101.0,
            },
            {
                "id": "tk-b",
                "agent_id": "ag-b",
                "tree_id": "tr-1",
                "ordinal": 1,
                "status": "completed",
                "run_id": "run-ch-b",
                "parent_run_id": run_id,
                "input": {"parent_span_id": "b" * 16, "parent_call_id": "call-spawn-B"},
                "created_at": 101.0,
            },
        ],
        child_observations={"run-ch-a": child_a, "run-ch-b": child_b},
        collab_conversations=[{"id": "conv-1", "title": "review"}],
        collab_members=[
            {"conversation_id": "conv-1", "participant_key": "agent:a"},
            {"conversation_id": "conv-1", "participant_key": "agent:b"},
        ],
        collab_messages=[
            {
                "id": f"m{i}",
                "conversation_id": "conv-1",
                "sender_key": "agent:a" if i % 2 == 0 else "agent:b",
                "seq": i + 1,
                "body": {"origin": {"source": "agent", "source_run_id": run_id}},
                "created_at": 102.0 + i,
            }
            for i in range(6)
        ],
        collab_deliveries=[
            {
                "id": "deliv-1",
                "conversation_id": "conv-1",
                "message_id": "m0",
                "target_agent_id": "peer-reviewer",
                "status": "completed",
                "created_at": 102.5,
            }
        ],
        collab_execution_deliveries=[
            {
                "delivery_id": "deliv-1",
                "turn_id": "t-peer",
                "run_id": "run-peer-1",
            }
        ],
        collab_observations={"run-peer-1": collab_peer},
    )

    node_a = next(n for n in tree.nodes if n.node_id == "run-ch-a")
    node_b = next(n for n in tree.nodes if n.node_id == "run-ch-b")
    node_peer = next(n for n in tree.nodes if n.node_id == "run-peer-1")
    assert node_a.parent_span_id == "a" * 16
    assert node_b.parent_span_id == "b" * 16
    assert node_peer.node_kind == "collab_delivery"
    assert node_peer.agent_path == "collab/peer-reviewer"
    assert tree.collaboration is not None
    assert tree.collaboration.conversation_count == 1
    assert tree.collaboration.participant_count == 2
    assert tree.collaboration.completed_deliveries == 1
    assert tree.summary.workflow_kind == "hybrid"
    assert "subagent_ping_pong" in tree.summary.thrashing_flags
