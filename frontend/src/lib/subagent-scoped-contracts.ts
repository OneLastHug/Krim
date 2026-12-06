// 子代理 scoped 数据合同：按后端 subagents.py + scoped.py/scoped_control.py 的
// Revision-2 路由精确解析。身份字段缺失或不匹配一律抛错，不回落legacy；
// 扩展字段容忍但不进入强类型输出，也不替服务端捏造任何事实（含权限）。
import {
  parseInteractionRequest,
  type InteractionAnswerBody,
  type InteractionCancelBody,
  type InteractionMode,
  type InteractionRequest,
} from "./interaction-contracts";
import {
  parseSubagentApprovalReply,
  parseSubagentSendReceipt,
  type SubagentEvent,
  type SubagentRun,
  type SubagentRunStatus,
  type SubagentSendReceipt,
  type SubagentTaskStatus,
  type WakeMode,
} from "./subagent-contracts";
import type { TraceDetail, TraceSpan } from "./trace-contracts";

export const SCOPED_PAGE_MAX = 50;
export const SCOPED_EVENTS_PAGE_MAX = 64;
const FENCE_PATTERN = /^[0-9a-f]{64}$/;
const RUN_STATUSES: readonly SubagentRunStatus[] = ["queued", "running", "awaiting", "completed", "failed", "aborted", "interrupted"];
const TASK_STATUSES: readonly SubagentTaskStatus[] = ["accepted", "running", "waiting_input", "awaiting_approval", "completed", "aborted", "error", "max_tokens", "refusal", "interrupted"];
const ACTIVATION_STATUSES = ["starting", "resident", "closing", "released"] as const;
const MEMBER_STATUSES = ["active", "closed"] as const;
const TREE_STATUSES = ["open", "closed"] as const;

function fail(message = "scoped子代理响应无效"): never { throw new Error(message); }
const object_ = (value: unknown): Record<string, unknown> => {
  if (typeof value !== "object" || value === null || Array.isArray(value)) fail();
  return value as Record<string, unknown>;
};
const bounded = (value: unknown, max: number): string => {
  if (typeof value !== "string" || !value || value.length > max || /[\u0000-\u001f]/.test(value)) fail();
  return value;
};
const nullable = (value: unknown, max: number): string | null => value === null ? null : bounded(value, max);
const integer = (value: unknown, min = 0): number => {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min) fail();
  return value;
};
const moment = (value: unknown): number => {
  if (typeof value !== "number" || !Number.isFinite(value)) fail();
  return value;
};
const nullableMoment = (value: unknown): number | null => value === null ? null : moment(value);
const literal = <T extends string>(value: unknown, allowed: readonly T[], message: string): T => {
  if (!allowed.includes(value as T)) fail(message);
  return value as T;
};
const required = (value: Record<string, unknown>, keys: readonly string[]): void => {
  for (const key of keys) if (!(key in value)) fail();
};

/** 服务端权威能力围栏：客户端只透传，不自造、不缓存、不推导。 */
export interface ScopedCapabilities { read: true; write: boolean; approve: boolean }
/** check() 在选中child run时给出的精确选中句柄；owner_turn_id可为null。 */
export interface ScopedSelectedRef { task_id: string; activation_id: string; owner_turn_id: string | null; source_version: number }

/** ScopedSubagents.check() 返回的读者围栏身份；fence是全部写操作的精确句柄。 */
export interface SubagentScope {
  principal_id: string;
  generation: number;
  workspace_id: string;
  session_id: string;
  peer_session_id: string | null;
  peer: Record<string, unknown> | null;
  range: "root_turn" | "session";
  root_turn_id: string | null;
  tree_id: string | null;
  agent_id: string | null;
  task_id: string | null;
  activation_id: string | null;
  run_id: string | null;
  binding_revision: number | null;
  project_id: string | null;
  project_access_revision: number | null;
  capabilities: ScopedCapabilities;
  fence: string;
  /** agent_id 存在时后端补充的树/成员/任务/驻留身份。 */
  tree_revision?: number;
  tree_status?: (typeof TREE_STATUSES)[number];
  member_revision?: number;
  member_status?: (typeof MEMBER_STATUSES)[number];
  tree_root_turn_id?: string | null;
  task_revision?: number | null;
  activation_instance?: number | null;
  /** 请求携带 run_id 且命中child run时后端补充。 */
  selected?: ScopedSelectedRef;
}

export interface ScopeExpectation {
  workspaceId?: string;
  sessionId?: string;
  /** 字符串要求相等；null要求scope无成员（页级scope）。 */
  agentId?: string | null;
  /** 字符串要求相等；null要求scope无run。 */
  runId?: string | null;
  /** 字符串要求root_turn范围且值相等；null要求session范围且root_turn_id为null。 */
  rootTurnId?: string | null;
  /** 仅要求session范围（agent scope无参数时可携带树自身root turn）。 */
  sessionRange?: boolean;
}

export function parseSubagentScope(raw: unknown, expected: ScopeExpectation = {}): SubagentScope {
  const value = object_(raw);
  required(value, ["principal_id", "generation", "workspace_id", "session_id", "peer_session_id", "peer",
    "range", "root_turn_id", "tree_id", "agent_id", "task_id", "activation_id", "run_id",
    "binding_revision", "project_id", "project_access_revision", "capabilities", "fence"]);
  const range = literal(value.range, ["root_turn", "session"], "子代理scope范围无效");
  const rootTurn = nullable(value.root_turn_id, 256);
  if (typeof expected.rootTurnId === "string") {
    if (range !== "root_turn" || rootTurn !== expected.rootTurnId) fail("子代理scope root turn不匹配");
  } else if (expected.rootTurnId === null) {
    if (range !== "session" || rootTurn !== null) fail("子代理scope应为session范围");
  } else if (expected.sessionRange && range !== "session") {
    fail("子代理scope应为session范围");
  }
  const caps = object_(value.capabilities);
  if (caps.read !== true || typeof caps.write !== "boolean" || typeof caps.approve !== "boolean") fail("子代理scope权限无效");
  if (typeof value.fence !== "string" || !FENCE_PATTERN.test(value.fence)) fail("子代理scope围栏无效");
  const scope: SubagentScope = {
    principal_id: bounded(value.principal_id, 256),
    generation: integer(value.generation),
    workspace_id: bounded(value.workspace_id, 256),
    session_id: bounded(value.session_id, 256),
    peer_session_id: nullable(value.peer_session_id, 256),
    peer: value.peer === null ? null : object_(value.peer),
    range,
    root_turn_id: rootTurn,
    tree_id: nullable(value.tree_id, 256),
    agent_id: nullable(value.agent_id, 256),
    task_id: nullable(value.task_id, 256),
    activation_id: nullable(value.activation_id, 256),
    run_id: nullable(value.run_id, 256),
    binding_revision: value.binding_revision === null ? null : integer(value.binding_revision, 1),
    project_id: nullable(value.project_id, 256),
    project_access_revision: value.project_access_revision === null ? null : integer(value.project_access_revision, 1),
    capabilities: { read: true, write: caps.write, approve: caps.approve },
    fence: value.fence,
  };
  if (value.tree_revision !== undefined) scope.tree_revision = integer(value.tree_revision, 1);
  if (value.tree_status !== undefined) scope.tree_status = literal(value.tree_status, TREE_STATUSES, "子代理scope树状态无效");
  if (value.member_revision !== undefined) scope.member_revision = integer(value.member_revision, 1);
  if (value.member_status !== undefined) scope.member_status = literal(value.member_status, MEMBER_STATUSES, "子代理scope成员状态无效");
  if (value.tree_root_turn_id !== undefined) scope.tree_root_turn_id = nullable(value.tree_root_turn_id, 256);
  if (value.task_revision !== undefined) scope.task_revision = value.task_revision === null ? null : integer(value.task_revision, 1);
  if (value.activation_instance !== undefined) scope.activation_instance = value.activation_instance === null ? null : integer(value.activation_instance, 1);
  if (value.selected !== undefined) {
    const selected = object_(value.selected);
    required(selected, ["task_id", "activation_id", "owner_turn_id", "source_version"]);
    scope.selected = {
      task_id: bounded(selected.task_id, 256),
      activation_id: bounded(selected.activation_id, 256),
      owner_turn_id: nullable(selected.owner_turn_id, 256),
      source_version: integer(selected.source_version, 1),
    };
  }
  if (expected.workspaceId !== undefined && scope.workspace_id !== expected.workspaceId) fail("子代理scope工作区不匹配");
  if (expected.sessionId !== undefined && scope.session_id !== expected.sessionId) fail("子代理scope会话不匹配");
  if (expected.agentId !== undefined && scope.agent_id !== expected.agentId) fail("子代理scope成员不匹配");
  if (expected.runId !== undefined && scope.run_id !== expected.runId) fail("子代理scope运行不匹配");
  return scope;
}

/** /scope/members 列表项是摘要：无 provider/workdir/title 等事实字段。 */
export interface ScopedMemberSummary {
  agent_id: string;
  tree_id: string;
  root_turn_id: string | null;
  path: string;
  role: "root" | "agent";
  status: (typeof MEMBER_STATUSES)[number];
  profile: string;
  depth: number;
  scope: SubagentScope;
}

function parseMemberSummary(raw: unknown, rootTurnId: string | undefined): ScopedMemberSummary {
  const value = object_(raw);
  required(value, ["agent_id", "tree_id", "root_turn_id", "path", "role", "status", "profile", "depth", "scope"]);
  const agentId = bounded(value.agent_id, 256);
  const summary: ScopedMemberSummary = {
    agent_id: agentId,
    tree_id: bounded(value.tree_id, 256),
    root_turn_id: nullable(value.root_turn_id, 256),
    path: bounded(value.path, 256),
    role: literal(value.role, ["root", "agent"], "子代理成员无效"),
    status: literal(value.status, MEMBER_STATUSES, "子代理成员无效"),
    profile: bounded(value.profile, 128),
    depth: integer(value.depth),
    scope: parseSubagentScope(value.scope, {
      agentId,
      runId: null,
      ...(rootTurnId !== undefined ? { rootTurnId } : { sessionRange: true }),
    }),
  };
  if (summary.scope.tree_id !== summary.tree_id) fail("子代理列表归属无效");
  return summary;
}

export interface ScopedMembersPage { subagents: ScopedMemberSummary[]; next_cursor: string | null; scope: SubagentScope }

export function parseScopedMembersPage(
  raw: unknown,
  expected: { workspaceId: string; sessionId: string; rootTurnId?: string },
): ScopedMembersPage {
  const value = object_(raw);
  required(value, ["subagents", "next_cursor", "scope"]);
  const scope = parseSubagentScope(value.scope, {
    workspaceId: expected.workspaceId,
    sessionId: expected.sessionId,
    agentId: null,
    runId: null,
    ...(expected.rootTurnId !== undefined ? { rootTurnId: expected.rootTurnId } : { rootTurnId: null }),
  });
  if (!Array.isArray(value.subagents) || value.subagents.length > SCOPED_PAGE_MAX) fail("子代理列表无效");
  const subagents = value.subagents.map(item => parseMemberSummary(item, expected.rootTurnId));
  const seen = new Set<string>();
  let previousPath = "";
  let previousId = "";
  for (const member of subagents) {
    if (seen.has(member.agent_id)) fail("子代理列表重复");
    seen.add(member.agent_id);
    if (previousPath && (member.path < previousPath || (member.path === previousPath && member.agent_id <= previousId))) fail("子代理列表无效");
    previousPath = member.path;
    previousId = member.agent_id;
    // 子scope必须与页scope同一读者身份，防止跨principal/generation混入。
    if (member.scope.principal_id !== scope.principal_id || member.scope.generation !== scope.generation
      || member.scope.workspace_id !== scope.workspace_id || member.scope.session_id !== scope.session_id) fail("子代理列表读者身份不匹配");
  }
  const nextCursor = value.next_cursor === null ? null : bounded(value.next_cursor, 2048);
  if (nextCursor !== null && !subagents.length) fail("子代理分页无效");
  return { subagents, next_cursor: nextCursor, scope };
}

export type ScopedHistoryKind = "tasks" | "activations" | "runs";

export interface ScopedTaskRow {
  id: string;
  agent_id: string;
  tree_id: string;
  ordinal: number;
  status: SubagentTaskStatus;
  run_id: string | null;
  parent_run_id: string | null;
  source_version: number;
  provider_version: string;
  profile_version: string;
  input: Record<string, unknown>;
  input_hash: string;
  request_key: string;
  request_hash: string;
  revision: number;
  input_closed: boolean;
  created_at: number;
  finished_at: number | null;
}
export interface ScopedActivationRow {
  id: string;
  agent_id: string;
  tree_id: string;
  instance: number;
  status: (typeof ACTIVATION_STATUSES)[number];
  provider_version: string;
  cleanup_code: string | null;
  created_at: number;
  resident_at: number | null;
  released_at: number | null;
}
/** child_runs 行与 runs 投影的连接视图；独立于legacy SubagentRun。 */
export interface ScopedRunRow {
  run_id: string;
  task_id: string;
  agent_id: string;
  activation_id: string;
  tree_id: string;
  owner_session_id: string;
  owner_turn_id: string | null;
  source_version: number;
  created_at: number;
  status: SubagentRunStatus;
  code: string | null;
  trace_id: string;
  root_span_id: string;
}
export interface ScopedHistoryPage<T> { kind: ScopedHistoryKind; items: T[]; next_cursor: string | null; scope: SubagentScope }

function parseTaskRow(raw: unknown): ScopedTaskRow {
  const value = object_(raw);
  required(value, ["id", "agent_id", "tree_id", "ordinal", "status", "run_id", "parent_run_id", "source_version",
    "provider_version", "profile_version", "input", "input_hash", "request_key", "request_hash", "revision",
    "input_closed", "created_at", "finished_at"]);
  const input = value.input;
  if (typeof input !== "object" || input === null || Array.isArray(input)) fail("子代理任务无效");
  if (typeof value.input_closed !== "boolean") fail("子代理任务无效");
  return {
    id: bounded(value.id, 256),
    agent_id: bounded(value.agent_id, 256),
    tree_id: bounded(value.tree_id, 256),
    ordinal: integer(value.ordinal, 1),
    status: literal(value.status, TASK_STATUSES, "子代理任务状态无效"),
    run_id: nullable(value.run_id, 256),
    parent_run_id: nullable(value.parent_run_id, 256),
    source_version: integer(value.source_version, 1),
    provider_version: bounded(value.provider_version, 64),
    profile_version: bounded(value.profile_version, 64),
    input: input as Record<string, unknown>,
    input_hash: bounded(value.input_hash, 64),
    request_key: bounded(value.request_key, 128),
    request_hash: bounded(value.request_hash, 64),
    revision: integer(value.revision, 1),
    input_closed: value.input_closed,
    created_at: moment(value.created_at),
    finished_at: nullableMoment(value.finished_at),
  };
}

function parseActivationRow(raw: unknown): ScopedActivationRow {
  const value = object_(raw);
  required(value, ["id", "agent_id", "tree_id", "instance", "status", "provider_version", "cleanup_code",
    "created_at", "resident_at", "released_at"]);
  return {
    id: bounded(value.id, 256),
    agent_id: bounded(value.agent_id, 256),
    tree_id: bounded(value.tree_id, 256),
    instance: integer(value.instance, 1),
    status: literal(value.status, ACTIVATION_STATUSES, "子代理驻留无效"),
    provider_version: bounded(value.provider_version, 64),
    cleanup_code: nullable(value.cleanup_code, 64),
    created_at: moment(value.created_at),
    resident_at: nullableMoment(value.resident_at),
    released_at: nullableMoment(value.released_at),
  };
}

function parseRunRow(raw: unknown): ScopedRunRow {
  const value = object_(raw);
  required(value, ["run_id", "task_id", "agent_id", "activation_id", "tree_id", "owner_session_id",
    "owner_turn_id", "source_version", "created_at", "status", "code", "trace_id", "root_span_id"]);
  return {
    run_id: bounded(value.run_id, 256),
    task_id: bounded(value.task_id, 256),
    agent_id: bounded(value.agent_id, 256),
    activation_id: bounded(value.activation_id, 256),
    tree_id: bounded(value.tree_id, 256),
    owner_session_id: bounded(value.owner_session_id, 256),
    owner_turn_id: nullable(value.owner_turn_id, 256),
    source_version: integer(value.source_version, 1),
    created_at: moment(value.created_at),
    status: literal(value.status, RUN_STATUSES, "子代理运行状态无效"),
    code: nullable(value.code, 256),
    trace_id: bounded(value.trace_id, 256),
    root_span_id: bounded(value.root_span_id, 256),
  };
}

export interface HistoryExpectation { workspaceId: string; sessionId: string; agentId: string; rootTurnId?: string }

export type ScopedRowFor<K extends ScopedHistoryKind> =
  K extends "tasks" ? ScopedTaskRow
    : K extends "activations" ? ScopedActivationRow
      : ScopedRunRow;

export function parseScopedHistoryPage<K extends ScopedHistoryKind>(
  raw: unknown,
  kind: K,
  expected: HistoryExpectation,
): ScopedHistoryPage<ScopedRowFor<K>> {
  const value = object_(raw);
  required(value, [kind, "next_cursor", "scope"]);
  const scope = parseSubagentScope(value.scope, {
    workspaceId: expected.workspaceId,
    sessionId: expected.sessionId,
    agentId: expected.agentId,
    runId: null,
    ...(expected.rootTurnId !== undefined ? { rootTurnId: expected.rootTurnId } : { sessionRange: true }),
  });
  const rows = value[kind];
  if (!Array.isArray(rows) || rows.length > SCOPED_PAGE_MAX) fail("子代理历史无效");
  const parsers: { [P in ScopedHistoryKind]: (row: unknown) => ScopedRowFor<P> } = {
    tasks: parseTaskRow,
    activations: parseActivationRow,
    runs: parseRunRow,
  };
  const items = rows.map(row => parsers[kind](row));
  const seenRunIds = new Set<string>();
  for (const item of items) {
    if (item.agent_id !== expected.agentId || item.tree_id !== scope.tree_id) fail("子代理历史归属无效");
    if (kind === "runs") {
      const run = item as ScopedRunRow;
      if (run.owner_session_id !== expected.sessionId) fail("子代理历史归属无效");
      if (expected.rootTurnId !== undefined && run.owner_turn_id !== expected.rootTurnId) fail("子代理历史turn无效");
      if (seenRunIds.has(run.run_id)) fail("子代理历史重复");
      seenRunIds.add(run.run_id);
    }
  }
  for (let index = 1; index < items.length; index++) {
    const previous = items[index - 1]!;
    const current = items[index]!;
    if (kind === "runs") {
      const before = previous as ScopedRunRow;
      const after = current as ScopedRunRow;
      if (after.created_at < before.created_at || (after.created_at === before.created_at && after.run_id <= before.run_id)) fail("子代理历史无效");
    } else if (kind === "tasks") {
      if ((current as ScopedTaskRow).ordinal <= (previous as ScopedTaskRow).ordinal) fail("子代理历史无效");
    } else {
      if ((current as ScopedActivationRow).instance <= (previous as ScopedActivationRow).instance) fail("子代理历史无效");
    }
  }
  const nextCursor = value.next_cursor === null ? null : bounded(value.next_cursor, 2048);
  if (nextCursor !== null && !items.length) fail("子代理分页无效");
  return { kind, items, next_cursor: nextCursor, scope };
}

function parseScopedEvent(raw: unknown, runId: string): SubagentEvent {
  const value = object_(raw);
  required(value, ["run_id", "seq", "event_id", "kind", "data", "at"]);
  const data = value.data;
  if (typeof data !== "object" || data === null || Array.isArray(data)) fail("子代理事件无效");
  const event: SubagentEvent = {
    run_id: bounded(value.run_id, 256),
    seq: integer(value.seq),
    event_id: bounded(value.event_id, 256),
    kind: bounded(value.kind, 128),
    data: data as Record<string, unknown>,
    at: moment(value.at),
  };
  if (event.run_id !== runId) fail("子代理事件跨运行");
  return event;
}

export interface ScopedEventsPage {
  events: SubagentEvent[];
  event_count: number;
  status: SubagentRunStatus;
  next_cursor: string | null;
  next_from_seq: number | null;
  scope: SubagentScope;
}

export function parseScopedEventsPage(
  raw: unknown,
  expected: { workspaceId: string; sessionId: string; agentId: string; runId: string; rootTurnId?: string },
): ScopedEventsPage {
  const value = object_(raw);
  required(value, ["events", "event_count", "status", "next_cursor", "next_from_seq", "scope"]);
  const scope = parseSubagentScope(value.scope, {
    workspaceId: expected.workspaceId,
    sessionId: expected.sessionId,
    agentId: expected.agentId,
    runId: expected.runId,
    ...(expected.rootTurnId !== undefined ? { rootTurnId: expected.rootTurnId } : { sessionRange: true }),
  });
  if (!Array.isArray(value.events) || value.events.length > SCOPED_EVENTS_PAGE_MAX) fail("子代理事件无效");
  const events = value.events.map(event => parseScopedEvent(event, expected.runId));
  const seenIds = new Set<string>();
  let previousSeq = -1;
  for (const event of events) {
    if (event.seq <= previousSeq || seenIds.has(event.event_id)) fail("子代理事件重复");
    seenIds.add(event.event_id);
    previousSeq = event.seq;
  }
  const eventCount = integer(value.event_count);
  if (eventCount < events.length) fail("子代理事件无效");
  const status = literal(value.status, RUN_STATUSES, "子代理运行状态无效");
  const nextCursor = value.next_cursor === null ? null : bounded(value.next_cursor, 2048);
  const nextFromSeq = value.next_from_seq === null ? null : integer(value.next_from_seq);
  if ((nextCursor === null) !== (nextFromSeq === null)) fail("子代理事件分页无效");
  if (nextFromSeq !== null && nextFromSeq > eventCount) fail("子代理事件分页无效");
  return { events, event_count: eventCount, status, next_cursor: nextCursor, next_from_seq: nextFromSeq, scope };
}

/** runs/{run_id} 返回的 RunView；与legacy run视图同形（状态含awaiting）。 */
export interface ScopedRunEnvelope { scope: SubagentScope; run: SubagentRun }

function parseScopedRun(raw: unknown): SubagentRun {
  const value = object_(raw);
  required(value, ["id", "request_key", "status", "trace_id", "root_span_id", "created_at", "finished_at", "code", "stop_requested"]);
  if (typeof value.stop_requested !== "boolean") fail("子代理运行无效");
  return {
    id: bounded(value.id, 256),
    request_key: bounded(value.request_key, 256),
    status: literal(value.status, RUN_STATUSES, "子代理运行状态无效"),
    trace_id: bounded(value.trace_id, 256),
    root_span_id: bounded(value.root_span_id, 256),
    created_at: moment(value.created_at),
    finished_at: nullableMoment(value.finished_at),
    code: nullable(value.code, 256),
    stop_requested: value.stop_requested,
  };
}

export function parseScopedRunEnvelope(
  raw: unknown,
  expected: { workspaceId: string; sessionId: string; agentId: string; runId: string; rootTurnId?: string },
): ScopedRunEnvelope {
  const value = object_(raw);
  required(value, ["scope", "run"]);
  const scope = parseSubagentScope(value.scope, {
    workspaceId: expected.workspaceId,
    sessionId: expected.sessionId,
    agentId: expected.agentId,
    runId: expected.runId,
    ...(expected.rootTurnId !== undefined ? { rootTurnId: expected.rootTurnId } : { sessionRange: true }),
  });
  const run = parseScopedRun(value.run);
  if (run.id !== expected.runId) fail("子代理运行身份不匹配");
  return { scope, run };
}

export interface ScopedTraceEnvelope { scope: SubagentScope; trace: TraceDetail }

export function parseScopedTraceEnvelope(
  raw: unknown,
  expected: { workspaceId: string; sessionId: string; agentId: string; runId: string; rootTurnId?: string },
): ScopedTraceEnvelope {
  const value = object_(raw);
  required(value, ["scope", "trace"]);
  const scope = parseSubagentScope(value.scope, {
    workspaceId: expected.workspaceId,
    sessionId: expected.sessionId,
    agentId: expected.agentId,
    runId: expected.runId,
    ...(expected.rootTurnId !== undefined ? { rootTurnId: expected.rootTurnId } : { sessionRange: true }),
  });
  const trace = object_(value.trace);
  required(trace, ["run_id", "trace_id", "complete", "reasons", "spans"]);
  if (trace.run_id !== expected.runId || typeof trace.complete !== "boolean" || !Array.isArray(trace.reasons)
    || trace.reasons.length > 64 || trace.reasons.some(reason => typeof reason !== "string" || reason.length > 256)
    || !Array.isArray(trace.spans) || trace.spans.length > 4096) fail("子代理Trace无效");
  const traceId = bounded(trace.trace_id, 256);
  const seenSpans = new Set<string>();
  const spans: TraceSpan[] = trace.spans.map(span => {
    const node = object_(span);
    required(node, ["run_id", "trace_id", "span_id", "parent_span_id", "kind", "start", "end", "status", "attributes"]);
    if (node.run_id !== expected.runId) fail("子代理Trace跨运行");
    const attributes = node.attributes;
    if (typeof attributes !== "object" || attributes === null || Array.isArray(attributes)) fail("子代理Trace无效");
    const spanId = bounded(node.span_id, 256);
    if (bounded(node.trace_id, 256) !== traceId) fail("子代理Trace身份不匹配");
    if (seenSpans.has(spanId)) fail("子代理Trace节点重复");
    seenSpans.add(spanId);
    return {
      run_id: expected.runId,
      trace_id: traceId,
      span_id: spanId,
      parent_span_id: nullable(node.parent_span_id, 256),
      kind: bounded(node.kind, 256),
      start: moment(node.start),
      end: nullableMoment(node.end),
      status: bounded(node.status, 256),
      attributes: attributes as Record<string, unknown>,
    };
  });
  return {
    scope,
    trace: { run_id: expected.runId, trace_id: traceId, complete: trace.complete, reasons: trace.reasons as string[], spans },
  };
}

/** scoped approvals 来自 runtime service 原始记录：run_id 由服务端可选携带。 */
export interface ScopedApprovalRecord extends Record<string, unknown> {
  request_id: string;
  call_id: string;
  name: string;
  arguments: Record<string, unknown>;
  arguments_hash: string;
  tool_hash: string;
  expires_at: number | null;
  run_id?: string;
}
export interface ScopedApprovalsEnvelope { scope: SubagentScope; approvals: ScopedApprovalRecord[] }

export function parseScopedApprovalsEnvelope(
  raw: unknown,
  expected: { workspaceId: string; sessionId: string; agentId: string; runId: string; rootTurnId?: string },
): ScopedApprovalsEnvelope {
  const value = object_(raw);
  required(value, ["scope", "approvals"]);
  const scope = parseSubagentScope(value.scope, {
    workspaceId: expected.workspaceId,
    sessionId: expected.sessionId,
    agentId: expected.agentId,
    runId: expected.runId,
    ...(expected.rootTurnId !== undefined ? { rootTurnId: expected.rootTurnId } : { sessionRange: true }),
  });
  if (!Array.isArray(value.approvals)) fail("子代理审批无效");
  const approvals: ScopedApprovalRecord[] = value.approvals.map(item => {
    const record = object_(item);
    required(record, ["request_id", "call_id", "name", "arguments", "arguments_hash", "tool_hash", "expires_at"]);
    const args = record.arguments;
    if (typeof args !== "object" || args === null || Array.isArray(args)) fail("子代理审批无效");
    if (record.expires_at !== null && typeof record.expires_at !== "number") fail("子代理审批无效");
    if (record.run_id !== undefined && record.run_id !== expected.runId) fail("子代理审批跨运行");
    const parsed: ScopedApprovalRecord = {
      request_id: bounded(record.request_id, 256),
      call_id: bounded(record.call_id, 256),
      name: bounded(record.name, 256),
      arguments: args as Record<string, unknown>,
      arguments_hash: bounded(record.arguments_hash, 256),
      tool_hash: bounded(record.tool_hash, 256),
      expires_at: record.expires_at === null ? null : moment(record.expires_at),
    };
    if (record.run_id !== undefined) parsed.run_id = expected.runId;
    return parsed;
  });
  return { scope, approvals };
}

export interface ScopedInteractionsEnvelope {
  scope: SubagentScope;
  pending: InteractionRequest[];
  mode: InteractionMode;
  revision: number;
}

export function parseScopedInteractionsEnvelope(
  raw: unknown,
  expected: { workspaceId: string; sessionId: string; agentId: string; runId: string; rootTurnId?: string },
): ScopedInteractionsEnvelope {
  const value = object_(raw);
  required(value, ["scope", "pending", "mode", "revision"]);
  const scope = parseSubagentScope(value.scope, {
    workspaceId: expected.workspaceId,
    sessionId: expected.sessionId,
    agentId: expected.agentId,
    runId: expected.runId,
    ...(expected.rootTurnId !== undefined ? { rootTurnId: expected.rootTurnId } : { sessionRange: true }),
  });
  const mode = literal(value.mode, ["execute", "plan"], "子代理交互模式无效");
  const revision = integer(value.revision);
  if (!Array.isArray(value.pending)) fail("子代理交互无效");
  const pending = value.pending.map(item => {
    const request = parseInteractionRequest(item);
    if (request.status !== "pending") fail("子代理交互请求无效");
    if (request.workspace_id !== expected.workspaceId || request.session_id !== expected.sessionId
      || request.run_id !== expected.runId) fail("子代理交互请求跨运行");
    return request;
  });
  return { scope, pending, mode, revision };
}

/** 精确写句柄：fence来自读取到的scope，客户端不生成也不改写。 */
export interface ScopedChildHandle { fence: string; activation_id: string; task_id: string }
export type ScopedChildControlBody = ScopedChildHandle;
export interface ScopedChildMessageBody extends ScopedChildHandle { request_key: string; text: string; wake: WakeMode }
export interface ScopedApprovalReply {
  request_key: string;
  call_id: string;
  arguments_hash: string;
  tool_hash: string;
  allow: boolean;
  scope?: "once" | "session";
}
export interface ScopedChildApprovalBody extends ScopedChildHandle { reply: ScopedApprovalReply }
export interface ScopedChildAnswerBody extends ScopedChildHandle { call_id: string; reply: InteractionAnswerBody }
export interface ScopedChildCancelBody extends ScopedChildHandle { call_id: string; reply: InteractionCancelBody }

/** 发送回执与legacy同形（scoped恒为started:false）；复用旧解析。 */
export function parseScopedSendReceipt(raw: unknown, agentId: string): SubagentSendReceipt {
  return parseSubagentSendReceipt(raw, agentId);
}

/** 审批复执是域内结果字典；复用旧解析。 */
export function parseScopedApprovalReply(raw: unknown): Record<string, unknown> {
  return parseSubagentApprovalReply(raw);
}

export interface ScopedControlReceipt {
  agent_id: string;
  interrupted?: true;
  closed?: true;
  activation_id: string;
  task_id: string;
  stopped_run_ids: string[];
  cleanup: unknown[];
}

export function parseScopedControlReceipt(
  raw: unknown,
  agentId: string,
  action: "interrupt" | "close",
  handle: ScopedChildHandle,
): ScopedControlReceipt {
  const value = object_(raw);
  required(value, ["agent_id", "activation_id", "task_id", "stopped_run_ids", "cleanup"]);
  const flag = action === "interrupt" ? "interrupted" : "closed";
  if (value[flag] !== true) fail("子代理控制回执无效");
  const agent = bounded(value.agent_id, 256);
  if (agent !== agentId) fail("子代理身份不匹配");
  const activationId = bounded(value.activation_id, 256);
  const taskId = bounded(value.task_id, 256);
  if (activationId !== handle.activation_id || taskId !== handle.task_id) fail("子代理控制回执句柄不匹配");
  if (!Array.isArray(value.stopped_run_ids) || !Array.isArray(value.cleanup)) fail("子代理控制回执无效");
  const receipt: ScopedControlReceipt = {
    agent_id: agent,
    activation_id: activationId,
    task_id: taskId,
    stopped_run_ids: value.stopped_run_ids.map(runId => bounded(runId, 256)),
    cleanup: value.cleanup as unknown[],
  };
  if (action === "interrupt") receipt.interrupted = true;
  else receipt.closed = true;
  return receipt;
}

/** answer/cancel 返回落定的 interaction_requests 行；身份与终态绑定运行。 */
export function parseScopedInteractionSettle(
  raw: unknown,
  action: "answer" | "cancel",
  expected: { workspaceId: string; sessionId: string; runId: string },
): InteractionRequest {
  const request = parseInteractionRequest(raw);
  if (request.status !== (action === "answer" ? "answered" : "cancelled")) fail("子代理交互回执状态无效");
  if (request.workspace_id !== expected.workspaceId || request.session_id !== expected.sessionId
    || request.run_id !== expected.runId) fail("子代理交互回执身份不匹配");
  return request;
}
