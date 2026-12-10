"""Krim 观测视图 -> OpenTelemetry GenAI (gen_ai.*) & Langfuse v3 OTLP/HTTP JSON 映射器。

零额外第三方依赖：直接构造符合 OTLP/HTTP JSON v1/traces 规范的 payload，
面向 Langfuse v3 (`/api/public/otel/v1/traces`)，同时兼容标准 OTel Collector。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from krim_agent.observation_views import TurnObservation

if TYPE_CHECKING:
    from krim_agent.runtime.contracts import RunSnapshot

RedactionLevel = Literal["metadata_only", "redacted_io", "full_debug"]

_OTEL_STATUS_UNSET = 0
_OTEL_STATUS_OK = 1
_OTEL_STATUS_ERROR = 2
_SPAN_KIND_INTERNAL = 1
_SPAN_KIND_CLIENT = 3

_SENSITIVE_KEY_TOKENS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "private_key",
    "credential",
    "access_key",
    "secret_key",
    "session_key",
    "x-api-key",
    "x_api_key",
)

_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9\-._~+/]+=*")
_KNOWN_SECRET_RE = re.compile(
    r"\b(?:"
    r"sk-ant-[A-Za-z0-9_-]{12,}"
    r"|sk-lf-[A-Za-z0-9_-]{8,}"
    r"|pk-lf-[A-Za-z0-9_-]{8,}"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z\-_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r")\b"
)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
)
_URL_CRED_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_INLINE_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|api_key|apikey|access_token|auth_token|token)"
    r"(\s*[:=]\s*)([\"']?)([^\s\"',;}{]{4,})\3"
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(token in lowered for token in _SENSITIVE_KEY_TOKENS)


def _scrub_string(text: str, *, redact: bool, max_chars: int) -> str:
    # 即使在 full_debug 下也始终清洗高危凭据（私钥、Bearer/Basic、已知 API Key、URL 凭据、JWT），
    # 防止调试模式误配导致真实密钥外泄；redacted_io 额外清洗内联 key=value 密钥字段。
    cleaned = _PEM_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    cleaned = _URL_CRED_RE.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _AUTH_HEADER_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _KNOWN_SECRET_RE.sub("[REDACTED_SECRET]", cleaned)
    cleaned = _JWT_RE.sub("[REDACTED_JWT]", cleaned)
    if redact:
        cleaned = _INLINE_SECRET_RE.sub(r"\1\2[REDACTED]", cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "... [truncated]"
    return cleaned


def redact_value(
    value: Any,
    *,
    level: RedactionLevel,
    max_chars: int | None = None,
    _depth: int = 0,
) -> Any:
    """按三级脱敏策略清洗载荷：metadata_only 返回 None，redacted_io 清洗密钥，full_debug 仅限长。"""
    if level == "metadata_only":
        return None
    limit = max_chars if max_chars is not None else (4096 if level == "redacted_io" else 32768)
    redact = level == "redacted_io"
    if _depth > 10:
        return "[max_depth]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _scrub_string(value, redact=redact, max_chars=limit)
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if redact and _is_sensitive_key(key_str):
                result[key_str] = "[REDACTED]"
            else:
                result[key_str] = redact_value(
                    v, level=level, max_chars=limit, _depth=_depth + 1
                )
        return result
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [
            redact_value(item, level=level, max_chars=limit, _depth=_depth + 1)
            for item in value[:64]
        ]
    return _scrub_string(str(value), redact=redact, max_chars=limit)


def _serialize_io(
    value: Any, *, level: RedactionLevel, already_redacted: bool = False
) -> str | None:
    if level == "metadata_only" or value is None:
        return None
    cleaned = value if already_redacted else redact_value(value, level=level)
    if cleaned is None:
        return None
    if isinstance(cleaned, str):
        return cleaned
    try:
        return json.dumps(cleaned, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(cleaned)


def extract_snapshot_io(
    snapshot: RunSnapshot,
    *,
    level: RedactionLevel = "redacted_io",
) -> dict[str, Any] | None:
    """从已提交 RunSnapshot 提取脱敏后的根/模型/工具 IO，用于 Langfuse 展示。"""
    if level == "metadata_only":
        return None

    full_text_parts: list[str] = []
    step_texts: dict[str, list[str]] = {}
    step_meta: dict[str, int] = {}
    step_tool_calls: dict[str, Any] = {}
    tool_inputs: dict[str, Any] = {}
    tool_outputs: dict[str, Any] = {}
    tool_outputs_by_step: dict[int, list[dict[str, Any]]] = {}

    active_model_span: str | None = None
    for event in snapshot.events:
        data = event.data
        kind = event.kind
        if kind == "model_start":
            span_id = data.get("span_id")
            step_idx = data.get("step_index")
            if isinstance(span_id, str):
                active_model_span = span_id
                step_texts.setdefault(span_id, [])
                step_meta[span_id] = step_idx if type(step_idx) is int else 0
        elif kind == "text":
            chunk = data.get("text")
            if isinstance(chunk, str):
                full_text_parts.append(chunk)
                if active_model_span is not None:
                    step_texts.setdefault(active_model_span, []).append(chunk)
        elif kind == "model_end":
            span_id = data.get("span_id")
            if isinstance(span_id, str):
                if "tool_calls" in data:
                    step_tool_calls[span_id] = data.get("tool_calls")
                if active_model_span == span_id:
                    active_model_span = None
        elif kind == "tool_start":
            span_id = data.get("span_id")
            call_id = data.get("call_id")
            args = data.get("arguments")
            if args is not None:
                if isinstance(span_id, str):
                    tool_inputs[span_id] = args
                if isinstance(call_id, str):
                    tool_inputs[call_id] = args
        elif kind == "tool_end":
            span_id = data.get("span_id")
            call_id = data.get("call_id")
            step_idx = data.get("step_index")
            payload: dict[str, Any] = {"status": data.get("status")}
            if data.get("value") is not None:
                payload["value"] = data.get("value")
            if data.get("code") is not None:
                payload["code"] = data.get("code")
            if data.get("failure_origin") is not None:
                payload["failure_origin"] = data.get("failure_origin")
            if isinstance(span_id, str):
                tool_outputs[span_id] = payload
            if isinstance(call_id, str):
                tool_outputs[call_id] = payload
            if type(step_idx) is int:
                tool_outputs_by_step.setdefault(step_idx, []).append(
                    {
                        "name": data.get("name"),
                        "call_id": call_id,
                        **payload,
                    }
                )

    requests_io: dict[str, dict[str, Any]] = {}
    for span_id, step_idx in step_meta.items():
        if step_idx == 0:
            req_input: Any = {"user_text": snapshot.request.text}
        else:
            prev_tools = tool_outputs_by_step.get(step_idx - 1)
            req_input = (
                {"preceding_tool_results": prev_tools}
                if prev_tools
                else {"step_index": step_idx}
            )
        req_output: dict[str, Any] = {"text": "".join(step_texts.get(span_id, []))}
        if span_id in step_tool_calls:
            req_output["tool_calls"] = step_tool_calls[span_id]
        requests_io[span_id] = {"input": req_input, "output": req_output}

    tools_io: dict[str, dict[str, Any]] = {}
    for key in set(tool_inputs) | set(tool_outputs):
        entry: dict[str, Any] = {}
        if key in tool_inputs:
            entry["input"] = tool_inputs[key]
        if key in tool_outputs:
            entry["output"] = tool_outputs[key]
        tools_io[key] = entry

    raw: dict[str, Any] = {
        "input": {
            "text": snapshot.request.text,
            "target": snapshot.request.target,
        },
        "output": {
            "text": "".join(full_text_parts),
            "status": snapshot.run.status,
            "code": snapshot.run.code,
        },
        "requests": requests_io,
        "tools": tools_io,
    }
    cleaned = redact_value(raw, level=level)
    return cleaned if isinstance(cleaned, dict) else None


def _extract_human_wait_spans(
    snapshot: RunSnapshot,
    *,
    trace_hex: str,
    root_span_id: str,
) -> list[dict[str, Any]]:
    """从 RunSnapshot 投影真实的人机停靠等待 Span（审批与 ask_user / plan_confirmation）。"""
    spans: list[dict[str, Any]] = []
    approval_starts: dict[str, tuple[float, dict[str, Any]]] = {}
    input_starts: dict[str, tuple[float, dict[str, Any]]] = {}

    for event in snapshot.events:
        data = event.data
        kind = event.kind
        req_id = data.get("request_id")
        if kind in {"approval_request", "approval_requested"}:
            key = str(req_id) if isinstance(req_id, str) else str(data.get("call_id") or event.seq)
            approval_starts.setdefault(key, (event.at, dict(data)))
        elif kind in {
            "approval_reply",
            "execution_policy_allow",
            "approval_resolved",
            "approval_replied",
            "approval_decision",
        }:
            key = str(req_id) if isinstance(req_id, str) else str(data.get("call_id") or "")
            started = approval_starts.pop(key, None)
            if started is not None:
                start_at, start_data = started
                duration_ms = round(max(0.0, (event.at - start_at) * 1000.0), 3)
                reply_obj = data.get("reply")
                user_action = (
                    "policy_allow"
                    if kind == "execution_policy_allow"
                    else (
                        "approved"
                        if isinstance(reply_obj, Mapping) and reply_obj.get("allow") is True
                        else "denied"
                        if isinstance(reply_obj, Mapping) and reply_obj.get("allow") is False
                        else kind
                    )
                )
                spans.append(
                    {
                        "traceId": trace_hex,
                        "spanId": _hex_id(f"{snapshot.run.id}:wait:approval:{key}", 16),
                        "parentSpanId": root_span_id,
                        "name": f"human.wait:approval:{start_data.get('name') or 'tool'}",
                        "kind": _SPAN_KIND_INTERNAL,
                        "startTimeUnixNano": _ns(start_at, snapshot.run.created_at),
                        "endTimeUnixNano": _ns(event.at, start_at),
                        "attributes": _attrs(
                            {
                                "langfuse.observation.type": "span",
                                "krim.wait.kind": "approval",
                                "krim.wait.request_id": key,
                                "krim.wait.tool_name": start_data.get("name"),
                                "krim.wait.call_id": start_data.get("call_id"),
                                "krim.wait.user_action": user_action,
                                "krim.wait.duration_ms": duration_ms,
                            }
                        ),
                        "status": _otel_status("ok"),
                    }
                )
        elif kind in {"user_input_request", "interaction_requested", "interaction_parked"}:
            key = str(req_id) if isinstance(req_id, str) else f"seq:{event.seq}"
            input_starts.setdefault(key, (event.at, dict(data)))
        elif kind in {"user_input_reply", "interaction_resolved", "interaction_resumed"}:
            key = str(req_id) if isinstance(req_id, str) else next(iter(input_starts), "")
            started = input_starts.pop(key, None)
            if started is not None:
                start_at, start_data = started
                duration_ms = round(max(0.0, (event.at - start_at) * 1000.0), 3)
                req_obj = start_data.get("request")
                wait_kind = (
                    str(req_obj.get("kind"))
                    if isinstance(req_obj, Mapping) and isinstance(req_obj.get("kind"), str)
                    else str(start_data.get("name") or "user_input")
                )
                spans.append(
                    {
                        "traceId": trace_hex,
                        "spanId": _hex_id(f"{snapshot.run.id}:wait:input:{key}", 16),
                        "parentSpanId": root_span_id,
                        "name": f"human.wait:{wait_kind}",
                        "kind": _SPAN_KIND_INTERNAL,
                        "startTimeUnixNano": _ns(start_at, snapshot.run.created_at),
                        "endTimeUnixNano": _ns(event.at, start_at),
                        "attributes": _attrs(
                            {
                                "langfuse.observation.type": "span",
                                "krim.wait.kind": wait_kind,
                                "krim.wait.request_id": key,
                                "krim.wait.tool_name": start_data.get("name"),
                                "krim.wait.call_id": start_data.get("call_id"),
                                "krim.wait.user_action": data.get("status") or kind,
                                "krim.wait.duration_ms": duration_ms,
                            }
                        ),
                        "status": _otel_status("ok"),
                    }
                )
    return spans


def langfuse_otlp_headers(public_key: str, secret_key: str) -> dict[str, str]:
    """生成 Langfuse v3 OTLP/HTTP Basic Auth 请求头。"""
    token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode("ascii")
    return {
        "Authorization": f"Basic {token}",
        "Content-Type": "application/json",
    }


def langfuse_trace_url(base_url: str, project_id: str, trace_id: str) -> str:
    """生成 Langfuse v3 外部 Trace 深链。"""
    return f"{base_url.rstrip('/')}/project/{project_id}/traces/{trace_id}"


def _ns(seconds: float | None, fallback: float) -> str:
    value = fallback if seconds is None else seconds
    return str(max(0, int(round(value * 1_000_000_000))))


def _hex_id(raw: str, length: int) -> str:
    cleaned = raw.replace("-", "").lower()
    if len(cleaned) == length and all(ch in "0123456789abcdef" for ch in cleaned):
        return cleaned
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:length]


def _attr(key: str, value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, str):
        return {"key": key, "value": {"stringValue": value}}
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        items = []
        for item in value:
            encoded = _attr("_", item)
            if encoded is not None:
                items.append(encoded["value"])
        return {"key": key, "value": {"arrayValue": {"values": items}}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _attrs(mapping: Mapping[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for key, value in mapping.items():
        encoded = _attr(key, value)
        if encoded is not None:
            result.append(encoded)
    return result


def _otel_status(status: str) -> dict[str, Any]:
    if status in {"ok", "completed"}:
        return {"code": _OTEL_STATUS_OK}
    if status in {"error", "failed", "denied", "interrupted", "cancelled", "aborted"}:
        return {"code": _OTEL_STATUS_ERROR, "message": status}
    return {"code": _OTEL_STATUS_UNSET}


def observation_to_otel_spans(
    observation: TurnObservation,
    *,
    workflow_trace_id: str | None = None,
    parent_span_id: str | None = None,
    workflow_id: str | None = None,
    agent_path: str | None = None,
    redaction_level: RedactionLevel = "metadata_only",
    debug_payloads: Mapping[str, Any] | None = None,
    snapshot: RunSnapshot | None = None,
) -> list[dict[str, Any]]:
    """将单条 TurnObservation 映射为 OTLP Span 列表（支持挂载为子代理子树与三级脱敏 IO）。"""
    trace_hex = _hex_id(workflow_trace_id or observation.run.trace_id, 32)
    root_span_id = _hex_id(
        next(
            (span.span_id for span in observation.trace.spans if span.kind == "run"),
            observation.run.run_id,
        ),
        16,
    )
    cfg = observation.configuration
    diag = observation.diagnostics
    session_key = workflow_id or observation.session_id

    resolved_io: Mapping[str, Any] | None = None
    io_pre_redacted = False
    if redaction_level != "metadata_only":
        if debug_payloads is not None:
            resolved_io = debug_payloads
        elif snapshot is not None:
            resolved_io = extract_snapshot_io(snapshot, level=redaction_level)
            io_pre_redacted = resolved_io is not None

    root_attrs: dict[str, Any] = {
        "gen_ai.conversation.id": session_key,
        "langfuse.session.id": session_key,
        "langfuse.observation.type": "agent",
        "krim.session_id": observation.session_id,
        "krim.turn_id": observation.turn_id,
        "krim.run_id": observation.run.run_id,
        "krim.run.status": observation.run.status,
        "krim.run.code": observation.run.code,
        "krim.redaction_level": redaction_level,
    }
    if parent_span_id is None:
        root_attrs["langfuse.trace.name"] = (
            agent_path or f"krim.turn.{cfg.key if cfg and cfg.key else 'run'}"
        )
    if agent_path:
        root_attrs["gen_ai.agent.name"] = agent_path
    if cfg is not None:
        root_attrs.update(
            {
                "krim.target.key": cfg.key,
                "krim.target.version": cfg.version,
                "krim.execution_environment": cfg.execution_environment,
                "gen_ai.system": cfg.gateway_id or cfg.provider_behavior_version,
                "krim.model.name": cfg.model,
                "krim.model.reasoning_effort": cfg.reasoning_effort,
                "krim.model.thinking": cfg.thinking,
                "krim.model.wire_api": cfg.wire_api,
            }
        )
    if diag is not None:
        root_attrs.update(
            {
                "krim.time.active_duration_ms": diag.time.active_duration_ms,
                "krim.time.human_wait_ms": diag.time.human_wait_ms,
                "krim.time.model_ms": diag.time.model_ms,
                "krim.time.tool_exec_ms": diag.time.tool_exec_ms,
                "krim.diagnostics.tool_error_count": diag.tool_error_count,
                "krim.diagnostics.self_recovery_rate": diag.recovery.self_recovery_rate,
                "krim.diagnostics.thrashing_flags": diag.thrashing_flags or None,
                "krim.diagnostics.cache_read_ratio": diag.cache_read_ratio,
                "krim.cost.estimated_usd": (
                    diag.estimated_cost.usd if diag.estimated_cost is not None else None
                ),
            }
        )
    if redaction_level != "metadata_only" and resolved_io is not None:
        if "input" in resolved_io:
            encoded_input = _serialize_io(
                resolved_io["input"], level=redaction_level, already_redacted=io_pre_redacted
            )
            if encoded_input is not None:
                root_attrs["langfuse.observation.input"] = encoded_input
                if parent_span_id is None:
                    root_attrs["langfuse.trace.input"] = encoded_input
        if "output" in resolved_io:
            encoded_output = _serialize_io(
                resolved_io["output"], level=redaction_level, already_redacted=io_pre_redacted
            )
            if encoded_output is not None:
                root_attrs["langfuse.observation.output"] = encoded_output
                if parent_span_id is None:
                    root_attrs["langfuse.trace.output"] = encoded_output

    root_span: dict[str, Any] = {
        "traceId": trace_hex,
        "spanId": root_span_id,
        "name": f"agent.run:{agent_path}" if agent_path else "agent.run",
        "kind": _SPAN_KIND_INTERNAL,
        "startTimeUnixNano": _ns(observation.run.created_at, observation.run.created_at),
        "endTimeUnixNano": _ns(observation.run.finished_at, observation.run.created_at),
        "attributes": _attrs(root_attrs),
        "status": _otel_status(observation.run.status),
    }
    if parent_span_id is not None:
        root_span["parentSpanId"] = _hex_id(parent_span_id, 16)

    spans: list[dict[str, Any]] = [root_span]

    # 1. 模型调用 Spans (gen_ai.chat -> Langfuse generation)
    requests_io = (
        resolved_io.get("requests")
        if resolved_io is not None and isinstance(resolved_io.get("requests"), Mapping)
        else {}
    )
    for req in observation.requests:
        req_usage = req.usage.usage
        model_attrs: dict[str, Any] = {
            "gen_ai.operation.name": "chat",
            "langfuse.observation.type": "generation",
            "gen_ai.system": (
                (cfg.gateway_id or cfg.provider_behavior_version) if cfg is not None else None
            ),
            "gen_ai.request.model": cfg.model if cfg is not None else None,
            "krim.step_index": req.step_index,
            "krim.model.purpose": req.purpose,
            "krim.model.tool_calls_count": req.tool_calls,
            "krim.model.manifest_status": req.manifest_status,
            "krim.model.first_text_ms": req.timing.first_text_ms if req.timing else None,
            "krim.model.first_content_ms": req.timing.first_content_ms if req.timing else None,
        }
        if req_usage is not None:
            model_attrs.update(
                {
                    "gen_ai.usage.input_tokens": req_usage.input_tokens,
                    "gen_ai.usage.output_tokens": req_usage.output_tokens,
                    "gen_ai.usage.cache_read.input_tokens": req_usage.cached_input_tokens,
                    "krim.usage.cache_write.input_tokens": req_usage.cache_write_input_tokens,
                    "krim.usage.reasoning.output_tokens": req_usage.reasoning_output_tokens,
                }
            )
        req_io = requests_io.get(req.id) if isinstance(requests_io, Mapping) else None
        if redaction_level != "metadata_only" and isinstance(req_io, Mapping):
            if "input" in req_io:
                model_attrs["langfuse.observation.input"] = _serialize_io(
                    req_io["input"], level=redaction_level, already_redacted=io_pre_redacted
                )
            if "output" in req_io:
                model_attrs["langfuse.observation.output"] = _serialize_io(
                    req_io["output"], level=redaction_level, already_redacted=io_pre_redacted
                )
        spans.append(
            {
                "traceId": trace_hex,
                "spanId": _hex_id(req.id, 16),
                "parentSpanId": root_span_id,
                "name": f"gen_ai.chat step={req.step_index}",
                "kind": _SPAN_KIND_CLIENT,
                "startTimeUnixNano": _ns(req.started_at, observation.run.created_at),
                "endTimeUnixNano": _ns(req.ended_at, req.started_at),
                "attributes": _attrs(model_attrs),
                "status": _otel_status(req.status),
            }
        )

    # 2. 工具调用 Spans (execute_tool -> Langfuse tool)
    tools_io = (
        resolved_io.get("tools")
        if resolved_io is not None and isinstance(resolved_io.get("tools"), Mapping)
        else {}
    )
    for tool in observation.tools:
        tool_attrs: dict[str, Any] = {
            "gen_ai.operation.name": "execute_tool",
            "langfuse.observation.type": "tool",
            "gen_ai.tool.name": tool.name,
            "gen_ai.tool.call.id": tool.call_id,
            "krim.step_index": tool.step_index,
            "krim.tool.decision": tool.decision,
            "krim.tool.executor_started": tool.executor_started,
            "krim.tool.result_available": tool.result_available,
            "krim.tool.code": tool.code,
            "krim.tool.failure_origin": tool.failure_origin,
            "krim.tool.failure_disposition": tool.failure_disposition,
            "krim.tool.approval_wait_ms": tool.approval_wait_ms,
            "krim.tool.exec_ms": tool.exec_ms,
        }
        tool_io = (
            tools_io.get(tool.id) or tools_io.get(tool.call_id)
            if isinstance(tools_io, Mapping)
            else None
        )
        if redaction_level != "metadata_only" and isinstance(tool_io, Mapping):
            if "input" in tool_io:
                tool_attrs["langfuse.observation.input"] = _serialize_io(
                    tool_io["input"], level=redaction_level, already_redacted=io_pre_redacted
                )
            if "output" in tool_io:
                tool_attrs["langfuse.observation.output"] = _serialize_io(
                    tool_io["output"], level=redaction_level, already_redacted=io_pre_redacted
                )
        spans.append(
            {
                "traceId": trace_hex,
                "spanId": _hex_id(tool.id, 16),
                "parentSpanId": root_span_id,
                "name": f"tool:{tool.name or 'unknown'}",
                "kind": _SPAN_KIND_INTERNAL,
                "startTimeUnixNano": _ns(tool.started_at, observation.run.created_at),
                "endTimeUnixNano": _ns(tool.ended_at, tool.started_at),
                "attributes": _attrs(tool_attrs),
                "status": _otel_status(tool.status),
            }
        )

    # 3. 压缩 Spans
    for comp in observation.compactions:
        comp_span_id = _hex_id(f"{observation.run.run_id}:compact:{comp.pass_index}", 16)
        spans.append(
            {
                "traceId": trace_hex,
                "spanId": comp_span_id,
                "parentSpanId": root_span_id,
                "name": f"context.compact pass={comp.pass_index}",
                "kind": _SPAN_KIND_INTERNAL,
                "startTimeUnixNano": _ns(comp.created_at, observation.run.created_at),
                "endTimeUnixNano": _ns(comp.finished_at, comp.created_at),
                "attributes": _attrs(
                    {
                        "langfuse.observation.type": "span",
                        "krim.compaction.pass_index": comp.pass_index,
                        "krim.compaction.status": comp.status,
                        "krim.compaction.covered_turns": comp.covered_turns,
                        "krim.compaction.summary_bytes": comp.summary_bytes,
                    }
                ),
                "status": _otel_status("ok" if comp.status == "complete" else comp.status),
            }
        )

    # 4. 人机停靠等待 Spans（审批与 ask_user / plan_confirmation）
    if snapshot is not None:
        spans.extend(
            _extract_human_wait_spans(
                snapshot,
                trace_hex=trace_hex,
                root_span_id=root_span_id,
            )
        )

    return spans


def build_otlp_export_payload(
    observations: Sequence[TurnObservation],
    *,
    service_name: str = "krim-agent",
    service_version: str = "0.4.0a1",
    workflow_trace_id: str | None = None,
    workflow_id: str | None = None,
    child_links: Mapping[str, tuple[str, str]] | None = None,
    agent_paths: Mapping[str, str] | None = None,
    redaction_level: RedactionLevel = "metadata_only",
    snapshots_by_run: Mapping[str, RunSnapshot] | None = None,
) -> dict[str, Any]:
    """构建可直接 POST 到 Langfuse v3 (`/api/public/otel/v1/traces`) 的 OTLP JSON 包。"""
    spans: list[dict[str, Any]] = []
    links = child_links or {}
    paths = agent_paths or {}
    snaps = snapshots_by_run or {}
    for obs in observations:
        link = links.get(obs.run.run_id)
        obs_trace_id = link[0] if link is not None else workflow_trace_id
        obs_parent_span_id = link[1] if link is not None else None
        spans.extend(
            observation_to_otel_spans(
                obs,
                workflow_trace_id=obs_trace_id,
                parent_span_id=obs_parent_span_id,
                workflow_id=workflow_id,
                agent_path=paths.get(obs.run.run_id),
                redaction_level=redaction_level,
                snapshot=snaps.get(obs.run.run_id),
            )
        )
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": _attrs(
                        {
                            "service.name": service_name,
                            "service.version": service_version,
                            "telemetry.sdk.name": "krim-otel-mapper",
                        }
                    )
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "krim_agent.observability", "version": "1"},
                        "spans": spans,
                    }
                ],
            }
        ]
    }
