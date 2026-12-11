"""只读观测API；授权沿用会话服务入口与Trace索引查询，聚合仅覆盖返回页。

列表不经 /traces 的服务端字面量校验（其不含awaiting），改用同一存储查询与
同scope游标，保证真实停靠记录可见；单run投影失败降级为unavailable，不扩散。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, FastAPI, Query, Request
from sqlalchemy import func, select

from krim_agent.contracts import RunStatus, ServiceError
from krim_agent.observation_tree import (
    WorkflowTraceTree,
    WorkspaceAnalytics,
    project_analytics,
    project_workflow_trace,
)
from krim_agent.observation_views import (
    CompactionRecord,
    ObservationItem,
    ObservationPage,
    ObservationScope,
    TurnObservation,
    project_compaction_row,
    project_detail,
    project_summary,
)
from krim_agent.otel_exporter import ExporterStatus
from krim_agent.runtime.contracts import RunSnapshot
from krim_agent.sessions.service import (
    SessionService,
    _decode_trace_cursor,
    _encode_trace_cursor,
    _trace_cursor_scope,
)
from krim_agent.sessions.types import TraceIndexItem
from krim_agent.storage import sessions as session_sql
from krim_agent.storage.collaboration_execution_models import (
    execution_deliveries,
    execution_segments,
    execution_threads,
)
from krim_agent.storage.collaboration_models import (
    collab_conversations,
    collab_deliveries,
    collab_members,
    collab_messages,
)
from krim_agent.storage.goal_models import goal_continuations, session_goals
from krim_agent.storage.models import compactions, turns
from krim_agent.storage.sqlite import SQLiteStore
from krim_agent.storage.subagent_models import (
    subagent_child_runs,
    subagent_members,
    subagent_messages,
    subagent_tasks,
    subagent_trees,
)

from .sessions import application as request_application
from .sessions import principal as request_principal
from .sessions import service as session_service

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection


def _admit(sessions: SessionService, store: SQLiteStore) -> None:
    """与SessionService.traces相同的准入检查（公开属性复核）。"""
    if sessions.closed:
        raise ServiceError("closed", 503)
    if not store.healthy or sessions.failure:
        raise ServiceError("storage_unavailable", 503)


async def _compaction_pass_counts(store: SQLiteStore, run_ids: Sequence[str]) -> dict[str, int]:
    if not run_ids or store.schema_version < 4:
        return {}

    async def operation(conn: AsyncConnection) -> dict[str, int]:
        rows = (
            await conn.execute(
                select(compactions.c.run_id, func.count())
                .where(compactions.c.run_id.in_(run_ids))
                .group_by(compactions.c.run_id)
            )
        ).all()
        return {str(row[0]): int(row[1]) for row in rows}

    return await store.work_read(operation)


async def _compaction_rows(
    store: SQLiteStore, run_id: str, session_id: str
) -> list[CompactionRecord]:
    if store.schema_version < 4:
        return []

    async def operation(conn: AsyncConnection) -> list[dict[str, object]]:
        rows = (
            (
                await conn.execute(
                    select(compactions)
                    .where(compactions.c.run_id == run_id)
                    .order_by(compactions.c.pass_index)
                )
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    return [project_compaction_row(row, session_id) for row in await store.work_read(operation)]


async def _compaction_rows_batch(
    store: SQLiteStore, run_sessions: dict[str, str]
) -> dict[str, list[CompactionRecord]]:
    if not run_sessions or store.schema_version < 4:
        return {}
    run_ids = list(run_sessions.keys())

    async def operation(conn: AsyncConnection) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        chunk_size = 400
        for offset in range(0, len(run_ids), chunk_size):
            chunk = run_ids[offset : offset + chunk_size]
            rows = (
                (
                    await conn.execute(
                        select(compactions)
                        .where(compactions.c.run_id.in_(chunk))
                        .order_by(compactions.c.run_id, compactions.c.pass_index)
                    )
                )
                .mappings()
                .all()
            )
            out.extend(dict(row) for row in rows)
        return out

    grouped: dict[str, list[CompactionRecord]] = {}
    for row in await store.work_read(operation):
        run_id = str(row["run_id"])
        sid = run_sessions.get(run_id, "")
        grouped.setdefault(run_id, []).append(project_compaction_row(row, sid))
    return grouped


def mount_observations(app: FastAPI) -> None:
    router = APIRouter()

    @router.get("/v2/workspaces/{workspace_id}/observations", response_model=ObservationPage)
    async def listing(
        workspace_id: str,
        request: Request,
        limit: int = Query(default=20, ge=1, le=50),
        cursor: str | None = None,
        status: RunStatus | None = None,
        session_id: str | None = None,
    ) -> ObservationPage:
        sessions = session_service(request)
        principal = request_principal(request)
        membership = principal.member(workspace_id)
        store = request_application(request).store
        _admit(sessions, store)
        if session_id is not None and (not session_id or len(session_id) > 128):
            raise ServiceError("invalid_input", 422)
        scope = _trace_cursor_scope(
            principal, workspace_id, membership.role, limit, status, session_id, None
        )
        before = _decode_trace_cursor(cursor, scope)
        rows = await session_sql.list_trace_index(
            store,
            workspace_id,
            principal.principal_id,
            membership.role == "admin",
            limit,
            status=status,
            session_id=session_id,
            before=before,
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        run_ids = [str(row["run_id"]) for row in rows]
        counts = await _compaction_pass_counts(store, run_ids)
        snapshots_map, errors_map = await store.snapshots_batch(run_ids)
        items: list[ObservationItem] = []
        for row in rows:
            run_id = str(row["run_id"])
            try:
                if run_id in errors_map:
                    raise errors_map[run_id]
                snapshot = snapshots_map.get(run_id)
                if snapshot is None:
                    raise ServiceError("not_found", 404)
                context = snapshot.session_context
                if (
                    context is None
                    or context.workspace_id != workspace_id
                    or context.session_id != row["session_id"]
                    or context.turn_id != row["turn_id"]
                ):
                    raise ServiceError("facts_corrupt")
            except ServiceError as error:
                # 单条run事实损坏/缺失不拖垮整页；存储整体故障仍按503上抛。
                if error.code in {"facts_corrupt", "not_found"} or (
                    error.code == "storage_unavailable" and store.healthy
                ):
                    items.append(
                        project_summary(
                            row,
                            None,
                            compaction_passes=counts.get(run_id, 0),
                            error=error.code,
                        )
                    )
                    continue
                raise
            items.append(
                project_summary(row, snapshot, compaction_passes=counts.get(run_id, 0))
            )
        next_cursor = (
            # The shared cursor encoder only reads run_id and created_at.
            _encode_trace_cursor(scope, cast(TraceIndexItem, items[-1]))
            if has_more and rows
            else None
        )
        return ObservationPage(
            scope=ObservationScope(
                workspace_id=workspace_id,
                role=membership.role,
                status=status,
                session_id=session_id,
                limit=limit,
            ),
            items=items,
            next_cursor=next_cursor,
        )

    @router.get(
        "/v2/workspaces/{workspace_id}/sessions/{session_id}/turns/{turn_id}/observations",
        response_model=TurnObservation,
    )
    async def detail(
        workspace_id: str, session_id: str, turn_id: str, request: Request
    ) -> TurnObservation:
        sessions = session_service(request)
        principal = request_principal(request)
        await sessions.get(principal, workspace_id, session_id)
        turn = await sessions.turn(principal, workspace_id, session_id, turn_id)
        if turn.run_id is None:
            raise ServiceError("not_terminal", 409)
        store = request_application(request).store
        snapshot = await store.snapshot(turn.run_id)
        context = snapshot.session_context
        if context is None and turn.status in {"queued", "running"}:
            raise ServiceError("not_terminal", 409)
        if (
            context is None
            or context.session_id != session_id
            or context.turn_id != turn_id
            or context.workspace_id != workspace_id
        ):
            raise ServiceError("facts_corrupt")
        rows = await _compaction_rows(store, turn.run_id, session_id)
        history_turns: int | None
        if snapshot.work is not None:
            history_turns = len(snapshot.work.source_refs)
        else:
            frozen = getattr(context, "frozen", None)
            legacy = getattr(context, "context", None)
            history_turns = (
                len(frozen.sources)
                if frozen is not None
                else len(legacy.sources)
                if legacy is not None
                else None
            )
        application = request_application(request)
        return project_detail(
            snapshot,
            session_id=session_id,
            turn_id=turn_id,
            compactions=rows,
            history_turns=history_turns,
            pricing=application.pricing_table,
        )

    async def _build_session_tree(
        workspace_id: str, session_id: str, request: Request, *, max_nodes: int = 200
    ) -> tuple[WorkflowTraceTree, dict[str, RunSnapshot]]:
        sessions = session_service(request)
        principal = request_principal(request)
        await sessions.get(principal, workspace_id, session_id)
        application = request_application(request)
        store = application.store
        _admit(sessions, store)

        async def load_meta(
            conn: AsyncConnection,
        ) -> tuple[
            list[dict[str, object]],
            dict[str, object] | None,
            list[dict[str, object]],
            list[dict[str, object]],
            list[dict[str, object]],
            list[dict[str, object]],
            list[dict[str, object]],
            set[str],
        ]:
            turn_rows = [
                dict(row)
                for row in (
                    await conn.execute(
                        select(turns.c.id, turns.c.ordinal, turns.c.run_id)
                        .where(
                            turns.c.session_id == session_id,
                            turns.c.workspace_id == workspace_id,
                        )
                        .order_by(turns.c.ordinal)
                    )
                )
                .mappings()
                .all()
            ]
            goal_row: dict[str, object] | None = None
            cont_rows: list[dict[str, object]] = []
            if store.schema_version >= 15:
                found_goal = (
                    (
                        await conn.execute(
                            select(session_goals).where(session_goals.c.session_id == session_id)
                        )
                    )
                    .mappings()
                    .first()
                )
                goal_row = dict(found_goal) if found_goal is not None else None
                cont_rows = [
                    dict(row)
                    for row in (
                        await conn.execute(
                            select(goal_continuations)
                            .where(goal_continuations.c.session_id == session_id)
                            .order_by(goal_continuations.c.created_at)
                        )
                    )
                    .mappings()
                    .all()
                ]
            member_rows: list[dict[str, object]] = []
            task_rows: list[dict[str, object]] = []
            child_rows: list[dict[str, object]] = []
            sub_msg_rows: list[dict[str, object]] = []
            if store.schema_version >= 20:
                tree_ids = [
                    str(r[0])
                    for r in (
                        await conn.execute(
                            select(subagent_trees.c.id).where(
                                subagent_trees.c.session_id == session_id
                            )
                        )
                    ).all()
                ]
                if tree_ids:
                    member_rows = [
                        dict(row)
                        for row in (
                            await conn.execute(
                                select(subagent_members).where(
                                    subagent_members.c.tree_id.in_(tree_ids)
                                )
                            )
                        )
                        .mappings()
                        .all()
                    ]
                    task_rows = [
                        dict(row)
                        for row in (
                            await conn.execute(
                                select(subagent_tasks).where(
                                    subagent_tasks.c.tree_id.in_(tree_ids)
                                )
                            )
                        )
                        .mappings()
                        .all()
                    ]
                    child_rows = [
                        dict(row)
                        for row in (
                            await conn.execute(
                                select(subagent_child_runs).where(
                                    subagent_child_runs.c.tree_id.in_(tree_ids)
                                )
                            )
                        )
                        .mappings()
                        .all()
                    ]
                    sub_msg_rows = [
                        dict(row)
                        for row in (
                            await conn.execute(
                                select(subagent_messages).where(
                                    subagent_messages.c.tree_id.in_(tree_ids)
                                )
                            )
                        )
                        .mappings()
                        .all()
                    ]
            conv_ids: set[str] = set()
            if store.schema_version >= 23:
                try:
                    seg_conv_ids = (
                        await conn.execute(
                            select(execution_threads.c.conversation_id)
                            .select_from(
                                execution_segments.join(
                                    execution_threads,
                                    execution_segments.c.thread_id == execution_threads.c.id,
                                )
                            )
                            .where(execution_segments.c.session_id == session_id)
                        )
                    ).all()
                    conv_ids.update(str(r[0]) for r in seg_conv_ids if r[0] is not None)
                except Exception:
                    pass
            return (
                turn_rows,
                goal_row,
                cont_rows,
                member_rows,
                task_rows,
                child_rows,
                sub_msg_rows,
                conv_ids,
            )

        (
            turn_rows,
            goal_row,
            cont_rows,
            member_rows,
            task_rows,
            child_rows,
            sub_msg_rows,
            conv_ids,
        ) = await store.work_read(load_meta)
        truncated = False
        remaining_budget = max_nodes
        run_turn_rows = [row for row in turn_rows if isinstance(row.get("run_id"), str)]
        if len(run_turn_rows) > remaining_budget:
            run_turn_rows = run_turn_rows[:remaining_budget]
            truncated = True
        remaining_budget = max(0, remaining_budget - len(run_turn_rows))

        child_turn_by_run_all = {
            str(r["run_id"]): str(r.get("owner_turn_id") or r["task_id"]) for r in child_rows
        }
        child_items = list(child_turn_by_run_all.items())
        if len(child_items) > remaining_budget:
            child_items = child_items[:remaining_budget]
            truncated = True
        remaining_budget = max(0, remaining_budget - len(child_items))
        child_turn_by_run = dict(child_items)

        root_run_ids = [str(row["run_id"]) for row in run_turn_rows]
        batch_ids = [*root_run_ids, *child_turn_by_run.keys()]
        batch_snaps, _ = await store.snapshots_batch(batch_ids)
        comp_by_run = await _compaction_rows_batch(
            store, {run_id: session_id for run_id in root_run_ids}
        )

        snapshots_by_run: dict[str, RunSnapshot] = {}
        root_turns: list[tuple[int | None, TurnObservation]] = []
        for row in run_turn_rows:
            run_id = str(row["run_id"])
            snap = batch_snaps.get(run_id)
            if snap is None:
                continue
            comp_rows = comp_by_run.get(run_id, [])
            snapshots_by_run[run_id] = snap
            for event in snap.events:
                if event.kind in {"tool_start", "tool_end"}:
                    args = event.data.get("arguments")
                    if isinstance(args, dict):
                        arg_conv = args.get("conversation_id")
                        if isinstance(arg_conv, str):
                            conv_ids.add(arg_conv)
                    val = event.data.get("value")
                    if isinstance(val, dict):
                        val_conv = val.get("conversation_id")
                        if isinstance(val_conv, str):
                            conv_ids.add(val_conv)
            ordinal = row.get("ordinal")
            obs = project_detail(
                snap,
                session_id=session_id,
                turn_id=str(row["id"]),
                compactions=comp_rows,
                history_turns=None,
                pricing=application.pricing_table,
            )
            root_turns.append((int(ordinal) if isinstance(ordinal, int) else None, obs))

        child_observations: dict[str, TurnObservation] = {}
        for run_id, owner_turn in child_turn_by_run.items():
            snap = batch_snaps.get(run_id)
            if snap is None:
                continue
            snapshots_by_run[run_id] = snap
            child_observations[run_id] = project_detail(
                snap,
                session_id=session_id,
                turn_id=owner_turn,
                compactions=(),
                history_turns=None,
                pricing=application.pricing_table,
            )

        collab_conv_rows: list[dict[str, object]] = []
        collab_member_rows: list[dict[str, object]] = []
        collab_msg_rows: list[dict[str, object]] = []
        collab_delivery_rows: list[dict[str, object]] = []
        collab_exec_rows: list[dict[str, object]] = []
        collab_observations: dict[str, TurnObservation] = {}

        if conv_ids and store.schema_version >= 23:
            ordered_convs = sorted(conv_ids)

            async def load_collab(
                conn: AsyncConnection,
            ) -> tuple[
                list[dict[str, object]],
                list[dict[str, object]],
                list[dict[str, object]],
                list[dict[str, object]],
                list[dict[str, object]],
            ]:
                convs = [
                    dict(r)
                    for r in (
                        await conn.execute(
                            select(collab_conversations).where(
                                collab_conversations.c.id.in_(ordered_convs),
                                collab_conversations.c.workspace_id == workspace_id,
                            )
                        )
                    )
                    .mappings()
                    .all()
                ]
                allowed_ids = [str(r["id"]) for r in convs]
                if not allowed_ids:
                    return [], [], [], [], []
                members = [
                    dict(r)
                    for r in (
                        await conn.execute(
                            select(collab_members).where(
                                collab_members.c.conversation_id.in_(allowed_ids)
                            )
                        )
                    )
                    .mappings()
                    .all()
                ]
                msgs = [
                    dict(r)
                    for r in (
                        await conn.execute(
                            select(collab_messages)
                            .where(collab_messages.c.conversation_id.in_(allowed_ids))
                            .order_by(collab_messages.c.seq)
                        )
                    )
                    .mappings()
                    .all()
                ]
                deliveries = [
                    dict(r)
                    for r in (
                        await conn.execute(
                            select(collab_deliveries).where(
                                collab_deliveries.c.conversation_id.in_(allowed_ids)
                            )
                        )
                    )
                    .mappings()
                    .all()
                ]
                delivery_ids = [str(r["id"]) for r in deliveries]
                execs: list[dict[str, object]] = []
                if delivery_ids:
                    execs = [
                        dict(r)
                        for r in (
                            await conn.execute(
                                select(execution_deliveries).where(
                                    execution_deliveries.c.delivery_id.in_(delivery_ids)
                                )
                            )
                        )
                        .mappings()
                        .all()
                    ]
                return convs, members, msgs, deliveries, execs

            try:
                (
                    collab_conv_rows,
                    collab_member_rows,
                    collab_msg_rows,
                    collab_delivery_rows,
                    collab_exec_rows,
                ) = await store.work_read(load_collab)
            except Exception:
                pass

            collab_candidates: list[tuple[str, object]] = []
            seen_collab_ids: set[str] = set()
            for exec_row in collab_exec_rows:
                d_run_id = exec_row.get("run_id")
                if (
                    not isinstance(d_run_id, str)
                    or d_run_id in snapshots_by_run
                    or d_run_id in seen_collab_ids
                ):
                    continue
                seen_collab_ids.add(d_run_id)
                collab_candidates.append((d_run_id, exec_row.get("turn_id")))
            if len(collab_candidates) > remaining_budget:
                collab_candidates = collab_candidates[:remaining_budget]
                truncated = True
            collab_snaps, _ = await store.snapshots_batch(
                [run_id for run_id, _ in collab_candidates]
            )
            for d_run_id, d_turn_id in collab_candidates:
                snap = collab_snaps.get(d_run_id)
                if snap is None:
                    continue
                snapshots_by_run[d_run_id] = snap
                ctx = snap.session_context
                d_sid = (
                    str(ctx.session_id)
                    if ctx is not None and isinstance(getattr(ctx, "session_id", None), str)
                    else session_id
                )
                collab_observations[d_run_id] = project_detail(
                    snap,
                    session_id=d_sid,
                    turn_id=str(d_turn_id) if isinstance(d_turn_id, str) else d_run_id,
                    compactions=(),
                    history_turns=None,
                    pricing=application.pricing_table,
                )

        exporter = application.otlp_exporter
        tree = project_workflow_trace(
            workspace_id=workspace_id,
            session_id=session_id,
            root_turns=root_turns,
            goal_row=goal_row,
            continuations=cont_rows,
            subagent_members=member_rows,
            subagent_tasks=task_rows,
            subagent_messages=sub_msg_rows,
            child_observations=child_observations,
            collab_conversations=collab_conv_rows,
            collab_members=collab_member_rows,
            collab_messages=collab_msg_rows,
            collab_deliveries=collab_delivery_rows,
            collab_execution_deliveries=collab_exec_rows,
            collab_observations=collab_observations,
            external_url_builder=(
                (lambda tid: exporter.trace_url(tid) or "")
                if exporter is not None and exporter.config.project_id
                else None
            ),
            truncated=truncated,
        )
        return tree, snapshots_by_run

    @router.get(
        "/v2/workspaces/{workspace_id}/sessions/{session_id}/trace-tree",
        response_model=WorkflowTraceTree,
    )
    async def trace_tree(
        workspace_id: str,
        session_id: str,
        request: Request,
        max_nodes: int = Query(default=200, ge=1, le=1000),
    ) -> WorkflowTraceTree:
        tree, _ = await _build_session_tree(
            workspace_id, session_id, request, max_nodes=max_nodes
        )
        return tree

    @router.post("/v2/workspaces/{workspace_id}/sessions/{session_id}/trace-tree/export")
    async def export_trace_tree(
        workspace_id: str, session_id: str, request: Request
    ) -> dict[str, object]:
        tree, snapshots_by_run = await _build_session_tree(workspace_id, session_id, request)
        exporter = request_application(request).otlp_exporter
        if exporter is None or not exporter.config.enabled:
            raise ServiceError("not_found", 404)
        enqueued = exporter.enqueue_workflow(tree, snapshots_by_run=snapshots_by_run)
        return {
            "enqueued": enqueued,
            "workflow_id": tree.workflow_id,
            "workflow_trace_id": tree.workflow_trace_id,
            "external_trace_url": tree.external_trace_url,
            "exporter": exporter.status().model_dump(mode="json"),
        }

    @router.get(
        "/v2/workspaces/{workspace_id}/observations/exporter/status",
        response_model=ExporterStatus,
    )
    async def exporter_status(workspace_id: str, request: Request) -> ExporterStatus:
        sessions = session_service(request)
        principal = request_principal(request)
        principal.member(workspace_id)
        application = request_application(request)
        _admit(sessions, application.store)
        exporter = application.otlp_exporter
        if exporter is None:
            return ExporterStatus(
                enabled=False,
                running=False,
                endpoint_host="",
                redaction_level="metadata_only",
            )
        return exporter.status()

    @router.get(
        "/v2/workspaces/{workspace_id}/observations/analytics",
        response_model=WorkspaceAnalytics,
    )
    async def analytics(
        workspace_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=50),
        status: RunStatus | None = None,
        session_id: str | None = None,
    ) -> WorkspaceAnalytics:
        sessions = session_service(request)
        principal = request_principal(request)
        membership = principal.member(workspace_id)
        application = request_application(request)
        store = application.store
        _admit(sessions, store)
        rows = await session_sql.list_trace_index(
            store,
            workspace_id,
            principal.principal_id,
            membership.role == "admin",
            limit,
            status=status,
            session_id=session_id,
            before=None,
        )
        rows = rows[:limit]
        run_sessions = {str(row["run_id"]): str(row["session_id"]) for row in rows}
        snapshots_map, errors_map = await store.snapshots_batch(list(run_sessions.keys()))
        comp_by_run = await _compaction_rows_batch(store, run_sessions)
        details: list[TurnObservation] = []
        for row in rows:
            run_id = str(row["run_id"])
            sid = str(row["session_id"])
            tid = str(row["turn_id"])
            error = errors_map.get(run_id)
            if error is not None:
                if error.code in {"not_found", "facts_corrupt"} or (
                    error.code == "storage_unavailable" and store.healthy
                ):
                    continue
                raise error
            snap = snapshots_map.get(run_id)
            if snap is None:
                continue
            comp_rows = comp_by_run.get(run_id, [])
            details.append(
                project_detail(
                    snap,
                    session_id=sid,
                    turn_id=tid,
                    compactions=comp_rows,
                    history_turns=None,
                    pricing=application.pricing_table,
                )
            )
        return project_analytics(workspace_id, details)

    app.include_router(router)
