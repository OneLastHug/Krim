"""多步任务运行诊断与本地成本估算投影；纯只读计算，不伪造实报字段。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Literal

from pydantic import Field

from krim_agent.contracts import RunEvent, StrictModel
from krim_agent.runtime.contracts import RunSnapshot
from krim_agent.tools.project_names import PROJECT_CAPABILITIES

if TYPE_CHECKING:
    from krim_agent.observation_views import (
        CompactionRecord,
        RequestObservation,
        ToolRecord,
        UsageView,
    )

_READ_TOOL_NAMES = frozenset(
    {
        "workspace_read",
        "artifact_read",
        "sandbox_file_read",
        "sandbox_file_list",
        "sandbox_file_search",
        "dev_file_read",
        "file_read",
        "read_file",
        *(name for name, cap in PROJECT_CAPABILITIES.items() if cap == "read"),
    }
)
_WRITE_TOOL_NAMES = frozenset(
    {
        "sandbox_file_write",
        "sandbox_file_edit",
        "sandbox_file_delete",
        "sandbox_command_run",
        "dev_file_write",
        "dev_file_edit",
        "dev_terminal_write",
        "dev_git_commit",
        "write_file",
        "edit_file",
        *(name for name, cap in PROJECT_CAPABILITIES.items() if cap in {"write", "command"}),
    }
)


class ModelPricing(StrictModel):
    """每百万 token 单价（USD）；仅用于本地估算，不覆盖供应商实报成本。"""

    model_pattern: str = Field(min_length=1, max_length=128)
    input_per_1m: float = Field(ge=0.0)
    output_per_1m: float = Field(ge=0.0)
    cached_input_per_1m: float | None = Field(default=None, ge=0.0)
    cache_write_per_1m: float | None = Field(default=None, ge=0.0)
    reasoning_per_1m: float | None = Field(default=None, ge=0.0)


class PricingTable(StrictModel):
    version: str = Field(min_length=1, max_length=64)
    models: tuple[ModelPricing, ...] = ()

    def match(self, model_id: str | None) -> ModelPricing | None:
        if not model_id:
            return None
        for entry in self.models:
            if entry.model_pattern == model_id or fnmatch(model_id, entry.model_pattern):
                return entry
        return None


class EstimatedCost(StrictModel):
    usd: float = Field(ge=0.0)
    pricing_version: str
    matched_pattern: str
    model: str
    complete: bool
    source: Literal["local_pricing_table"] = "local_pricing_table"


class TimeBreakdown(StrictModel):
    wall_clock_ms: float | None = None
    model_ms: float = 0.0
    tool_exec_ms: float = 0.0
    approval_wait_ms: float = 0.0
    interaction_wait_ms: float = 0.0
    human_wait_ms: float = 0.0
    active_duration_ms: float | None = None


class RecoveryStats(StrictModel):
    model_continue_failures: int = 0
    recovered_count: int = 0
    self_recovery_rate: float | None = None


class RunDiagnostics(StrictModel):
    """基于已提交 RunSnapshot 投影的多步可靠性、耗时拆分与异常诊断。"""

    schema_version: Literal["run-diagnostics/1"] = "run-diagnostics/1"
    time: TimeBreakdown = Field(default_factory=TimeBreakdown)
    failure_origins: dict[str, int] = Field(default_factory=dict)
    tool_error_count: int = 0
    recovery: RecoveryStats = Field(default_factory=RecoveryStats)
    thrashing_flags: list[str] = Field(default_factory=list)
    cache_read_ratio: float | None = None
    estimated_cost: EstimatedCost | None = None


def estimate_cost(
    usage: UsageView | None,
    *,
    model: str | None,
    usage_complete: bool,
    pricing: PricingTable | None,
) -> EstimatedCost | None:
    if usage is None or pricing is None or not model:
        return None
    rule = pricing.match(model)
    if rule is None:
        return None
    if usage.input_tokens is None or usage.output_tokens is None:
        return None

    cached = usage.cached_input_tokens or 0
    cache_write = usage.cache_write_input_tokens or 0
    reasoning = usage.reasoning_output_tokens or 0

    # 子计数属于总量的内部子集（遵循 UsageView 语义），不重复计费。
    billable_cached = min(cached, usage.input_tokens)
    billable_cache_write = min(cache_write, max(0, usage.input_tokens - billable_cached))
    regular_input = max(0, usage.input_tokens - billable_cached - billable_cache_write)

    billable_reasoning = min(reasoning, usage.output_tokens)
    regular_output = max(0, usage.output_tokens - billable_reasoning)

    cached_rate = (
        rule.cached_input_per_1m if rule.cached_input_per_1m is not None else rule.input_per_1m
    )
    cache_write_rate = (
        rule.cache_write_per_1m if rule.cache_write_per_1m is not None else rule.input_per_1m
    )
    reasoning_rate = (
        rule.reasoning_per_1m if rule.reasoning_per_1m is not None else rule.output_per_1m
    )

    total_usd = (
        regular_input * rule.input_per_1m
        + billable_cached * cached_rate
        + billable_cache_write * cache_write_rate
        + regular_output * rule.output_per_1m
        + billable_reasoning * reasoning_rate
    ) / 1_000_000.0
    return EstimatedCost(
        usd=round(total_usd, 8),
        pricing_version=pricing.version,
        matched_pattern=rule.model_pattern,
        model=model,
        complete=usage_complete,
    )


def _human_wait_breakdown_from_events(
    events: Sequence[RunEvent], tools: Sequence[ToolRecord]
) -> tuple[float, float]:
    """拆分工具审批等待（approval_wait_ms）与交互问答/计划确认等待（interaction_wait_ms）。"""
    tool_approval_ms = sum(
        tool.approval_wait_ms for tool in tools if tool.approval_wait_ms is not None
    )
    tool_call_ids = {tool.call_id for tool in tools}
    orphan_approval_starts: dict[str, float] = {}
    orphan_approval_ms = 0.0

    input_starts: dict[str, float] = {}
    legacy_parked_at: float | None = None
    interaction_ms = 0.0

    for event in events:
        kind = event.kind
        req_id = event.data.get("request_id")
        call_id = event.data.get("call_id")
        if kind in {"approval_request", "approval_requested"}:
            if not (isinstance(call_id, str) and call_id in tool_call_ids):
                key = str(req_id) if isinstance(req_id, str) else f"seq:{event.seq}"
                orphan_approval_starts.setdefault(key, event.at)
        elif kind in {
            "approval_reply",
            "execution_policy_allow",
            "approval_resolved",
            "approval_replied",
            "approval_decision",
        }:
            key = str(req_id) if isinstance(req_id, str) else ""
            if key in orphan_approval_starts:
                orphan_approval_ms += max(0.0, (event.at - orphan_approval_starts.pop(key)) * 1000)
        elif kind == "user_input_request":
            key = str(req_id) if isinstance(req_id, str) else f"seq:{event.seq}"
            input_starts.setdefault(key, event.at)
        elif kind == "user_input_reply":
            key = str(req_id) if isinstance(req_id, str) else next(iter(input_starts), "")
            if key in input_starts:
                interaction_ms += max(0.0, (event.at - input_starts.pop(key)) * 1000.0)
        elif kind in {"interaction_requested", "interaction_parked"}:
            if legacy_parked_at is None:
                legacy_parked_at = event.at
        elif kind in {"interaction_resolved", "interaction_resumed"}:
            if legacy_parked_at is not None:
                interaction_ms += max(0.0, (event.at - legacy_parked_at) * 1000.0)
                legacy_parked_at = None

    return tool_approval_ms + orphan_approval_ms, interaction_ms


def _compute_recovery(tools: Sequence[ToolRecord]) -> RecoveryStats:
    """统计 model_continue 失败后 2 个 step 内成功推进的自愈率。"""
    failures = [
        tool
        for tool in tools
        if tool.status != "ok" and tool.failure_disposition == "model_continue"
    ]
    if not failures:
        return RecoveryStats()
    recovered = 0
    for idx, failed in enumerate(tools):
        if failed.status == "ok" or failed.failure_disposition != "model_continue":
            continue
        failed_step = failed.step_index
        for later in tools[idx + 1 :]:
            if later.status != "ok":
                continue
            if (
                failed_step is None
                or later.step_index is None
                or later.step_index <= failed_step + 2
            ):
                recovered += 1
                break
    return RecoveryStats(
        model_continue_failures=len(failures),
        recovered_count=recovered,
        self_recovery_rate=round(recovered / len(failures), 4),
    )


def _detect_thrashing(
    tools: Sequence[ToolRecord],
    compactions: Sequence[CompactionRecord],
) -> list[str]:
    flags: list[str] = []

    # 1. same_tool_error_loop: 连续 >=3 次同一工具出现相同错误 code
    streak_key: tuple[str | None, str | None] | None = None
    streak = 0
    for tool in tools:
        if tool.status != "ok" and tool.name is not None:
            key = (tool.name, tool.code or tool.status)
            if key == streak_key:
                streak += 1
            else:
                streak_key = key
                streak = 1
            if streak >= 3:
                flags.append("same_tool_error_loop")
                break
        else:
            streak_key = None
            streak = 0

    # 2. redundant_read_spin: 连续 >=5 次同类只读工具且期间无写/执行推进
    read_streak = 0
    for tool in tools:
        name = tool.name or ""
        if name in _READ_TOOL_NAMES:
            read_streak += 1
            if read_streak >= 5:
                flags.append("redundant_read_spin")
                break
        elif name in _WRITE_TOOL_NAMES or name not in _READ_TOOL_NAMES:
            read_streak = 0

    # 3. compaction_storm: 单次运行内触发 >=3 次压缩
    if len(compactions) >= 3:
        flags.append("compaction_storm")

    return flags


def project_diagnostics(
    snapshot: RunSnapshot,
    *,
    wall_clock_ms: float | None,
    requests: Sequence[RequestObservation],
    tools: Sequence[ToolRecord],
    compactions: Sequence[CompactionRecord],
    totals: UsageView | None,
    usage_complete: bool,
    model: str | None = None,
    pricing: PricingTable | None = None,
) -> RunDiagnostics:
    model_ms = sum(req.duration_ms for req in requests if req.duration_ms is not None)
    tool_exec_ms = sum(
        (tool.exec_ms if tool.exec_ms is not None else tool.duration_ms or 0.0)
        for tool in tools
    )
    approval_wait_ms, interaction_wait_ms = _human_wait_breakdown_from_events(
        snapshot.events, tools
    )
    human_wait_ms = approval_wait_ms + interaction_wait_ms
    active_ms = (
        max(0.0, wall_clock_ms - human_wait_ms) if wall_clock_ms is not None else None
    )

    origin_counts = Counter(
        tool.failure_origin
        for tool in tools
        if tool.failure_origin is not None and tool.status != "ok"
    )
    tool_errors = sum(1 for tool in tools if tool.status != "ok")

    cache_ratio: float | None = None
    if (
        totals is not None
        and totals.input_tokens is not None
        and totals.input_tokens > 0
        and totals.cached_input_tokens is not None
    ):
        cache_ratio = round(min(1.0, totals.cached_input_tokens / totals.input_tokens), 4)

    return RunDiagnostics(
        time=TimeBreakdown(
            wall_clock_ms=wall_clock_ms,
            model_ms=round(model_ms, 3),
            tool_exec_ms=round(tool_exec_ms, 3),
            approval_wait_ms=round(approval_wait_ms, 3),
            interaction_wait_ms=round(interaction_wait_ms, 3),
            human_wait_ms=round(human_wait_ms, 3),
            active_duration_ms=round(active_ms, 3) if active_ms is not None else None,
        ),
        failure_origins=dict(sorted(origin_counts.items())),
        tool_error_count=tool_errors,
        recovery=_compute_recovery(tools),
        thrashing_flags=_detect_thrashing(tools, compactions),
        cache_read_ratio=cache_ratio,
        estimated_cost=estimate_cost(
            totals, model=model, usage_complete=usage_complete, pricing=pricing
        ),
    )
