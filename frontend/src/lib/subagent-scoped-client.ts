// 子代理 scoped 控制面请求：路径与DTO严格对齐后端 Revision-2 scoped 路由；
// 全部经统一 request 入口，写操作只透传调用方提供的 fence 句柄，发送前做
// 本地校验（fail closed），权限判定完全交给服务端（403 原样冒泡）。
import { request } from "../api";
import {
  parseScopedApprovalsEnvelope,
  parseScopedControlReceipt,
  parseScopedEventsPage,
  parseScopedHistoryPage,
  parseScopedInteractionSettle,
  parseScopedInteractionsEnvelope,
  parseScopedMembersPage,
  parseScopedRunEnvelope,
  parseScopedSendReceipt,
  parseScopedTraceEnvelope,
  parseSubagentScope,
  SCOPED_EVENTS_PAGE_MAX,
  SCOPED_PAGE_MAX,
  type ScopedApprovalsEnvelope,
  type ScopedChildAnswerBody,
  type ScopedChildApprovalBody,
  type ScopedChildCancelBody,
  type ScopedChildControlBody,
  type ScopedChildHandle,
  type ScopedChildMessageBody,
  type ScopedControlReceipt,
  type ScopedEventsPage,
  type ScopedHistoryKind,
  type ScopedHistoryPage,
  type ScopedInteractionsEnvelope,
  type ScopedMembersPage,
  type ScopedRowFor,
  type ScopedRunEnvelope,
  type SubagentScope,
} from "./subagent-scoped-contracts";
import { parseSubagentApprovalReply, type SubagentSendReceipt } from "./subagent-contracts";
import type { InteractionRequest } from "./interaction-contracts";
import type { TraceDetail } from "./trace-contracts";

const FENCE_PATTERN = /^[0-9a-f]{64}$/;
const MESSAGE_KEY_PATTERN = /^[A-Za-z0-9_.:-]+$/;
const PRINTABLE_KEY_PATTERN = /^[\x21-\x7E]+$/;
const WAKE_MODES = ["auto", "queue_only"] as const;
const SCOPE_KINDS: readonly ScopedHistoryKind[] = ["tasks", "activations", "runs"];

function invalid(message = "子代理scoped请求无效"): never { throw new Error(message); }

function pathId(value: string, max: number): string {
  if (typeof value !== "string" || !value || value.length > max) invalid("子代理scoped路径参数无效");
  return encodeURIComponent(value);
}

function subagentBase(workspaceId: string, sessionId: string): string {
  if (!workspaceId || !sessionId) invalid();
  return "/v2/workspaces/" + pathId(workspaceId, 64) + "/sessions/" + pathId(sessionId, 64) + "/subagents";
}

export function scopedSubagentPath(workspaceId: string, sessionId: string, agentId: string, suffix = ""): string {
  return subagentBase(workspaceId, sessionId) + "/" + pathId(agentId, 36) + suffix;
}

interface QueryParts { rootTurnId?: string; runId?: string; cursor?: string; fromSeq?: number; limit?: number }

/** root_turn_id/run_id/cursor/from_seq/limit 语义与取值范围遵后端查询定义。 */
function scopedQueryString(parts: QueryParts, maxLimit: number): string {
  const params = new URLSearchParams();
  if (parts.rootTurnId !== undefined) params.set("root_turn_id", pathId(parts.rootTurnId, 36));
  if (parts.runId !== undefined) params.set("run_id", pathId(parts.runId, 36));
  if (parts.cursor !== undefined) {
    if (typeof parts.cursor !== "string" || !parts.cursor || parts.cursor.length > 2048) invalid("子代理scoped游标无效");
    if (parts.fromSeq !== undefined && parts.fromSeq !== 0) invalid("子代理scoped游标与from_seq互斥");
    params.set("cursor", parts.cursor);
  } else if (parts.fromSeq !== undefined) {
    if (!Number.isSafeInteger(parts.fromSeq) || parts.fromSeq < 0) invalid("子代理scoped from_seq无效");
    params.set("from_seq", String(parts.fromSeq));
  }
  if (parts.limit !== undefined) {
    if (!Number.isSafeInteger(parts.limit) || parts.limit < 1 || parts.limit > maxLimit) invalid("子代理scoped limit无效");
    params.set("limit", String(parts.limit));
  }
  const suffix = params.toString();
  return suffix ? "?" + suffix : "";
}

export interface ScopedPageQuery { cursor?: string; limit?: number; rootTurnId?: string }
export interface ScopedEventsQuery { cursor?: string; fromSeq?: number; limit?: number; rootTurnId?: string }
export interface ScopedScopeQuery { rootTurnId?: string; runId?: string }
export interface ScopedRunQuery { rootTurnId?: string }
export interface ScopedWriteQuery { rootTurnId?: string; runId?: string }

export async function listScopedSubagents(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  query: ScopedPageQuery = {},
  signal?: AbortSignal,
): Promise<ScopedMembersPage> {
  const path = subagentBase(workspaceId, sessionId) + "/scope/members" + scopedQueryString(query, SCOPED_PAGE_MAX);
  return parseScopedMembersPage(
    await request(path, apiKey, undefined, signal),
    { workspaceId, sessionId, rootTurnId: query.rootTurnId },
  );
}

export async function readScopedChildScope(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  query: ScopedScopeQuery = {},
  signal?: AbortSignal,
): Promise<SubagentScope> {
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/scope" + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseSubagentScope(await request(path, apiKey, undefined, signal), {
    workspaceId,
    sessionId,
    agentId,
    runId: query.runId ?? null,
    ...(query.rootTurnId !== undefined ? { rootTurnId: query.rootTurnId } : { sessionRange: true }),
  });
}

export async function readScopedChildHistory<K extends ScopedHistoryKind>(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  kind: K,
  query: ScopedPageQuery = {},
  signal?: AbortSignal,
): Promise<ScopedHistoryPage<ScopedRowFor<K>>> {
  if (!SCOPE_KINDS.includes(kind)) invalid("子代理scoped历史类别无效");
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/history/" + kind + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseScopedHistoryPage(await request(path, apiKey, undefined, signal), kind, {
    workspaceId,
    sessionId,
    agentId,
    rootTurnId: query.rootTurnId,
  });
}

export async function readScopedRunEvents(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  runId: string,
  query: ScopedEventsQuery = {},
  signal?: AbortSignal,
): Promise<ScopedEventsPage> {
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/runs/" + pathId(runId, 36) + "/events"
    + scopedQueryString(query, SCOPED_EVENTS_PAGE_MAX));
  return parseScopedEventsPage(await request(path, apiKey, undefined, signal), {
    workspaceId, sessionId, agentId, runId, rootTurnId: query.rootTurnId,
  });
}

export async function readScopedRunValue(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  runId: string,
  query: ScopedRunQuery = {},
  signal?: AbortSignal,
): Promise<ScopedRunEnvelope> {
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/runs/" + pathId(runId, 36)
    + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseScopedRunEnvelope(await request(path, apiKey, undefined, signal), {
    workspaceId, sessionId, agentId, runId, rootTurnId: query.rootTurnId,
  });
}

export async function readScopedRunTrace(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  runId: string,
  query: ScopedRunQuery = {},
  signal?: AbortSignal,
): Promise<{ scope: SubagentScope; trace: TraceDetail }> {
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/runs/" + pathId(runId, 36) + "/trace"
    + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseScopedTraceEnvelope(await request(path, apiKey, undefined, signal), {
    workspaceId, sessionId, agentId, runId, rootTurnId: query.rootTurnId,
  });
}

export async function readScopedRunApprovals(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  runId: string,
  query: ScopedRunQuery = {},
  signal?: AbortSignal,
): Promise<ScopedApprovalsEnvelope> {
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/runs/" + pathId(runId, 36) + "/approvals"
    + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseScopedApprovalsEnvelope(await request(path, apiKey, undefined, signal), {
    workspaceId, sessionId, agentId, runId, rootTurnId: query.rootTurnId,
  });
}

export async function readScopedRunInteractions(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  runId: string,
  query: ScopedRunQuery = {},
  signal?: AbortSignal,
): Promise<ScopedInteractionsEnvelope> {
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/runs/" + pathId(runId, 36) + "/interactions"
    + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseScopedInteractionsEnvelope(await request(path, apiKey, undefined, signal), {
    workspaceId, sessionId, agentId, runId, rootTurnId: query.rootTurnId,
  });
}

function requireHandle(body: ScopedChildHandle): void {
  if (typeof body !== "object" || body === null) invalid("子代理scoped写体无效");
  if (typeof body.fence !== "string" || !FENCE_PATTERN.test(body.fence)) invalid("子代理scoped围栏无效");
  for (const key of ["activation_id", "task_id"] as const) {
    const value = body[key];
    if (typeof value !== "string" || !value || value.length > 36) invalid("子代理scoped写体句柄无效");
  }
}

function requireMessageBody(body: ScopedChildMessageBody): void {
  requireHandle(body);
  if (typeof body.request_key !== "string" || !MESSAGE_KEY_PATTERN.test(body.request_key) || body.request_key.length > 128) {
    invalid("子代理scoped request_key无效");
  }
  if (typeof body.text !== "string" || !body.text || body.text.length > 262144) invalid("子代理scoped消息无效");
  if (!WAKE_MODES.includes(body.wake)) invalid("子代理scoped唤醒方式无效");
}

function requireApprovalBody(body: ScopedChildApprovalBody): void {
  requireHandle(body);
  const reply = body.reply;
  if (typeof reply !== "object" || reply === null) invalid("子代理scoped审批无效");
  if (typeof reply.request_key !== "string" || !reply.request_key || reply.request_key.length > 128) invalid("子代理scoped request_key无效");
  if (typeof reply.call_id !== "string" || !reply.call_id || reply.call_id.length > 256) invalid("子代理scoped审批无效");
  for (const key of ["arguments_hash", "tool_hash"] as const) {
    const value = reply[key];
    if (typeof value !== "string" || !value || value.length > 256) invalid("子代理scoped审批无效");
  }
  if (typeof reply.allow !== "boolean") invalid("子代理scoped审批无效");
  if (reply.scope !== undefined && reply.scope !== "once" && reply.scope !== "session") invalid("子代理scoped审批范围无效");
  // 拒绝永远单次：与后端 ApprovalReply 校验同口径，本地先行拒绝。
  if (!reply.allow && reply.scope === "session") invalid("子代理scoped拒绝不能携带会话范围");
}

function requireInteractionReply(reply: unknown): void {
  if (typeof reply !== "object" || reply === null) invalid("子代理scoped交互回复无效");
  const value = reply as Record<string, unknown>;
  if (typeof value.request_key !== "string" || !PRINTABLE_KEY_PATTERN.test(value.request_key) || value.request_key.length > 128) {
    invalid("子代理scoped request_key无效");
  }
  if (typeof value.expected_revision !== "number" || !Number.isSafeInteger(value.expected_revision) || value.expected_revision < 1) {
    invalid("子代理scoped交互版本无效");
  }
}

function requireAnswerBody(body: ScopedChildAnswerBody): void {
  requireHandle(body);
  if (typeof body.call_id !== "string" || !body.call_id || body.call_id.length > 128) invalid("子代理scoped call_id无效");
  requireInteractionReply(body.reply);
  if (!Array.isArray(body.reply.answers)) invalid("子代理scoped交互回复无效");
  for (const answer of body.reply.answers) {
    const item = answer as unknown;
    if (typeof item !== "object" || item === null) invalid("子代理scoped交互回复无效");
    const fields = item as Record<string, unknown>;
    if (typeof fields.question_id !== "string" || !fields.question_id || fields.question_id.length > 256) invalid("子代理scoped交互回复无效");
    if (!Array.isArray(fields.option_ids) || fields.option_ids.some(id => typeof id !== "string" || !id || id.length > 256)) {
      invalid("子代理scoped交互回复无效");
    }
    if (fields.text !== null && typeof fields.text !== "string") invalid("子代理scoped交互回复无效");
  }
  if (body.reply.confirmed !== null && typeof body.reply.confirmed !== "boolean") invalid("子代理scoped交互回复无效");
}

function requireCancelBody(body: ScopedChildCancelBody): void {
  requireHandle(body);
  if (typeof body.call_id !== "string" || !body.call_id || body.call_id.length > 128) invalid("子代理scoped call_id无效");
  requireInteractionReply(body.reply);
  if (typeof body.reply.reason !== "string") invalid("子代理scoped交互回复无效");
}

export async function sendScopedChildMessage(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  body: ScopedChildMessageBody,
  query: ScopedWriteQuery = {},
): Promise<SubagentSendReceipt> {
  requireMessageBody(body);
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/scoped/messages"
    + scopedQueryString({ rootTurnId: query.rootTurnId, runId: query.runId }, SCOPED_PAGE_MAX));
  return parseScopedSendReceipt(await request(path, apiKey, body), agentId);
}

export async function controlScopedChild(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  action: "interrupt" | "close",
  body: ScopedChildControlBody,
  query: ScopedWriteQuery = {},
): Promise<ScopedControlReceipt> {
  requireHandle(body);
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/scoped/" + action
    + scopedQueryString({ rootTurnId: query.rootTurnId, runId: query.runId }, SCOPED_PAGE_MAX));
  return parseScopedControlReceipt(await request(path, apiKey, body), agentId, action, body);
}

export async function replyScopedChildApproval(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  runId: string,
  requestId: string,
  body: ScopedChildApprovalBody,
  query: ScopedRunQuery = {},
): Promise<Record<string, unknown>> {
  // 审批与其他写同路径口径：客户端只负责把句柄原样送达，approve 权限由
  // 服务端判定；服务端拒绝时原样403冒泡，客户端不自造 approve==write。
  requireApprovalBody(body);
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/runs/" + pathId(runId, 36)
    + "/approvals/" + pathId(requestId, 36) + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseSubagentApprovalReply(await request(path, apiKey, body));
}

export async function answerScopedInteraction(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  runId: string,
  requestId: string,
  body: ScopedChildAnswerBody,
  query: ScopedRunQuery = {},
): Promise<InteractionRequest> {
  requireAnswerBody(body);
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/runs/" + pathId(runId, 36)
    + "/interactions/" + pathId(requestId, 36) + "/answer" + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseScopedInteractionSettle(await request(path, apiKey, body), "answer", { workspaceId, sessionId, runId });
}

export async function cancelScopedInteraction(
  apiKey: string,
  workspaceId: string,
  sessionId: string,
  agentId: string,
  runId: string,
  requestId: string,
  body: ScopedChildCancelBody,
  query: ScopedRunQuery = {},
): Promise<InteractionRequest> {
  requireCancelBody(body);
  const path = scopedSubagentPath(workspaceId, sessionId, agentId, "/runs/" + pathId(runId, 36)
    + "/interactions/" + pathId(requestId, 36) + "/cancel" + scopedQueryString(query, SCOPED_PAGE_MAX));
  return parseScopedInteractionSettle(await request(path, apiKey, body), "cancel", { workspaceId, sessionId, runId });
}
