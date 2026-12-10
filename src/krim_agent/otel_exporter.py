"""Langfuse v3 OTLP/HTTP 异步导出器（O2）：有界队列、退避重试、零阻塞主链。

基于标准 `httpx.AsyncClient` 向 Langfuse v3 (`/api/public/otel/v1/traces`) 推送
OTLP/HTTP JSON；凭证仅使用 `SecretStr`，不落日志、不暴露在状态视图中。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx
from pydantic import Field, SecretStr

from krim_agent.contracts import StrictModel
from krim_agent.observation_tree import WorkflowTraceTree, workflow_to_otlp_payload
from krim_agent.observation_views import TurnObservation, project_compaction_row, project_detail
from krim_agent.otel_mapper import (
    RedactionLevel,
    build_otlp_export_payload,
    langfuse_otlp_headers,
    langfuse_trace_url,
)

if TYPE_CHECKING:
    from krim_agent.observation_diagnostics import PricingTable
    from krim_agent.runtime.contracts import RunSnapshot

logger = logging.getLogger(__name__)


class LangfuseOtlpConfig(StrictModel):
    enabled: bool = False
    endpoint: str = Field(
        default="http://127.0.0.1:3000/api/public/otel/v1/traces",
        min_length=1,
        max_length=2048,
    )
    public_key: SecretStr = Field(default=SecretStr(""), repr=False)
    secret_key: SecretStr = Field(default=SecretStr(""), repr=False)
    project_id: str | None = Field(default=None, min_length=1, max_length=128)
    web_base_url: str | None = Field(default=None, min_length=1, max_length=2048)
    redaction_level: RedactionLevel = "metadata_only"
    service_name: str = Field(default="krim-agent", min_length=1, max_length=64)
    timeout_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    max_retries: int = Field(default=2, ge=0, le=5)
    retry_backoff_seconds: float = Field(default=0.25, ge=0.0, le=10.0)
    flush_interval_seconds: float = Field(default=2.0, gt=0.0, le=60.0)
    max_queue_size: int = Field(default=256, ge=1, le=4096)
    max_batch_size: int = Field(default=16, ge=1, le=256)
    max_batch_bytes: int = Field(default=1024 * 1024, ge=4096, le=16 * 1024 * 1024)

    def resolved_web_base_url(self) -> str:
        if self.web_base_url:
            return self.web_base_url.rstrip("/")
        parsed = urlparse(self.endpoint)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return "http://127.0.0.1:3000"

    def trace_url(self, trace_id: str) -> str | None:
        if not self.project_id:
            return None
        return langfuse_trace_url(self.resolved_web_base_url(), self.project_id, trace_id)


class ExporterStatus(StrictModel):
    enabled: bool
    running: bool
    endpoint_host: str
    redaction_level: RedactionLevel
    project_id: str | None = None
    queued_items: int = 0
    sent_batches: int = 0
    sent_spans: int = 0
    failed_batches: int = 0
    dropped_items: int = 0
    last_error_code: str | None = None
    last_sent_at: float | None = None


def _count_spans(payload: Mapping[str, Any]) -> int:
    total = 0
    for rs in payload.get("resourceSpans", []):
        if isinstance(rs, Mapping):
            for ss in rs.get("scopeSpans", []):
                if isinstance(ss, Mapping):
                    spans = ss.get("spans", [])
                    if isinstance(spans, list):
                        total += len(spans)
    return total


def _merge_payloads(payloads: list[dict[str, Any]]) -> dict[str, Any]:
    if len(payloads) == 1:
        return payloads[0]
    resource_spans: list[Any] = []
    for item in payloads:
        resource_spans.extend(item.get("resourceSpans", []))
    return {"resourceSpans": resource_spans}


class LangfuseOtlpExporter:
    """非阻塞 OTLP/HTTP 导出器；外部平台不可用时降级丢弃/记录状态，不抛异常进主链。"""

    def __init__(
        self,
        config: LangfuseOtlpConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._client = client
        self._owns_client = client is None
        self._queue: deque[dict[str, Any]] = deque()
        self._pending_builders: deque[Callable[[], Awaitable[bool]]] = deque()
        self._wakeup: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self.sent_batches = 0
        self.sent_spans = 0
        self.failed_batches = 0
        self.dropped_items = 0
        self.enqueue_errors = 0
        self.last_error_code: str | None = None
        self.last_sent_at: float | None = None

    def trace_url(self, trace_id: str) -> str | None:
        return self.config.trace_url(trace_id)

    def status(self) -> ExporterStatus:
        parsed = urlparse(self.config.endpoint)
        host = parsed.netloc or parsed.path
        return ExporterStatus(
            enabled=self.config.enabled,
            running=self._task is not None and not self._task.done(),
            endpoint_host=host,
            redaction_level=self.config.redaction_level,
            project_id=self.config.project_id,
            queued_items=len(self._queue) + len(self._pending_builders),
            sent_batches=self.sent_batches,
            sent_spans=self.sent_spans,
            failed_batches=self.failed_batches,
            dropped_items=self.dropped_items,
            last_error_code=self.last_error_code,
            last_sent_at=self.last_sent_at,
        )

    def _headers(self) -> dict[str, str]:
        pk = self.config.public_key.get_secret_value()
        sk = self.config.secret_key.get_secret_value()
        if pk or sk:
            return langfuse_otlp_headers(pk, sk)
        return {"Content-Type": "application/json"}

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.config.timeout_seconds)
            self._owns_client = True
        return self._client

    def enqueue_payload(self, payload: dict[str, Any]) -> bool:
        """非阻塞入队；队列满时安全丢弃并计数，绝不抛出异常。"""
        if not self.config.enabled or self._closed:
            return False
        if len(self._queue) + len(self._pending_builders) >= self.config.max_queue_size:
            self.dropped_items += 1
            return False
        self._queue.append(payload)
        if self._wakeup is not None:
            self._wakeup.set()
        return True

    def enqueue_deferred(self, builder: Callable[[], Awaitable[bool]]) -> bool:
        """非阻塞入队延迟投影任务，由后台循环或 flush() 异步解析并推送。"""
        if not self.config.enabled or self._closed:
            return False
        if len(self._queue) + len(self._pending_builders) >= self.config.max_queue_size:
            self.dropped_items += 1
            return False
        self._pending_builders.append(builder)
        if self._wakeup is not None:
            self._wakeup.set()
        return True

    def enqueue_observation(
        self,
        observation: TurnObservation,
        *,
        workflow_trace_id: str | None = None,
        parent_span_id: str | None = None,
        workflow_id: str | None = None,
        agent_path: str | None = None,
        snapshot: RunSnapshot | None = None,
    ) -> bool:
        child_links = (
            {
                observation.run.run_id: (
                    workflow_trace_id or observation.run.trace_id,
                    parent_span_id,
                )
            }
            if parent_span_id is not None
            else None
        )
        agent_paths = {observation.run.run_id: agent_path} if agent_path else None
        snapshots_by_run = {observation.run.run_id: snapshot} if snapshot is not None else None
        payload = build_otlp_export_payload(
            [observation],
            service_name=self.config.service_name,
            workflow_trace_id=workflow_trace_id,
            workflow_id=workflow_id,
            child_links=child_links,
            agent_paths=agent_paths,
            redaction_level=self.config.redaction_level,
            snapshots_by_run=snapshots_by_run,
        )
        return self.enqueue_payload(payload)

    def enqueue_workflow(
        self,
        tree: WorkflowTraceTree,
        *,
        snapshots_by_run: Mapping[str, RunSnapshot] | None = None,
    ) -> bool:
        payload = workflow_to_otlp_payload(
            tree,
            service_name=self.config.service_name,
            redaction_level=self.config.redaction_level,
            snapshots_by_run=snapshots_by_run,
        )
        return self.enqueue_payload(payload)

    async def export_payload_now(self, payload: dict[str, Any]) -> bool:
        """立即发送单个 OTLP payload（带有限重试）；失败返回 False，不向上抛异常。"""
        if not self.config.enabled:
            return False
        span_count = _count_spans(payload)
        if span_count == 0:
            return True
        client = self._ensure_client()
        headers = self._headers()
        attempts = self.config.max_retries + 1

        for attempt in range(attempts):
            try:
                response = await client.post(
                    self.config.endpoint,
                    json=payload,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                self.last_error_code = f"network:{type(exc).__name__}"
                if attempt + 1 < attempts and self.config.retry_backoff_seconds > 0:
                    await asyncio.sleep(self.config.retry_backoff_seconds * (2**attempt))
                continue

            if 200 <= response.status_code < 300:
                self.sent_batches += 1
                self.sent_spans += span_count
                self.last_error_code = None
                self.last_sent_at = time.time()
                return True

            self.last_error_code = f"http_{response.status_code}"
            # 4xx（除 429）为鉴权或格式错误，不盲目重试
            if 400 <= response.status_code < 500 and response.status_code != 429:
                break
            if attempt + 1 < attempts and self.config.retry_backoff_seconds > 0:
                await asyncio.sleep(self.config.retry_backoff_seconds * (2**attempt))

        self.failed_batches += 1
        return False

    async def _drain_deferred(self) -> None:
        while self._pending_builders:
            builder = self._pending_builders.popleft()
            try:
                await builder()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.enqueue_errors += 1
                self.last_error_code = f"enqueue:{type(exc).__name__}"
                logger.warning(
                    "OTLP deferred observation enqueue failed: type=%s",
                    type(exc).__name__,
                )

    async def flush(self) -> int:
        """排空延迟投影与内存队列并按上限分批发送，返回成功发送的批次数量。"""
        await self._drain_deferred()
        if not self._queue:
            return 0
        succeeded = 0
        max_items = self.config.max_batch_size
        max_bytes = self.config.max_batch_bytes
        while self._queue:
            batch: list[dict[str, Any]] = []
            batch_bytes = 0
            while self._queue and len(batch) < max_items:
                candidate = self._queue[0]
                size = len(json.dumps(candidate, ensure_ascii=False).encode("utf-8"))
                if batch and batch_bytes + size > max_bytes:
                    break
                batch.append(self._queue.popleft())
                batch_bytes += size
            merged = _merge_payloads(batch)
            if await self.export_payload_now(merged):
                succeeded += 1
        return succeeded

    def start(self) -> None:
        if not self.config.enabled or self._closed or self._task is not None:
            return
        self._wakeup = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="krim-langfuse-otlp-exporter")

    async def _loop(self) -> None:
        assert self._wakeup is not None
        while not self._closed:
            try:
                await asyncio.wait_for(
                    self._wakeup.wait(),
                    timeout=self.config.flush_interval_seconds,
                )
            except TimeoutError:
                pass
            self._wakeup.clear()
            if self._queue or self._pending_builders:
                await self.flush()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._wakeup is not None:
            self._wakeup.set()
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._queue or self._pending_builders:
            await self.flush()
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None


class OtlpLifecycleObserver:
    """挂载到 RunService.lifecycle 的非阻塞自动推送观察者。

    在每次 Run 落盘终态（on_settled）后，投影 TurnObservation 与父子因果键，
    按配置的三级脱敏策略将单次运行（含子代理/协作归属）入队推送至 Langfuse v3。
    任何读取/投影异常都在内部吸收，绝不干扰主链终态或触发 storage_unavailable 传播。
    """

    def __init__(
        self,
        store: Any,
        exporter: LangfuseOtlpExporter,
        *,
        pricing_table: PricingTable | None = None,
    ) -> None:
        self.store = store
        self.exporter = exporter
        self.pricing_table = pricing_table

    async def on_settled(self, run_id: str, status: str, code: str | None) -> None:
        del status, code
        if not self.exporter.config.enabled:
            return
        # 仅投递轻量延迟任务，不在 Run 结案关键路径同步执行数据库快照与脱敏映射。
        self.exporter.enqueue_deferred(lambda: self._enqueue_settled_run(run_id))

    async def on_cancelled(self, run_id: str) -> None:
        del run_id

    async def on_stopping(self, run_id: str) -> None:
        del run_id

    async def _enqueue_settled_run(self, run_id: str) -> bool:
        snapshot: RunSnapshot = await self.store.snapshot(run_id)
        meta = await self._load_correlation(run_id, snapshot)
        session_id = meta["session_id"]
        turn_id = meta["turn_id"]
        compaction_rows = meta["compactions"]
        observation = project_detail(
            snapshot,
            session_id=session_id,
            turn_id=turn_id,
            compactions=compaction_rows,
            history_turns=None,
            pricing=self.pricing_table,
        )
        parent_span_id: str | None = meta["parent_span_id"]
        parent_call_id: str | None = meta["parent_call_id"]
        parent_run_id: str | None = meta["parent_run_id"]
        if parent_span_id is None and parent_run_id is not None:
            parent_span_id = await self._resolve_parent_span(
                parent_run_id,
                parent_call_id=parent_call_id,
                child_created_at=snapshot.run.created_at,
            )
        return self.exporter.enqueue_observation(
            observation,
            workflow_trace_id=meta["workflow_trace_id"],
            parent_span_id=parent_span_id,
            workflow_id=meta["workflow_id"],
            agent_path=meta["agent_path"],
            snapshot=snapshot,
        )

    async def _resolve_parent_span(
        self,
        parent_run_id: str,
        *,
        parent_call_id: str | None,
        child_created_at: float,
    ) -> str | None:
        try:
            parent_snap = await self.store.snapshot(parent_run_id)
        except Exception:
            return None
        from krim_agent.observation_tree import _infer_parent_tool_span

        ctx = parent_snap.session_context
        parent_obs = project_detail(
            parent_snap,
            session_id=getattr(ctx, "session_id", None) or parent_run_id,
            turn_id=getattr(ctx, "turn_id", None) or parent_run_id,
            compactions=(),
            history_turns=None,
            pricing=None,
        )
        if parent_call_id is not None:
            for tool in parent_obs.tools:
                if tool.call_id == parent_call_id:
                    return tool.id
        return _infer_parent_tool_span(parent_obs, child_created_at)

    async def _load_correlation(self, run_id: str, snapshot: RunSnapshot) -> dict[str, Any]:
        ctx = snapshot.session_context
        session_id = (
            str(ctx.session_id)
            if ctx is not None and isinstance(getattr(ctx, "session_id", None), str)
            else run_id
        )
        turn_id = (
            str(ctx.turn_id)
            if ctx is not None and isinstance(getattr(ctx, "turn_id", None), str)
            else run_id
        )
        result: dict[str, Any] = {
            "session_id": session_id,
            "turn_id": turn_id,
            "workflow_id": session_id,
            "workflow_trace_id": snapshot.run.trace_id,
            "parent_run_id": None,
            "parent_span_id": None,
            "parent_call_id": None,
            "agent_path": "root",
            "compactions": [],
        }
        work_read = getattr(self.store, "work_read", None)
        schema_version = getattr(self.store, "schema_version", 0)
        if not callable(work_read) or not isinstance(schema_version, int):
            return result

        from sqlalchemy import select

        from krim_agent.storage.models import compactions, runs, turns

        async def query(conn: Any) -> dict[str, Any]:
            if schema_version >= 4:
                comp_rows = (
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
                result["compactions"] = [
                    project_compaction_row(dict(row), session_id)
                    for row in comp_rows
                    if row.get("session_id") == session_id
                ]

            if schema_version >= 20:
                from krim_agent.storage.subagent_models import (
                    subagent_child_runs,
                    subagent_members,
                    subagent_tasks,
                    subagent_trees,
                )

                child = (
                    (
                        await conn.execute(
                            select(
                                subagent_child_runs.c.task_id,
                                subagent_child_runs.c.agent_id,
                                subagent_child_runs.c.tree_id,
                                subagent_child_runs.c.owner_session_id,
                                subagent_child_runs.c.owner_turn_id,
                            ).where(subagent_child_runs.c.run_id == run_id)
                        )
                    )
                    .mappings()
                    .first()
                )
                if child is not None:
                    owner_sid = str(child["owner_session_id"])
                    result["session_id"] = owner_sid
                    result["workflow_id"] = owner_sid
                    result["turn_id"] = str(child.get("owner_turn_id") or child["task_id"])
                    member = (
                        (
                            await conn.execute(
                                select(subagent_members.c.path).where(
                                    subagent_members.c.id == child["agent_id"]
                                )
                            )
                        )
                        .mappings()
                        .first()
                    )
                    if member is not None and isinstance(member.get("path"), str):
                        result["agent_path"] = member["path"]
                    task = (
                        (
                            await conn.execute(
                                select(
                                    subagent_tasks.c.parent_run_id,
                                    subagent_tasks.c.input,
                                ).where(subagent_tasks.c.id == child["task_id"])
                            )
                        )
                        .mappings()
                        .first()
                    )
                    if task is not None:
                        if isinstance(task.get("parent_run_id"), str):
                            result["parent_run_id"] = task["parent_run_id"]
                        task_input = task.get("input")
                        if isinstance(task_input, Mapping):
                            if isinstance(task_input.get("parent_span_id"), str):
                                result["parent_span_id"] = task_input["parent_span_id"]
                            if isinstance(task_input.get("parent_call_id"), str):
                                result["parent_call_id"] = task_input["parent_call_id"]
                    tree = (
                        (
                            await conn.execute(
                                select(subagent_trees.c.root_run_id).where(
                                    subagent_trees.c.id == child["tree_id"]
                                )
                            )
                        )
                        .mappings()
                        .first()
                    )
                    root_run_id = tree.get("root_run_id") if tree is not None else None
                    if isinstance(root_run_id, str):
                        root_trace = await conn.scalar(
                            select(runs.c.trace_id).where(runs.c.id == root_run_id)
                        )
                        if isinstance(root_trace, str):
                            result["workflow_trace_id"] = root_trace
                    return result

            # 尝试关联协作执行投递
            try:
                from krim_agent.storage.collaboration_execution_models import (
                    execution_deliveries,
                    execution_segments,
                    execution_threads,
                )

                collab_row = (
                    (
                        await conn.execute(
                            select(
                                execution_threads.c.conversation_id,
                                execution_threads.c.agent_id,
                            )
                            .select_from(
                                execution_deliveries.join(
                                    execution_segments,
                                    execution_deliveries.c.segment_id == execution_segments.c.id,
                                ).join(
                                    execution_threads,
                                    execution_segments.c.thread_id == execution_threads.c.id,
                                )
                            )
                            .where(execution_deliveries.c.run_id == run_id)
                        )
                    )
                    .mappings()
                    .first()
                )
                if collab_row is not None:
                    result["workflow_id"] = str(collab_row["conversation_id"])
                    result["agent_path"] = f"collab/{collab_row['agent_id']}"
            except Exception:
                pass

            # 根会话：对齐到首轮 Turn 的 trace_id，使同一会话多轮/Goal 续跑落在同一 Trace 下
            if session_id != run_id:
                first_trace = await conn.scalar(
                    select(runs.c.trace_id)
                    .select_from(turns.join(runs, turns.c.run_id == runs.c.id))
                    .where(turns.c.session_id == session_id)
                    .order_by(turns.c.ordinal)
                    .limit(1)
                )
                if isinstance(first_trace, str):
                    result["workflow_trace_id"] = first_trace
            return result

        loaded = await work_read(query)
        return loaded if isinstance(loaded, dict) else result
