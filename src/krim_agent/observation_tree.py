"""4 层多步/多 Agent 因果 Trace 树与工作区观测聚合（O1）。

完全纯只读投影：将同一会话下的多轮 Turn、Goal 自动续跑与 Subagent 子代理树
拼接为统一因果图，计算跨轮/跨 Agent 诊断指标，并可直接映射为 Langfuse v3 OTLP 包。
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field

from krim_agent.contracts import StrictModel
from krim_agent.observation_diagnostics import RecoveryStats
from krim_agent.observation_views import TurnObservation, UsageView
from krim_agent.otel_mapper import RedactionLevel, build_otlp_export_payload

if TYPE_CHECKING:
    from krim_agent.runtime.contracts import RunSnapshot

_SUBAGENT_TOOL_PREFIXES = ("subagent_", "agent_", "spawn", "delegate", "send_message", "collab_")


class GoalSummary(StrictModel):
    goal_id: str
    status: str
    revision: int
    criteria_count: int = 0
    evidence_count: int = 0
    continuations_total: int = 0
    continuations_progressed: int = 0
    continuations_no_progress: int = 0
    origin_turn_id: str | None = None
    origin_run_id: str | None = None


class AgentNodeSummary(StrictModel):
    agent_id: str
    tree_id: str
    parent_id: str | None = None
    path: str
    role: str
    provider: str
    profile: str
    depth: int = 0
    status: str
    task_count: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0


class CollaborationDeliverySummary(StrictModel):
    delivery_id: str
    conversation_id: str
    message_id: str
    target_agent_id: str
    status: str
    code: str | None = None
    turn_id: str | None = None
    run_id: str | None = None
    reply_message_id: str | None = None
    created_at: float | None = None


class CollaborationSummary(StrictModel):
    conversation_ids: list[str] = Field(default_factory=list)
    conversation_count: int = 0
    participant_count: int = 0
    message_count: int = 0
    delivery_count: int = 0
    completed_deliveries: int = 0
    failed_deliveries: int = 0
    deliveries: list[CollaborationDeliverySummary] = Field(default_factory=list)


class WorkflowRunNode(StrictModel):
    node_id: str
    node_kind: Literal["root_turn", "goal_continuation", "subagent_child", "collab_delivery"]
    parent_run_id: str | None = None
    parent_span_id: str | None = None
    turn_id: str
    turn_ordinal: int | None = None
    agent_id: str | None = None
    agent_path: str | None = None
    depth: int = 0
    task_id: str | None = None
    tree_id: str | None = None
    delivery_id: str | None = None
    conversation_id: str | None = None
    observation: TurnObservation


class WorkflowSummary(StrictModel):
    workflow_kind: Literal["session", "goal_loop", "subagent_tree", "collaboration", "hybrid"]
    turn_count: int = 0
    run_count: int = 0
    child_run_count: int = 0
    agent_count: int = 0
    max_depth: int = 0
    wall_clock_ms: float | None = None
    active_duration_ms: float = 0.0
    human_wait_ms: float = 0.0
    model_ms: float = 0.0
    tool_exec_ms: float = 0.0
    parallel_speedup: float | None = None
    total_tokens: UsageView | None = None
    usage_complete: bool = False
    cache_read_ratio: float | None = None
    estimated_cost_usd: float | None = None
    failure_origins: dict[str, int] = Field(default_factory=dict)
    recovery: RecoveryStats = Field(default_factory=RecoveryStats)
    thrashing_flags: list[str] = Field(default_factory=list)


class WorkflowTraceTree(StrictModel):
    schema_version: Literal["workflow-trace/1"] = "workflow-trace/1"
    workspace_id: str
    session_id: str
    workflow_id: str
    workflow_trace_id: str
    external_trace_url: str | None = None
    summary: WorkflowSummary
    goal: GoalSummary | None = None
    agents: list[AgentNodeSummary] = Field(default_factory=list)
    collaboration: CollaborationSummary | None = None
    nodes: list[WorkflowRunNode] = Field(default_factory=list)
    truncated: bool = False


class ModelAnalytics(StrictModel):
    model: str
    gateway_id: str | None = None
    runs: int = 0
    completed: int = 0
    failed: int = 0
    success_rate: float | None = None
    avg_active_ms: float | None = None
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    estimated_cost_usd: float | None = None


class WorkspaceAnalytics(StrictModel):
    schema_version: Literal["workspace-analytics/1"] = "workspace-analytics/1"
    workspace_id: str
    sampled_runs: int = 0
    completed_runs: int = 0
    failed_runs: int = 0
    awaiting_runs: int = 0
    success_rate: float | None = None
    p50_active_ms: float | None = None
    p95_active_ms: float | None = None
    total_human_wait_ms: float = 0.0
    cache_read_ratio: float | None = None
    total_estimated_cost_usd: float | None = None
    failure_origins: dict[str, int] = Field(default_factory=dict)
    thrashing_counts: dict[str, int] = Field(default_factory=dict)
    recovery: RecoveryStats = Field(default_factory=RecoveryStats)
    by_model: list[ModelAnalytics] = Field(default_factory=list)


def _sum_usage_views(views: Sequence[UsageView]) -> UsageView | None:
    if not views:
        return None
    fields = (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "reasoning_output_tokens",
    )
    totals: dict[str, int | None] = {}
    for name in fields:
        vals = [getattr(view, name) for view in views if getattr(view, name) is not None]
        totals[name] = sum(vals) if vals else None
    return UsageView(**totals)


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    idx = (len(ordered) - 1) * pct
    low = math.floor(idx)
    high = math.ceil(idx)
    if low == high:
        return round(ordered[low], 3)
    frac = idx - low
    return round(ordered[low] * (1.0 - frac) + ordered[high] * frac, 3)


def _root_span_id(obs: TurnObservation) -> str:
    return next(
        (span.span_id for span in obs.trace.spans if span.kind == "run"),
        obs.run.run_id,
    )


def _infer_parent_tool_span(
    parent_obs: TurnObservation,
    child_created_at: float | None,
) -> str:
    """在未持久化显式 parent_span_id 时，按工具名与时间窗匹配最可能的委派工具 Span。"""
    candidates = [
        tool
        for tool in parent_obs.tools
        if tool.name and tool.name.startswith(_SUBAGENT_TOOL_PREFIXES)
    ]
    if not candidates:
        return _root_span_id(parent_obs)
    if child_created_at is None:
        return candidates[0].id
    containing = [
        tool
        for tool in candidates
        if tool.started_at <= child_created_at
        and (tool.ended_at is None or tool.ended_at >= child_created_at - 1.0)
    ]
    if containing:
        return containing[-1].id
    closest = min(candidates, key=lambda tool: abs(tool.started_at - child_created_at))
    return closest.id


def _detect_pair_ping_pong(
    exchanges: Sequence[tuple[str, str]],
    *,
    threshold: int = 6,
) -> bool:
    """检测同一对参与者之间连续 >= threshold 次交替往返（A->B, B->A, A->B...）。"""
    if len(exchanges) < threshold:
        return False
    active_pair: frozenset[str] | None = None
    prev_sender: str | None = None
    streak = 0
    for sender, receiver in exchanges:
        if not sender or not receiver or sender == receiver:
            active_pair = None
            prev_sender = None
            streak = 0
            continue
        pair = frozenset((sender, receiver))
        if pair == active_pair and sender != prev_sender:
            streak += 1
        else:
            active_pair = pair
            streak = 1
        prev_sender = sender
        if streak >= threshold:
            return True
    return False


def _detect_collab_ping_pong(messages: Sequence[Mapping[str, Any]], *, threshold: int = 6) -> bool:
    """按对话内 seq 检测两个不同发送者之间连续 >= threshold 次交替发言。"""
    by_conv: dict[str, list[Mapping[str, Any]]] = {}
    for msg in messages:
        conv_id = msg.get("conversation_id")
        if isinstance(conv_id, str):
            by_conv.setdefault(conv_id, []).append(msg)
    for conv_msgs in by_conv.values():
        ordered = sorted(
            conv_msgs,
            key=lambda m: (int(m.get("seq") or 0), float(m.get("created_at") or 0.0)),
        )
        speakers = [
            str(m["sender_key"])
            for m in ordered
            if isinstance(m.get("sender_key"), str) and m["sender_key"]
        ]
        if len(speakers) < threshold:
            continue
        pair: frozenset[str] | None = None
        streak = 0
        prev: str | None = None
        for speaker in speakers:
            if prev is None:
                prev = speaker
                streak = 1
                pair = None
                continue
            if speaker == prev:
                streak = 1
                pair = None
            elif pair is None:
                pair = frozenset((prev, speaker))
                streak = 2
            elif speaker in pair:
                streak += 1
            else:
                pair = frozenset((prev, speaker))
                streak = 2
            prev = speaker
            if streak >= threshold:
                return True
    return False


def _resolve_task_parent_span(
    task: Mapping[str, Any],
    parent_obs: TurnObservation | None,
    child_created_at: float | None,
) -> str | None:
    """优先使用显式 parent_span_id / parent_call_id，其次回退时间窗启发式。"""
    explicit_span = task.get("parent_span_id")
    if isinstance(explicit_span, str) and explicit_span:
        return explicit_span
    task_input = task.get("input")
    if isinstance(task_input, Mapping):
        input_span = task_input.get("parent_span_id")
        if isinstance(input_span, str) and input_span:
            return input_span
        input_call = task_input.get("parent_call_id")
        if isinstance(input_call, str) and input_call and parent_obs is not None:
            for tool in parent_obs.tools:
                if tool.call_id == input_call:
                    return tool.id
    if parent_obs is not None:
        return _infer_parent_tool_span(parent_obs, child_created_at)
    return None


def project_workflow_trace(
    *,
    workspace_id: str,
    session_id: str,
    root_turns: Sequence[tuple[int | None, TurnObservation]],
    goal_row: Mapping[str, Any] | None = None,
    continuations: Sequence[Mapping[str, Any]] = (),
    subagent_members: Sequence[Mapping[str, Any]] = (),
    subagent_tasks: Sequence[Mapping[str, Any]] = (),
    subagent_messages: Sequence[Mapping[str, Any]] = (),
    child_observations: Mapping[str, TurnObservation] = {},
    collab_conversations: Sequence[Mapping[str, Any]] = (),
    collab_members: Sequence[Mapping[str, Any]] = (),
    collab_messages: Sequence[Mapping[str, Any]] = (),
    collab_deliveries: Sequence[Mapping[str, Any]] = (),
    collab_execution_deliveries: Sequence[Mapping[str, Any]] = (),
    collab_observations: Mapping[str, TurnObservation] = {},
    external_url_builder: Callable[[str], str] | None = None,
    truncated: bool = False,
) -> WorkflowTraceTree:
    """将同一会话的多轮 Turn、Goal 续跑、Subagent 树与多 Agent 协作拼接为 4 层因果 Trace 树。"""
    continuation_turn_ids = {
        str(row["turn_id"]) for row in continuations if isinstance(row.get("turn_id"), str)
    }
    member_by_id = {str(m["id"]): m for m in subagent_members if m.get("id") is not None}

    nodes: list[WorkflowRunNode] = []
    obs_by_run_id: dict[str, TurnObservation] = {}
    included_run_ids: set[str] = set()

    for ordinal, obs in root_turns:
        obs_by_run_id[obs.run.run_id] = obs
        included_run_ids.add(obs.run.run_id)
        kind: Literal[
            "root_turn", "goal_continuation", "subagent_child", "collab_delivery"
        ] = "goal_continuation" if obs.turn_id in continuation_turn_ids else "root_turn"
        nodes.append(
            WorkflowRunNode(
                node_id=obs.run.run_id,
                node_kind=kind,
                parent_run_id=None,
                parent_span_id=None,
                turn_id=obs.turn_id,
                turn_ordinal=ordinal,
                agent_path="root",
                depth=0,
                observation=obs,
            )
        )

    # 先登记所有 child_observations 与 collab_observations，支持多层嵌套查找父节点
    for run_id, obs in child_observations.items():
        obs_by_run_id[run_id] = obs
    for run_id, obs in collab_observations.items():
        obs_by_run_id.setdefault(run_id, obs)

    # 按创建时间排序子任务并挂载到父 Run / 父 Span
    sorted_tasks = sorted(
        subagent_tasks,
        key=lambda row: (float(row.get("created_at") or 0.0), int(row.get("ordinal") or 0)),
    )
    task_counts: Counter[str] = Counter()
    task_completed: Counter[str] = Counter()
    task_failed: Counter[str] = Counter()

    for task in sorted_tasks:
        agent_id = str(task["agent_id"])
        task_counts[agent_id] += 1
        status = str(task.get("status") or "")
        if status == "completed":
            task_completed[agent_id] += 1
        elif status in {"error", "aborted", "max_tokens", "refusal", "interrupted"}:
            task_failed[agent_id] += 1

        task_run_id = task.get("run_id")
        if not isinstance(task_run_id, str) or task_run_id not in child_observations:
            continue
        obs = child_observations[task_run_id]
        member = member_by_id.get(agent_id, {})
        parent_run_id = (
            str(task["parent_run_id"]) if isinstance(task.get("parent_run_id"), str) else None
        )
        parent_obs = obs_by_run_id.get(parent_run_id) if parent_run_id is not None else None
        raw_created = task.get("created_at")
        created_at = (
            float(raw_created) if isinstance(raw_created, (int, float)) else obs.run.created_at
        )
        parent_span_id = _resolve_task_parent_span(task, parent_obs, created_at)

        depth = int(member.get("depth") or 1)
        path = str(member.get("path") or f"agent/{agent_id[:8]}")
        included_run_ids.add(task_run_id)
        nodes.append(
            WorkflowRunNode(
                node_id=task_run_id,
                node_kind="subagent_child",
                parent_run_id=parent_run_id,
                parent_span_id=parent_span_id,
                turn_id=obs.turn_id,
                agent_id=agent_id,
                agent_path=path,
                depth=depth,
                task_id=str(task["id"]),
                tree_id=str(task["tree_id"]),
                observation=obs,
            )
        )

    # 构造多 Agent 协作摘要与 Peer Delivery 节点
    collab_summary: CollaborationSummary | None = None
    extra_thrashing: list[str] = []
    if collab_conversations or collab_deliveries or collab_execution_deliveries or collab_messages:
        exec_by_delivery = {
            str(row["delivery_id"]): row
            for row in collab_execution_deliveries
            if row.get("delivery_id") is not None
        }
        msg_by_id = {
            str(row["id"]): row for row in collab_messages if row.get("id") is not None
        }
        delivery_summaries: list[CollaborationDeliverySummary] = []
        completed_deliveries = 0
        failed_deliveries = 0

        sorted_deliveries = sorted(
            collab_deliveries,
            key=lambda row: float(row.get("created_at") or 0.0),
        )
        for delivery in sorted_deliveries:
            did = str(delivery["id"])
            conv_id = str(delivery["conversation_id"])
            msg_id = str(delivery["message_id"])
            target_agent = str(delivery["target_agent_id"])
            d_status = str(delivery.get("status") or "")
            if d_status == "completed":
                completed_deliveries += 1
            elif d_status in {"failed", "cancelled"}:
                failed_deliveries += 1
            exec_row = exec_by_delivery.get(did, {})
            d_turn_id = (
                str(exec_row["turn_id"])
                if isinstance(exec_row.get("turn_id"), str)
                else str(delivery["launch_turn_id"])
                if isinstance(delivery.get("launch_turn_id"), str)
                else None
            )
            d_run_id = (
                str(exec_row["run_id"]) if isinstance(exec_row.get("run_id"), str) else None
            )
            delivery_summaries.append(
                CollaborationDeliverySummary(
                    delivery_id=did,
                    conversation_id=conv_id,
                    message_id=msg_id,
                    target_agent_id=target_agent,
                    status=d_status,
                    code=str(delivery["code"]) if isinstance(delivery.get("code"), str) else None,
                    turn_id=d_turn_id,
                    run_id=d_run_id,
                    reply_message_id=(
                        str(delivery["reply_message_id"])
                        if isinstance(delivery.get("reply_message_id"), str)
                        else None
                    ),
                    created_at=(
                        float(delivery["created_at"])
                        if isinstance(delivery.get("created_at"), (int, float))
                        else None
                    ),
                )
            )
            if (
                d_run_id is not None
                and d_run_id in collab_observations
                and d_run_id not in included_run_ids
            ):
                obs = collab_observations[d_run_id]
                src_msg = msg_by_id.get(msg_id, {})
                body = src_msg.get("body")
                origin = body.get("origin") if isinstance(body, Mapping) else None
                parent_run_id = (
                    str(origin["source_run_id"])
                    if isinstance(origin, Mapping)
                    and isinstance(origin.get("source_run_id"), str)
                    else (nodes[0].observation.run.run_id if nodes else None)
                )
                parent_obs = obs_by_run_id.get(parent_run_id) if parent_run_id else None
                d_created = (
                    float(delivery["created_at"])
                    if isinstance(delivery.get("created_at"), (int, float))
                    else obs.run.created_at
                )
                parent_span_id = (
                    _infer_parent_tool_span(parent_obs, d_created)
                    if parent_obs is not None
                    else None
                )
                included_run_ids.add(d_run_id)
                nodes.append(
                    WorkflowRunNode(
                        node_id=d_run_id,
                        node_kind="collab_delivery",
                        parent_run_id=parent_run_id,
                        parent_span_id=parent_span_id,
                        turn_id=obs.turn_id,
                        agent_id=target_agent,
                        agent_path=f"collab/{target_agent}",
                        depth=1,
                        delivery_id=did,
                        conversation_id=conv_id,
                        observation=obs,
                    )
                )

        conv_ids = sorted(
            {
                *(
                    str(c["id"])
                    for c in collab_conversations
                    if isinstance(c.get("id"), str)
                ),
                *(d.conversation_id for d in delivery_summaries),
                *(
                    str(m["conversation_id"])
                    for m in collab_messages
                    if isinstance(m.get("conversation_id"), str)
                ),
            }
        )
        participant_keys = {
            (str(m.get("conversation_id") or ""), str(m.get("participant_key") or ""))
            for m in collab_members
            if m.get("participant_key") is not None
        }
        collab_summary = CollaborationSummary(
            conversation_ids=conv_ids,
            conversation_count=len(conv_ids),
            participant_count=len(participant_keys),
            message_count=len(collab_messages),
            delivery_count=len(delivery_summaries),
            completed_deliveries=completed_deliveries,
            failed_deliveries=failed_deliveries,
            deliveries=delivery_summaries,
        )
        if _detect_collab_ping_pong(collab_messages):
            extra_thrashing.append("subagent_ping_pong")

    # 也检查 subagent_messages 是否存在双边乒乓空转
    if subagent_messages:
        ordered_msgs = sorted(
            (m for m in subagent_messages if m.get("kind") == "message"),
            key=lambda m: (float(m.get("accepted_at") or 0.0), int(m.get("seq") or 0)),
        )
        exchanges = [
            (str(m.get("sender_id") or ""), str(m.get("target_id") or ""))
            for m in ordered_msgs
        ]
        if _detect_pair_ping_pong(exchanges):
            extra_thrashing.append("subagent_ping_pong")

    # 构造 Goal 摘要与 goal_no_progress_spin 检测
    goal_summary: GoalSummary | None = None
    if goal_row is not None:
        progressed_count = sum(1 for row in continuations if row.get("progressed") is True)
        no_progress_count = sum(1 for row in continuations if row.get("progressed") is False)
        criteria = goal_row.get("completion_criteria")
        evidence = goal_row.get("evidence_refs")
        goal_summary = GoalSummary(
            goal_id=str(goal_row["goal_id"]),
            status=str(goal_row["status"]),
            revision=int(goal_row.get("revision") or 1),
            criteria_count=len(criteria) if isinstance(criteria, list) else 0,
            evidence_count=len(evidence) if isinstance(evidence, list) else 0,
            continuations_total=len(continuations),
            continuations_progressed=progressed_count,
            continuations_no_progress=no_progress_count,
            origin_turn_id=(
                str(goal_row["origin_turn_id"])
                if isinstance(goal_row.get("origin_turn_id"), str)
                else None
            ),
            origin_run_id=(
                str(goal_row["origin_run_id"])
                if isinstance(goal_row.get("origin_run_id"), str)
                else None
            ),
        )
        no_prog_streak = 0
        for row in continuations:
            if row.get("progressed") is False:
                no_prog_streak += 1
                if no_prog_streak >= 2:
                    extra_thrashing.append("goal_no_progress_spin")
                    break
            else:
                no_prog_streak = 0

    # 构造 Agent 拓扑摘要
    agents: list[AgentNodeSummary] = []
    for member in sorted(
        subagent_members,
        key=lambda row: (int(row.get("depth") or 0), str(row.get("path") or "")),
    ):
        agent_id = str(member["id"])
        agents.append(
            AgentNodeSummary(
                agent_id=agent_id,
                tree_id=str(member["tree_id"]),
                parent_id=(
                    str(member["parent_id"]) if isinstance(member.get("parent_id"), str) else None
                ),
                path=str(member["path"]),
                role=str(member["role"]),
                provider=str(member["provider"]),
                profile=str(member["profile"]),
                depth=int(member.get("depth") or 0),
                status=str(member["status"]),
                task_count=task_counts.get(agent_id, 0),
                completed_tasks=task_completed.get(agent_id, 0),
                failed_tasks=task_failed.get(agent_id, 0),
            )
        )

    child_nodes = [n for n in nodes if n.node_kind in {"subagent_child", "collab_delivery"}]
    root_nodes = [n for n in nodes if n.node_kind not in {"subagent_child", "collab_delivery"}]
    if len(child_nodes) >= 2 and sum(1 for a in agents if a.failed_tasks > 0) >= 2:
        extra_thrashing.append("subagent_failure_cascade")

    # 聚合时间、Token、成本、归因与自愈率
    starts = [n.observation.run.created_at for n in nodes]
    ends = [
        n.observation.run.finished_at
        for n in nodes
        if n.observation.run.finished_at is not None
    ]
    wall_ms = (
        round(max(0.0, (max(ends) - min(starts)) * 1000.0), 3) if starts and ends else None
    )

    active_ms = 0.0
    human_wait_ms = 0.0
    model_ms = 0.0
    tool_exec_ms = 0.0
    child_active_ms = 0.0
    root_active_ms = 0.0
    origins: Counter[str] = Counter()
    thrashing: list[str] = []
    seen_flags: set[str] = set()
    mc_failures = 0
    mc_recovered = 0
    usage_views: list[UsageView] = []
    usage_complete = bool(nodes)
    cost_sum = 0.0
    has_cost = False

    for node in nodes:
        obs = node.observation
        if obs.usage.totals is not None:
            usage_views.append(obs.usage.totals)
        if not obs.usage.usage_complete:
            usage_complete = False
        diag = obs.diagnostics
        if diag is not None:
            node_active = diag.time.active_duration_ms or 0.0
            active_ms += node_active
            if node.node_kind in {"subagent_child", "collab_delivery"}:
                child_active_ms += node_active
            else:
                root_active_ms += node_active
            human_wait_ms += diag.time.human_wait_ms
            model_ms += diag.time.model_ms
            tool_exec_ms += diag.time.tool_exec_ms
            origins.update(diag.failure_origins)
            mc_failures += diag.recovery.model_continue_failures
            mc_recovered += diag.recovery.recovered_count
            for flag in diag.thrashing_flags:
                if flag not in seen_flags:
                    seen_flags.add(flag)
                    thrashing.append(flag)
            if diag.estimated_cost is not None:
                cost_sum += diag.estimated_cost.usd
                has_cost = True

    for flag in extra_thrashing:
        if flag not in seen_flags:
            seen_flags.add(flag)
            thrashing.append(flag)

    total_tokens = _sum_usage_views(usage_views)
    cache_ratio: float | None = None
    if (
        total_tokens is not None
        and total_tokens.input_tokens
        and total_tokens.cached_input_tokens is not None
    ):
        cache_ratio = round(
            min(1.0, total_tokens.cached_input_tokens / total_tokens.input_tokens), 4
        )

    speedup: float | None = None
    if child_nodes and root_active_ms > 0.0:
        speedup = round(child_active_ms / root_active_ms, 3)

    has_goal = goal_summary is not None and goal_summary.continuations_total > 0
    has_subagents = any(n.node_kind == "subagent_child" for n in nodes)
    has_collab = collab_summary is not None and (
        collab_summary.delivery_count > 0 or collab_summary.message_count > 0
    )
    active_dims = sum((has_goal, has_subagents, has_collab))
    workflow_kind: Literal["session", "goal_loop", "subagent_tree", "collaboration", "hybrid"]
    if active_dims >= 2:
        workflow_kind = "hybrid"
    elif has_collab:
        workflow_kind = "collaboration"
    elif has_subagents:
        workflow_kind = "subagent_tree"
    elif has_goal:
        workflow_kind = "goal_loop"
    else:
        workflow_kind = "session"

    workflow_id = (
        goal_summary.goal_id
        if goal_summary is not None
        else collab_summary.conversation_ids[0]
        if collab_summary is not None and collab_summary.conversation_ids
        else session_id
    )
    workflow_trace_id = (
        root_nodes[0].observation.run.trace_id
        if root_nodes
        else nodes[0].observation.run.trace_id
        if nodes
        else session_id.replace("-", "").ljust(32, "0")[:32]
    )

    recovery = RecoveryStats(
        model_continue_failures=mc_failures,
        recovered_count=mc_recovered,
        self_recovery_rate=round(mc_recovered / mc_failures, 4) if mc_failures else None,
    )
    summary = WorkflowSummary(
        workflow_kind=workflow_kind,
        turn_count=len(root_nodes),
        run_count=len(nodes),
        child_run_count=len(child_nodes),
        agent_count=len(agents),
        max_depth=max((n.depth for n in nodes), default=0),
        wall_clock_ms=wall_ms,
        active_duration_ms=round(active_ms, 3),
        human_wait_ms=round(human_wait_ms, 3),
        model_ms=round(model_ms, 3),
        tool_exec_ms=round(tool_exec_ms, 3),
        parallel_speedup=speedup,
        total_tokens=total_tokens,
        usage_complete=usage_complete,
        cache_read_ratio=cache_ratio,
        estimated_cost_usd=round(cost_sum, 8) if has_cost else None,
        failure_origins=dict(sorted(origins.items())),
        recovery=recovery,
        thrashing_flags=thrashing,
    )
    return WorkflowTraceTree(
        workspace_id=workspace_id,
        session_id=session_id,
        workflow_id=workflow_id,
        workflow_trace_id=workflow_trace_id,
        external_trace_url=(
            external_url_builder(workflow_trace_id) if external_url_builder is not None else None
        ),
        summary=summary,
        goal=goal_summary,
        agents=agents,
        collaboration=collab_summary,
        nodes=nodes,
        truncated=truncated,
    )


def workflow_to_otlp_payload(
    tree: WorkflowTraceTree,
    *,
    service_name: str = "krim-agent",
    service_version: str = "0.4.0a1",
    redaction_level: RedactionLevel = "metadata_only",
    snapshots_by_run: Mapping[str, RunSnapshot] | None = None,
) -> dict[str, Any]:
    """将完整 4 层 WorkflowTraceTree 转为可直推 Langfuse v3 的嵌套 OTLP JSON 包。"""
    child_links: dict[str, tuple[str, str]] = {}
    agent_paths: dict[str, str] = {}
    observations: list[TurnObservation] = []

    for node in tree.nodes:
        observations.append(node.observation)
        if node.agent_path:
            agent_paths[node.observation.run.run_id] = node.agent_path
        if node.parent_span_id is not None:
            child_links[node.observation.run.run_id] = (
                tree.workflow_trace_id,
                node.parent_span_id,
            )

    return build_otlp_export_payload(
        observations,
        service_name=service_name,
        service_version=service_version,
        workflow_trace_id=tree.workflow_trace_id,
        workflow_id=tree.workflow_id,
        child_links=child_links,
        agent_paths=agent_paths,
        redaction_level=redaction_level,
        snapshots_by_run=snapshots_by_run,
    )


def project_analytics(
    workspace_id: str,
    observations: Sequence[TurnObservation],
) -> WorkspaceAnalytics:
    """跨授权 Run 聚合成功率、归因、自愈率、异常告警、P50/P95 与按模型成本分布。"""
    completed = 0
    failed = 0
    awaiting = 0
    active_samples: list[float] = []
    total_human_wait = 0.0
    total_input = 0
    total_cached = 0
    has_cached = False
    cost_sum = 0.0
    has_cost = False
    origins: Counter[str] = Counter()
    thrashing: Counter[str] = Counter()
    mc_failures = 0
    mc_recovered = 0

    by_model_buckets: dict[tuple[str, str | None], dict[str, Any]] = {}

    for obs in observations:
        status = obs.run.status
        if status == "completed":
            completed += 1
        elif status == "awaiting":
            awaiting += 1
        elif status in {"failed", "aborted", "interrupted"}:
            failed += 1

        model_name = (
            obs.configuration.model
            if obs.configuration is not None and obs.configuration.model
            else "unknown"
        )
        gateway_id = obs.configuration.gateway_id if obs.configuration is not None else None
        bucket = by_model_buckets.setdefault(
            (model_name, gateway_id),
            {
                "runs": 0,
                "completed": 0,
                "failed": 0,
                "active_ms": [],
                "input_tokens": 0,
                "output_tokens": 0,
                "has_tokens": False,
                "cost_usd": 0.0,
                "has_cost": False,
            },
        )
        bucket["runs"] += 1
        if status == "completed":
            bucket["completed"] += 1
        elif status in {"failed", "aborted", "interrupted"}:
            bucket["failed"] += 1

        totals = obs.usage.totals
        if totals is not None:
            if totals.input_tokens is not None:
                total_input += totals.input_tokens
                bucket["input_tokens"] += totals.input_tokens
                bucket["has_tokens"] = True
            if totals.output_tokens is not None:
                bucket["output_tokens"] += totals.output_tokens
                bucket["has_tokens"] = True
            if totals.cached_input_tokens is not None:
                total_cached += totals.cached_input_tokens
                has_cached = True

        diag = obs.diagnostics
        if diag is not None:
            if diag.time.active_duration_ms is not None:
                active_samples.append(diag.time.active_duration_ms)
                bucket["active_ms"].append(diag.time.active_duration_ms)
            total_human_wait += diag.time.human_wait_ms
            origins.update(diag.failure_origins)
            thrashing.update(diag.thrashing_flags)
            mc_failures += diag.recovery.model_continue_failures
            mc_recovered += diag.recovery.recovered_count
            if diag.estimated_cost is not None:
                cost_sum += diag.estimated_cost.usd
                has_cost = True
                bucket["cost_usd"] += diag.estimated_cost.usd
                bucket["has_cost"] = True

    terminal_count = completed + failed
    by_model = [
        ModelAnalytics(
            model=model,
            gateway_id=gw,
            runs=b["runs"],
            completed=b["completed"],
            failed=b["failed"],
            success_rate=(
                round(b["completed"] / (b["completed"] + b["failed"]), 4)
                if (b["completed"] + b["failed"]) > 0
                else None
            ),
            avg_active_ms=(
                round(sum(b["active_ms"]) / len(b["active_ms"]), 3) if b["active_ms"] else None
            ),
            total_input_tokens=b["input_tokens"] if b["has_tokens"] else None,
            total_output_tokens=b["output_tokens"] if b["has_tokens"] else None,
            estimated_cost_usd=round(b["cost_usd"], 8) if b["has_cost"] else None,
        )
        for (model, gw), b in sorted(by_model_buckets.items())
    ]

    return WorkspaceAnalytics(
        workspace_id=workspace_id,
        sampled_runs=len(observations),
        completed_runs=completed,
        failed_runs=failed,
        awaiting_runs=awaiting,
        success_rate=round(completed / terminal_count, 4) if terminal_count > 0 else None,
        p50_active_ms=_percentile(active_samples, 0.50),
        p95_active_ms=_percentile(active_samples, 0.95),
        total_human_wait_ms=round(total_human_wait, 3),
        cache_read_ratio=(
            round(min(1.0, total_cached / total_input), 4)
            if has_cached and total_input > 0
            else None
        ),
        total_estimated_cost_usd=round(cost_sum, 8) if has_cost else None,
        failure_origins=dict(sorted(origins.items())),
        thrashing_counts=dict(sorted(thrashing.items())),
        recovery=RecoveryStats(
            model_continue_failures=mc_failures,
            recovered_count=mc_recovered,
            self_recovery_rate=round(mc_recovered / mc_failures, 4) if mc_failures else None,
        ),
        by_model=by_model,
    )
