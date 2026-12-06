"""脱敏 Trace 是已提交运行事实的投影，不另起异步 Span 写入器。"""

from typing import cast

from pydantic import Field, JsonValue

from krim_agent.contracts import ERROR_CODES, StrictModel
from krim_agent.runtime.contracts import RunSnapshot


class SpanView(StrictModel):
    run_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    kind: str
    start: float
    end: float | None = None
    status: str = "unknown"
    attributes: dict[str, JsonValue] = Field(default_factory=dict)


class TraceView(StrictModel):
    run_id: str
    trace_id: str
    complete: bool
    reasons: list[str]
    spans: list[SpanView]


def project_trace(snapshot: RunSnapshot) -> TraceView:
    run = snapshot.run
    spans: dict[str, SpanView] = {}
    for event in snapshot.events:
        data = event.data
        if event.kind in {"run_started", "model_start", "tool_start"}:
            span_id = cast(str, data["span_id"])
            kind = {"run_started": "run", "model_start": "model", "tool_start": "tool"}[event.kind]
            step = data.get("step_index")
            # 模型请求与工具执行是同一 Run 的子工作；step_index 关联其因果。
            # 工具不作为已经结束的模型网络请求的子区间。
            parent = None if kind == "run" else run.root_span_id
            attributes: dict[str, JsonValue] = {}
            provider = snapshot.target.get("provider")
            if kind in {"run", "model"} and isinstance(provider, dict):
                identity = provider.get("config")
                if isinstance(identity, dict) and isinstance(identity.get("model"), str):
                    if provider.get("behavior_version") == "http-sse/1":
                        attributes["provider"] = "http"
                    attributes["model"] = identity["model"]
                    effort = identity.get("reasoning_effort")
                    if isinstance(effort, str) and effort:
                        attributes["reasoning_effort"] = effort
                    thinking = identity.get("thinking")
                    if isinstance(thinking, str) and thinking:
                        attributes["thinking"] = thinking
                    gateway_marker = identity.get("model_gateway")
                    if isinstance(gateway_marker, dict):
                        selection = gateway_marker.get("selection")
                        if isinstance(selection, dict) and isinstance(
                            selection.get("gateway_id"), str
                        ):
                            attributes["gateway_id"] = selection["gateway_id"]
                target_key = snapshot.target.get("key")
                if target_key in {"demo", "target-http", "target-development"}:
                    attributes["target_key"] = target_key
            if snapshot.work is not None:
                attributes["target_key"] = "target-workspace"
                if kind == "model" and data.get("purpose") in {"task", "summary"}:
                    attributes["purpose"] = data["purpose"]
            if kind == "tool":
                tool_name = data.get("name")
                if isinstance(tool_name, str) and tool_name:
                    attributes["tool_name"] = tool_name
            if type(step) is int:
                attributes["step_index"] = step
            spans[span_id] = SpanView(
                run_id=run.id,
                trace_id=run.trace_id,
                span_id=span_id,
                parent_span_id=parent,
                kind=kind,
                start=event.at,
                attributes=attributes,
            )
        elif event.kind in {"model_end", "tool_end", "terminal"}:
            span_id = run.root_span_id if event.kind == "terminal" else cast(str, data["span_id"])
            if span_id not in spans:
                continue
            original = spans[span_id]
            status = (
                "ok"
                if event.kind == "model_end" and data.get("status") != "failed"
                or data.get("status") in {"completed", "ok"}
                else "error"
            )
            if data.get("status") in {"aborted", "cancelled"}:
                status = "cancelled"
            if data.get("status") == "interrupted":
                status = "interrupted"
            attrs = dict(original.attributes)
            if event.kind == "model_end" and type(data.get("http_status")) is int:
                attrs["http_status"] = data["http_status"]
            if event.kind == "tool_end":
                attrs["executor_started"] = data.get("executor_started")
                attrs["result_available"] = data.get("result_available")
                failure_origin = data.get("failure_origin")
                if isinstance(failure_origin, str) and failure_origin:
                    attrs["failure_origin"] = failure_origin
                failure_disposition = data.get("failure_disposition")
                if isinstance(failure_disposition, str) and failure_disposition:
                    attrs["failure_disposition"] = failure_disposition
                decision = data.get("decision")
                if isinstance(decision, str) and decision:
                    attrs["decision"] = decision
            code = data.get("code")
            if isinstance(code, str) and code in ERROR_CODES:
                attrs["code"] = code
            spans[span_id] = original.model_copy(
                update={"end": event.at, "status": status, "attributes": attrs}
            )
    continuous = [event.seq for event in snapshot.events] == list(range(len(snapshot.events)))
    closed = bool(spans) and all(
        span.end is not None and (span.parent_span_id is None or span.parent_span_id in spans)
        for span in spans.values()
    )
    known = all(
        span.kind != "tool" or span.attributes.get("executor_started") is not None
        for span in spans.values()
    )
    complete = (
        continuous
        and closed
        and known
        and run.status != "interrupted"
        and run.code not in {"event_limit", "output_limit", "storage_unavailable"}
    )
    reasons = [] if complete else ["incomplete_execution_facts"]
    return TraceView(
        run_id=run.id,
        trace_id=run.trace_id,
        complete=complete,
        reasons=reasons,
        spans=list(spans.values()),
    )
