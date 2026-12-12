// S7b 成员执行详情：只读 v2 能力视图 + 投递状态 + 停止/审批/交互答复。
// 身份不匹配一律清空并显示服务端错误；能力视图 owner-only，被动成员看到投递状态与无权提示，
// 不回退到其他记录。launch.run_id 即使完成后仍为 null（r10 捕获），须经 turn 端点解析，不猜测。
import { Activity, AlertCircle, Bot, ChevronDown, Cpu, Layers, ShieldAlert, Wrench, X } from "lucide-react";
import { ParticipantAvatar } from "./ParticipantAvatar";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { request } from "../../api";
import { chatReason } from "../../lib/copy";
import { groupFileTools } from "../../lib/file-tool-groups";
import { projectTurn, type ExecutionPresentationSource, type ToolPresentation } from "../../lib/session-presentation";
import type { SubagentMember } from "../../lib/subagent-contracts";
import { parseInteractionState, type InteractionAnswerBody, type InteractionCancelBody, type InteractionRequest, type InteractionState } from "../../lib/interaction-contracts";
import { FileToolGroupCard } from "../../components/FileToolGroupCard";
import { ToolCallCard } from "../../components/ToolCallCard";
import { UserQuestion } from "../../components/UserQuestion";
import { CopyFeedback } from "../../components/messages/CopyFeedback";
import { MessageMarkdown } from "../../components/messages/MessageMarkdown";
import { Button } from "../../components/ui/button";
import { ScopedSubagentDialog } from "../../components/ScopedSubagentDialog";
import { useCopyFeedback } from "../../hooks/use-copy-feedback";
import { listScopedSubagents } from "../../lib/subagent-scoped-client";
import type { ScopedMemberSummary } from "../../lib/subagent-scoped-contracts";
import { usePeerWorkspace } from "../../hooks/use-peer-workspace";
import { formatMessageTime } from "./contracts";
import { PeerWorkspaceReview } from "./PeerWorkspaceReview";
import ExecutionPreviews from "./ExecutionPreviews";

export type ExecutionDrawerTab = "status" | "diff" | "subagents" | "config";

export interface MessagePreview {
  text: string;
  createdAt?: number | null;
}

export interface ExecutionDetailsProps {
  apiKey: string;
  workspace: string;
  roomId: string;
  memberId: string;
  deliveryId?: string;
  memberName: string;
  memberAvatar?: string | null;
  canWrite: boolean;
  canApprove?: boolean;
  refresh: number;
  initialTab?: ExecutionDrawerTab;
  messagePreviews?: Record<string, MessagePreview>;
  onClose: () => void;
  onChanged: () => void;
  onTrace?: (sessionId: string, turnId: string) => void;
}

export interface MemberLaunch {
  deliveryId: string;
  messageId: string | null;
  createdAt: number | null;
  status: string;
  code: string | null;
  sessionId: string;
  turnId: string;
  runId: string | null;
}

export interface CapabilityToolRow {
  name: string;
  eligible: boolean;
  unavailableReason: string | null;
  approval: string | null;
}

export interface CapabilityRecord {
  schemaVersion: string;
  sessionId: string;
  runId: string | null;
  projectId: string | null;
  environment: Record<string, unknown> | null;
  environmentLabel: string;
  environmentReason: string | null;
  bindingError: string | null;
  sourceError: string | null;
  roleVersion: number | null;
  configuredRoleName: string | null;
  rolePrompt: string | null;
  configuredModel: Record<string, unknown> | null;
  modelSource: string;
  sessionModel: Record<string, unknown> | null;
  runModel: Record<string, unknown> | null;
  runStatus: string | null;
  contextPolicy: Record<string, unknown> | null;
  environmentTools: string[];
  roleCeiling: string[] | null;
  sourceCeiling: string[] | null;
  eligible: string[];
  tools: CapabilityToolRow[];
  lastRequestTools: string[] | null;
  pending: { callId: string; requestId: string; name: string; arguments: unknown; argumentsHash: string | null; toolHash: string | null }[];
  executionPolicy: string;
}

interface DeliveryPage {
  entries: { id: string; messageId: string | null; targetId: string; status: string; code: string | null; createdAt: number | null; launch: { sessionId: string; turnId: string; runId: string | null } | null }[];
  complete: boolean;
}

interface SubagentPageResult {
  members: SubagentMember[];
  truncated: boolean;
}

type Failure = { code: string | null; text: string };

const statusLabels: Record<string, string> = {
  queued: "排队中", held: "已暂存", running: "执行中", waiting_input: "等待输入",
  waiting_child: "等待子代理", waiting_resource: "等待资源",
  completed: "已完成", failed: "失败", cancelled: "已停止",
};

const terminalStatuses = ["completed", "failed", "cancelled"];

const reasonLabels: Record<string, string> = {
  workspace_initialization_failed: "工作区初始化未能启动，请查看准备记录",
  work_mode_selection_required: "自动工作区规划未完成，任务执行尚未开始",
  project_service_running: "项目常驻服务仍占用工作区，请先停止对应服务",
  model_images_unavailable: "所选模型未开启图像能力", feature_not_enabled: "功能未启用",
  not_provided_by_environment: "当前环境不提供", project_not_associated: "未关联项目",
  role_excluded: "角色未允许", source_not_authorized: "来源未授权",
  delegation_not_authorized: "未获子代理委派", peer_management_not_delegated: "未向群内成员开放管理",
  requires_mcp_resource_source: "需要 MCP 资源来源", mcp_connection_not_opened: "MCP 连接未打开",
  web_service_not_configured: "Web 服务未配置", project_readonly: "项目只允许读取",
  environment_binding_changed: "项目环境已切换，此执行记录只读；后续任务使用当前项目环境", environment_not_configured: "环境未配置",
  environment_not_prepared: "项目环境尚未准备", environment_not_ready: "环境当前不可执行",
  environment_project_not_ready: "项目尚未就绪", permission_denied: "当前来源无权执行",
  requires_runtime_recheck: "历史记录，需运行时复核后才能执行", cancelled: "执行已停止",
};

const selectionSources: Record<string, string> = { project: "项目默认", session: "会话明确选择", host: "宿主默认" };
const modelSources: Record<string, string> = {
  role: "角色指定", session: "会话指定", account_default: "账号默认", frozen: "按冻结选择", host: "宿主模型",
};
const policies: Record<string, string> = { manual: "逐次确认", auto: "规则与模型自动评估", bypass: "按来源授权执行" };

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function text(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

function list(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

function failure(error: unknown, ownerOnly = false): Failure {
  if (error instanceof Error && error.message === "记录格式无效") {
    return { code: null, text: "服务端返回的记录格式无效，已停止显示。" };
  }
  const code = error instanceof Error && "code" in error && typeof (error as { code: unknown }).code === "string"
    ? (error as { code: string }).code : null;
  if (ownerOnly && (code === "not_found" || code === "permission_denied")) {
    return { code, text: "当前身份无权读取此执行记录。" };
  }
  return { code, text: chatReason(error) };
}

// r10 实际捕获：target 是 {agent_id, version}；兼容 ParticipantRef 形状的 {kind, id}。
function targetId(target: Record<string, unknown>): string | null {
  if (typeof target.agent_id === "string" && typeof target.version === "number") return target.agent_id;
  if (typeof target.kind === "string" && typeof target.id === "string") return target.id;
  return null;
}

export function parseDeliveries(value: unknown): DeliveryPage {
  if (!Array.isArray(value)) throw new Error("记录格式无效");
  const entries: DeliveryPage["entries"] = [];
  for (const raw of value) {
    if (!isRecord(raw)) throw new Error("记录格式无效");
    const id = text(raw.id);
    const status = text(raw.status);
    const target = isRecord(raw.target) ? raw.target : null;
    const owner = target ? targetId(target) : null;
    if (!id || !status || !owner) throw new Error("记录格式无效");
    const createdAt = raw.created_at === undefined || raw.created_at === null ? null : raw.created_at;
    if (createdAt !== null && (typeof createdAt !== "number" || !Number.isFinite(createdAt) || createdAt < 0)) throw new Error("记录格式无效");
    const launch = raw.launch;
    const messageId = text(raw.message_id);
    if (launch === null || launch === undefined) {
      entries.push({ id, messageId, targetId: owner, status, code: text(raw.code), createdAt, launch: null });
      continue;
    }
    if (!isRecord(launch) || typeof launch.session_id !== "string" || typeof launch.turn_id !== "string"
      || !(typeof launch.run_id === "string" || launch.run_id === null)) throw new Error("记录格式无效");
    entries.push({
      id, messageId, targetId: owner, status, code: text(raw.code), createdAt,
      launch: { sessionId: launch.session_id, turnId: launch.turn_id, runId: launch.run_id },
    });
  }
  return { entries, complete: value.length < 200 };
}

// GET /sessions/{sid}/turns/{tid} 的 TurnView（r10 捕获形状）。
export function parseTurn(value: unknown): { turnId: string; sessionId: string; status: string; runId: string | null; transcript?: ExecutionPresentationSource["transcript"] } {
  if (!isRecord(value) || typeof value.id !== "string" || typeof value.session_id !== "string") throw new Error("记录格式无效");
  const transcript = Array.isArray(value.transcript)
    ? (value.transcript.filter(item => isRecord(item) && typeof item.role === "string" && typeof item.content === "string") as NonNullable<ExecutionPresentationSource["transcript"]>)
    : null;
  return {
    turnId: value.id, sessionId: value.session_id,
    status: typeof value.status === "string" ? value.status : "",
    runId: typeof value.run_id === "string" && value.run_id.length > 0 ? value.run_id : null,
    ...(transcript && transcript.length > 0 ? { transcript } : {}),
  };
}

export function formatExecutionOptionLabel(
  item: MemberLaunch,
  index: number,
  total: number,
  messagePreviews?: Record<string, MessagePreview>,
): string {
  const num = `#${total - index}`;
  const preview = item.messageId ? messagePreviews?.[item.messageId] : undefined;
  const timeText = formatMessageTime(item.createdAt ?? preview?.createdAt ?? null);
  const statusText = statusLabels[item.status] ?? item.status;
  const parts: string[] = [num];
  if (timeText) parts.push(timeText);
  parts.push(statusText);
  if (!item.sessionId) parts.push("未启动");
  if (item.code) parts.push(item.code);
  const snippetRaw = preview?.text?.trim() ?? "";
  if (snippetRaw) {
    const chars = Array.from(snippetRaw);
    parts.push(chars.length > 30 ? chars.slice(0, 30).join("") + "…" : snippetRaw);
  } else if (item.runId) {
    parts.push(item.runId.slice(0, 8));
  }
  return parts.join(" · ");
}

function mapTurnStatus(status: string): ExecutionPresentationSource["status"] {
  if (status === "completed") return "completed";
  if (status === "running" || status === "awaiting" || status === "waiting_input" || status === "waiting_child" || status === "waiting_resource") return "running";
  if (status === "queued" || status === "held") return "queued";
  if (status === "cancelled" || status === "interrupted") return "interrupted";
  return "failed";
}

function mergeEventsBySeq(existing: Record<string, unknown>[], incoming: Record<string, unknown>[]): Record<string, unknown>[] {
  if (!incoming.length) return existing;
  const bySeq = new Map<number, Record<string, unknown>>();
  for (const ev of existing) {
    if (typeof ev.seq === "number") bySeq.set(ev.seq, ev);
  }
  for (const ev of incoming) {
    if (typeof ev.seq === "number") bySeq.set(ev.seq, ev);
  }
  return [...bySeq.entries()].sort((a, b) => a[0] - b[0]).map(([, ev]) => ev);
}

async function fetchTurnEventsPageRange(
  apiKey: string,
  base: string,
  turnId: string,
  startSeq: number,
  signal: AbortSignal,
): Promise<{ events: Record<string, unknown>[]; truncated: boolean }> {
  const collected: Record<string, unknown>[] = [];
  let fromSeq = startSeq;
  let truncated = false;
  for (let page = 0; page < 20; page += 1) {
    if (signal.aborted) break;
    const raw = await request(
      `${base}/turns/${encodeURIComponent(turnId)}/events?from_seq=${fromSeq}&limit=64`,
      apiKey,
      undefined,
      signal,
    );
    if (!Array.isArray(raw)) break;
    const rows = raw.filter(isRecord);
    if (!rows.length) break;
    collected.push(...rows);
    const lastSeq = rows[rows.length - 1]?.seq;
    if (rows.length < 64 || typeof lastSeq !== "number" || lastSeq < fromSeq) break;
    fromSeq = lastSeq + 1;
    if (page === 19) truncated = true;
  }
  return { events: collected, truncated };
}

export function parseCapability(value: unknown): CapabilityRecord {
  if (!isRecord(value) || value.schema_version !== "execution-capabilities/1"
    || typeof value.session_id !== "string") throw new Error("记录格式无效");
  if (!Array.isArray(value.tools)) throw new Error("记录格式无效");
  const tools: CapabilityToolRow[] = value.tools.map(row => {
    if (!isRecord(row) || typeof row.name !== "string" || typeof row.eligible !== "boolean") throw new Error("记录格式无效");
    return {
      name: row.name, eligible: row.eligible,
      unavailableReason: text(row.unavailable_reason), approval: text(row.approval),
    };
  });
  const environment = isRecord(value.environment) ? value.environment : null;
  const role = isRecord(value.role) ? value.role : null;
  const roleAgent = role && isRecord(role.agent) ? role.agent : null;
  const configuredRole = isRecord(value.configured_role) ? value.configured_role : null;
  const lastRequest = isRecord(value.last_model_request_tools) ? value.last_model_request_tools : null;
  const pending = Array.isArray(value.pending_approvals) ? value.pending_approvals.map(row => {
    if (!isRecord(row) || typeof row.name !== "string" || typeof row.call_id !== "string"
      || typeof row.request_id !== "string") throw new Error("记录格式无效");
    return {
      callId: row.call_id, requestId: row.request_id, name: row.name,
      arguments: row.arguments ?? null,
      argumentsHash: text(row.arguments_hash), toolHash: text(row.tool_hash),
    };
  }) : [];
  const ceiling = (input: unknown): string[] | null => input === null ? null : list(input);
  return {
    schemaVersion: value.schema_version,
    sessionId: value.session_id,
    runId: typeof value.run_id === "string" ? value.run_id : null,
    projectId: typeof value.project_id === "string" ? value.project_id : null,
    environment, environmentLabel: typeof value.environment_label === "string" ? value.environment_label : "历史冻结运行环境",
    environmentReason: text(value.environment_unavailable_reason),
    bindingError: text(value.binding_error), sourceError: text(value.source_error),
    roleVersion: roleAgent && typeof roleAgent.version === "number" ? roleAgent.version : null,
    configuredRoleName: configuredRole && typeof configuredRole.name === "string" ? configuredRole.name : null,
    rolePrompt: role && typeof role.role_prompt === "string" ? role.role_prompt
      : configuredRole && typeof configuredRole.role_prompt === "string" ? configuredRole.role_prompt : null,
    configuredModel: isRecord(value.configured_model) ? value.configured_model : null,
    modelSource: typeof value.model_source === "string" ? value.model_source : "",
    sessionModel: isRecord(value.session_frozen_model) ? value.session_frozen_model : null,
    runModel: isRecord(value.run_frozen_model) ? value.run_frozen_model : null,
    runStatus: typeof value.run_status === "string" ? value.run_status : null,
    contextPolicy: isRecord(value.context) && isRecord(value.context.policy) ? value.context.policy : null,
    environmentTools: list(value.environment_tools),
    roleCeiling: ceiling(value.role_tool_ceiling), sourceCeiling: ceiling(value.source_tool_ceiling),
    eligible: list(value.policy_eligible_tools),
    tools,
    lastRequestTools: lastRequest && Array.isArray(lastRequest.tools)
      ? lastRequest.tools.flatMap(row => isRecord(row) && typeof row.name === "string" ? [row.name] : []) : null,
    pending,
    executionPolicy: typeof value.execution_policy === "string" ? value.execution_policy : "",
  };
}

export function parseSubagents(value: unknown): SubagentPageResult {
  if (!isRecord(value) || !Array.isArray(value.subagents)) throw new Error("记录格式无效");
  const members: SubagentMember[] = value.subagents.map(row => {
    if (!isRecord(row) || typeof row.agent_id !== "string" || typeof row.path !== "string"
      || typeof row.status !== "string" || typeof row.role !== "string" || typeof row.revision !== "number"
      || typeof row.tree_id !== "string" || typeof row.depth !== "number" || typeof row.profile !== "string"
      || typeof row.provider !== "string") throw new Error("记录格式无效");
    return row as unknown as SubagentMember;
  });
  return {
    members,
    truncated: typeof value.next_after_path === "string" && value.next_after_path.length > 0,
  };
}

function reasonLabel(code: string | null): string {
  return code ? reasonLabels[code] ?? code : "";
}

function modelText(value: Record<string, unknown> | null): string {
  if (!value) return "尚未运行";
  const selection = isRecord(value.selection) ? value.selection : null;
  const model = typeof value.model === "string" ? value.model
    : selection && typeof selection.model_id === "string" ? selection.model_id : "宿主模型未声明标识";
  const level = typeof value.reasoning_effort === "string" ? value.reasoning_effort
    : selection && typeof selection.reasoning_level === "string" ? selection.reasoning_level : "";
  return model + (level ? " · " + level : "");
}

function selectionText(value: Record<string, unknown> | null): string {
  if (!isRecord(value)) return "跟随账号默认；无默认时使用宿主模型";
  const gateway = typeof value.gateway_id === "string" ? value.gateway_id : "";
  const model = typeof value.model_id === "string" ? value.model_id : "";
  const level = typeof value.reasoning_level === "string" ? value.reasoning_level : "";
  return [gateway, model, level].filter(Boolean).join(" / ") || "跟随账号默认；无默认时使用宿主模型";
}

function namesLine(value: string[] | null): string {
  if (value === null) return "不额外收窄来源授权";
  if (!value.length) return "不允许模型工具";
  return value.join("、");
}

function count(value: unknown): string {
  return typeof value === "number" ? value.toLocaleString("en-US") : "—";
}

function Facts({ rows }: { rows: [string, string][] }) {
  return <dl className="collab-kv">
    {rows.map(([name, value]) => <div key={name} className="collab-kv-row">
      <dt>{name}</dt>
      <dd>{value}</dd>
    </div>)}
  </dl>;
}

function Section({ title, icon, badge, children }: { title: string; icon?: ReactNode; badge?: ReactNode; children: ReactNode }) {
  return <section className="collab-card">
    <div className="collab-card-head">
      <h3>{icon}{title}</h3>
      {badge}
    </div>
    <div className="collab-card-body">
      {children}
    </div>
  </section>;
}

const EMPTY_LAUNCH: MemberLaunch = { deliveryId: "", messageId: null, createdAt: null, status: "", code: null, sessionId: "", turnId: "", runId: null };

export default function ExecutionDetails({ apiKey, workspace, roomId, memberId, deliveryId: requestedDeliveryId = "", memberName, memberAvatar, canWrite, canApprove = false, refresh, initialTab = "status", messagePreviews, onClose, onChanged, onTrace }: ExecutionDetailsProps) {
  const [activeTab, setActiveTab] = useState<ExecutionDrawerTab>(initialTab);
  const [drawerWidth, setDrawerWidth] = useState(460);
  useEffect(() => { setActiveTab(initialTab); }, [initialTab]);
  const copyFeedback = useCopyFeedback();
  const [error, setError] = useState<Failure | null>(null);
  const [launches, setLaunches] = useState<MemberLaunch[] | null>(null);
  const [launchesOwner, setLaunchesOwner] = useState("");
  const [selected, setSelected] = useState(0);
  const [phasePick, setPhasePick] = useState<{ deliveryId: string; sessionId: string; turnId: string; runId: string | null; status: string; isCurrent: boolean } | null>(null);
  const [runId, setRunId] = useState<string | null>(null);
  const [runResolved, setRunResolved] = useState(false);
  const [record, setRecord] = useState<CapabilityRecord | null>(null);
  const [turnStatus, setTurnStatus] = useState("");
  const [turnTranscript, setTurnTranscript] = useState<ExecutionPresentationSource["transcript"]>(null);
  const [turnEvents, setTurnEvents] = useState<Record<string, unknown>[]>([]);
  const [turnEventsLoading, setTurnEventsLoading] = useState(false);
  const [turnEventsTruncated, setTurnEventsTruncated] = useState(false);
  const lastEventSeq = useRef(0);
  const [subagents, setSubagents] = useState<ScopedMemberSummary[] | null>(null);
  const [childPrincipal, setChildPrincipal] = useState<{ id: string; generation: number } | null>(null);
  const [child, setChild] = useState<{ identity: string; agentId: string; title: string } | null>(null);
  const [subagentError, setSubagentError] = useState<string | null>(null);
  const [subagentsTruncated, setSubagentsTruncated] = useState(false);
  const [interactions, setInteractions] = useState<InteractionState | null>(null);
  const [interactionError, setInteractionError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const scope = `${apiKey}\u0000${workspace}\u0000${roomId}\u0000${memberId}\u0000${requestedDeliveryId}`;
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const generation = useRef(0);
  const active = useRef<AbortController | null>(null);
  const launch = launchesOwner === scope && launches !== null && selected >= 0 && selected < launches.length ? launches[selected]! : EMPTY_LAUNCH;
  const workspaceState = usePeerWorkspace({ apiKey, target: { workspace, conversationId: roomId, agentId: memberId, deliveryId: launch.deliveryId || undefined, identityKey: scope }, canWrite, canApprove, enabled: launchesOwner === scope && launches !== null, refresh });
  const activePhase = workspaceState.phase?.current;
  const pickedPhase = phasePick?.deliveryId === launch.deliveryId ? workspaceState.review?.execution.phases.find(value => value.session_id === phasePick.sessionId && value.turn_id === phasePick.turnId && value.run_id === phasePick.runId) : null;
  const displayedPhase = pickedPhase ?? activePhase;
  const selectedPhase = displayedPhase?.session_id && displayedPhase.turn_id ? { deliveryId: launch.deliveryId, sessionId: displayedPhase.session_id, turnId: displayedPhase.turn_id, runId: displayedPhase.run_id, status: displayedPhase.status, isCurrent: displayedPhase.is_current } : null;
  const current = selectedPhase ? { ...launch, ...selectedPhase } : launch;
  const detailSnapshot = useRef({ scope, launches: launchesOwner === scope ? launches : null, selected, current });
  detailSnapshot.current = { scope, launches: launchesOwner === scope ? launches : null, selected, current };
  const historicalPhase = !!selectedPhase && !selectedPhase.isCurrent;
  const phaseControls = !!workspaceState.review && !workspaceState.error && !workspaceState.review.read_only_reason && !historicalPhase;
  const phaseIdentity = JSON.stringify([current.deliveryId, current.sessionId, current.turnId, current.runId]);
  const pollingIdentity = JSON.stringify([scope, phaseIdentity, historicalPhase]);
  const pollingScope = useRef({ identity: pollingIdentity, epoch: 0 });
  if (pollingScope.current.identity !== pollingIdentity) pollingScope.current = { identity: pollingIdentity, epoch: pollingScope.current.epoch + 1 };
  const pollingEpoch = pollingScope.current.epoch;
  const mutationBusy = useRef(false);
  mutationBusy.current = busy || stopping;
  const pollingActive = !!current.sessionId && !!current.turnId && !historicalPhase
    && (["queued", "running", "awaiting", "held", "accepted", "waiting_input", "waiting_child", "waiting_resource", "awaiting_approval"].includes(current.status)
      || ["queued", "running", "awaiting"].includes(record?.runStatus ?? "") || !!record?.pending.length || !!interactions?.pending.length);

  function clear() {
    setError(null); setRunId(null); setRunResolved(false); setRecord(null); setSubagents(null); setChildPrincipal(null);
    setSubagentError(null); setSubagentsTruncated(false); setInteractions(null);
    setInteractionError(null); setActionError(null); setStopError(null);
    setTurnStatus(""); setTurnTranscript(null); setTurnEvents([]); setTurnEventsLoading(false); setTurnEventsTruncated(false);
    lastEventSeq.current = 0;
  }

  const begin = useCallback(() => {
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const gen = ++generation.current;
    return { controller, live: () => !controller.signal.aborted && generation.current === gen && scopeRef.current === scope };
  }, [scope]);

  const loadDetail = useCallback(async (launch: MemberLaunch, signal: AbortSignal, live: () => boolean, silent = false) => {
    if (!launch.sessionId || !launch.turnId) { clear(); setRunResolved(true); return; }
    if (!silent) clear();
    let resolved = launch.runId;
    const sessionUrlBase = `/v2/workspaces/${encodeURIComponent(workspace)}/sessions/${encodeURIComponent(launch.sessionId)}`;
    try {
      // r10 捕获：完成的 launch.run_id 仍为 null；从精确 turn 解析运行，不用其他运行猜。
      if (!resolved) {
        const raw = await request(`${sessionUrlBase}/turns/${encodeURIComponent(launch.turnId)}`, apiKey, undefined, signal);
        const turn = parseTurn(raw);
        if (!live()) return;
        if (turn.sessionId !== launch.sessionId || turn.turnId !== launch.turnId) {
          setError({ code: "invalid_record", text: "返回的执行轮次与所选投递不一致，已停止显示。" });
          return;
        }
        resolved = turn.runId;
        setTurnStatus(turn.status);
        if (turn.transcript) setTurnTranscript(turn.transcript);
      }
      if (!resolved) {
        setRunId(null); setRunResolved(true);
        return;
      }
      setRunId(resolved); setRunResolved(true);
      const raw = await request(`${sessionUrlBase}/execution-environment?run_id=${encodeURIComponent(resolved)}`, apiKey, undefined, signal);
      const parsed = parseCapability(raw);
      if (!live()) return;
      // 服务端 owner 判定之外，客户端再核对会话与运行身份完全一致。
      if (parsed.sessionId !== launch.sessionId || (parsed.runId ?? "") !== resolved) {
        setRecord(null);
        setError({ code: "invalid_record", text: "返回记录与所选执行不一致，已停止显示。" });
        return;
      }
      setRecord(parsed); setError(null);
    } catch (requestError) {
      if (!live()) return;
      setRunId(resolved); setRunResolved(Boolean(resolved));
      setRecord(null);
      setError(failure(requestError, true));
      return;
    }
    if (!silent) setTurnEventsLoading(true);
    try {
      const startSeq = silent ? lastEventSeq.current : 0;
      const { events: fetched, truncated } = await fetchTurnEventsPageRange(apiKey, sessionUrlBase, launch.turnId, startSeq, signal);
      if (!live()) return;
      if (fetched.length > 0) {
        const maxSeq = fetched.reduce((acc, ev) => (typeof ev.seq === "number" && ev.seq > acc ? ev.seq : acc), startSeq);
        lastEventSeq.current = maxSeq + 1;
        setTurnEvents(prev => (silent ? mergeEventsBySeq(prev, fetched) : fetched));
      } else if (!silent) {
        setTurnEvents([]);
      }
      setTurnEventsTruncated(truncated);
    } catch {
      /* 历史或旧版服务端无事件流时不阻塞其余面板信息 */
    } finally {
      if (live()) setTurnEventsLoading(false);
    }
    try {
      const result = await listScopedSubagents(apiKey, workspace, launch.sessionId, { rootTurnId: launch.turnId, limit: 50 }, signal);
      if (!live()) return;
      setChildPrincipal({ id: result.scope.principal_id, generation: result.scope.generation });
      setSubagents(result.subagents.filter(member => member.role !== "root"));
      setSubagentsTruncated(result.next_cursor !== null);
    } catch (requestError) {
      if (!live()) return;
      setSubagents(null); setSubagentsTruncated(false);
      setSubagentError(failure(requestError).text);
    }
    try {
      const raw = await request(`/v2/workspaces/${encodeURIComponent(workspace)}/sessions/${encodeURIComponent(launch.sessionId)}/interactions`, apiKey, undefined, signal);
      const state = parseInteractionState(raw);
      if (!live()) return;
      setInteractions({ ...state, pending: state.pending.filter(item => item.session_id === launch.sessionId && item.turn_id === launch.turnId && item.run_id === resolved) });
      setInteractionError(null);
    } catch (requestError) {
      if (!live()) return;
      setInteractions(null);
      setInteractionError(failure(requestError).text);
    }
  }, [apiKey, workspace]);

  const load = useCallback(async (pick?: number) => {
    const previous = detailSnapshot.current.scope === scope ? detailSnapshot.current : null;
    const preserve = previous?.launches !== null && previous?.launches !== undefined;
    const { controller, live } = begin();
    if (!preserve) { clear(); setLaunches(null); setLaunchesOwner(""); setSelected(0); }
    try {
      const entries: DeliveryPage["entries"] = [];
      let after = "";
      for (let page = 0; ; page++) {
        const raw = await request(`/v2/workspaces/${encodeURIComponent(workspace)}/collaboration/conversations/${encodeURIComponent(roomId)}/deliveries?after_id=${encodeURIComponent(after)}&limit=200`, apiKey, undefined, controller.signal);
        const result = parseDeliveries(raw);
        entries.push(...result.entries);
        if (result.complete || page >= 24) break;
        after = result.entries.at(-1)!.id;
      }
      if (!live()) return;
      // UUID 不表示创建顺序；保留未启动投递，并优先使用服务端创建时间。
      const mine: MemberLaunch[] = entries
        .filter(entry => entry.targetId === memberId)
        .reverse().sort((left, right) => left.createdAt !== null && right.createdAt !== null ? right.createdAt - left.createdAt : 0)
        .map(entry => ({ ...EMPTY_LAUNCH, deliveryId: entry.id, messageId: entry.messageId, createdAt: entry.createdAt, status: entry.status, code: entry.code, ...entry.launch }));
      const requestedIndex = requestedDeliveryId ? mine.findIndex(item => item.deliveryId === requestedDeliveryId) : -1;
      if (requestedDeliveryId && requestedIndex < 0) throw new Error("记录格式无效");
      setLaunches(mine); setLaunchesOwner(scope);
      if (!mine.length) { clear(); return; }
      const previousDelivery = preserve ? previous.current.deliveryId : "";
      const previousIndex = mine.findIndex(item => item.deliveryId === previousDelivery);
      const activeIndex = mine.findIndex(item => item.sessionId && ["running", "queued"].includes(item.status));
      const index = previousIndex >= 0 ? previousIndex : requestedIndex >= 0 ? requestedIndex : Math.min(pick ?? Math.max(activeIndex, 0), mine.length - 1);
      setSelected(index);
      const sameDelivery = preserve && mine[index]!.deliveryId === previousDelivery;
      await loadDetail(sameDelivery ? { ...mine[index]!, sessionId: previous.current.sessionId, turnId: previous.current.turnId, runId: previous.current.runId } : mine[index]!, controller.signal, live, sameDelivery);
    } catch (requestError) {
      if (!live()) return;
      setLaunches(null); setLaunchesOwner("");
      setError(failure(requestError));
    }
  }, [apiKey, workspace, roomId, memberId, requestedDeliveryId, begin, loadDetail]);

  useEffect(() => {
    void load();
    return () => { active.current?.abort(); };
  }, [load, refresh]);

  useEffect(() => {
    if (!selectedPhase?.sessionId || !selectedPhase.turnId) return;
    const { controller, live } = begin();
    void loadDetail(current, controller.signal, live);
    return () => controller.abort();
  }, [phaseIdentity, loadDetail, begin]);

  // Poll only the selected live phase. Successful reads replace facts in place so
  // the existing question subtree, draft and focused control stay mounted.
  useEffect(() => {
    if (!pollingActive) return;
    const controller = new AbortController();
    const selectedSession = current.sessionId, selectedTurn = current.turnId;
    const expectedRun = current.runId ?? runId;
    const selectedIdentity = pollingIdentity, selectedEpoch = pollingEpoch;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const owns = () => !controller.signal.aborted && scopeRef.current === scope
      && pollingScope.current.identity === selectedIdentity && pollingScope.current.epoch === selectedEpoch;
    const schedule = () => { if (owns()) timer = setTimeout(() => { void poll(); }, 1500); };
    const isHidden = () => typeof document !== "undefined" && document.visibilityState === "hidden";
    async function poll() {
      if (!owns()) return;
      if (mutationBusy.current || isHidden()) { schedule(); return; }
      const readGeneration = generation.current;
      const live = () => owns() && generation.current === readGeneration && !mutationBusy.current;
      const base = `/v2/workspaces/${encodeURIComponent(workspace)}/sessions/${encodeURIComponent(selectedSession)}`;
      let stop = false;
      try {
        const turn = parseTurn(await request(`${base}/turns/${encodeURIComponent(selectedTurn)}`, apiKey, undefined, controller.signal));
        if (!live()) return;
        if (turn.sessionId !== selectedSession || turn.turnId !== selectedTurn
          || expectedRun && turn.runId !== expectedRun) throw new Error("记录格式无效");
        if (!turn.runId) return;
        const selectedRun = turn.runId;
        const [capabilityRaw, interactionRaw] = await Promise.all([
          request(`${base}/execution-environment?run_id=${encodeURIComponent(selectedRun)}`, apiKey, undefined, controller.signal),
          request(`${base}/interactions`, apiKey, undefined, controller.signal),
        ]);
        const capability = parseCapability(capabilityRaw), interaction = parseInteractionState(interactionRaw);
        if (!live()) return;
        if (capability.sessionId !== selectedSession || capability.runId !== selectedRun) throw new Error("记录格式无效");
        const after = parseTurn(await request(`${base}/turns/${encodeURIComponent(selectedTurn)}`, apiKey, undefined, controller.signal));
        if (!live()) return;
        if (after.sessionId !== selectedSession || after.turnId !== selectedTurn || after.runId !== selectedRun) throw new Error("记录格式无效");
        setRunId(selectedRun); setRunResolved(true); setRecord(capability); setError(null);
        setTurnStatus(after.status);
        if (after.transcript) setTurnTranscript(after.transcript);
        setInteractions({ ...interaction, pending: interaction.pending.filter(item => item.session_id === selectedSession && item.turn_id === selectedTurn && item.run_id === selectedRun) });
        setInteractionError(null);
        try {
          const { events: delta, truncated } = await fetchTurnEventsPageRange(apiKey, base, selectedTurn, lastEventSeq.current, controller.signal);
          if (live() && delta.length > 0) {
            const maxSeq = delta.reduce((acc, ev) => (typeof ev.seq === "number" && ev.seq > acc ? ev.seq : acc), lastEventSeq.current);
            lastEventSeq.current = maxSeq + 1;
            setTurnEvents(prev => mergeEventsBySeq(prev, delta));
            if (truncated) setTurnEventsTruncated(true);
          }
        } catch {
          /* 轮询期间事件拉取失败不打断状态与审批更新 */
        }
        stop = terminalStatuses.includes(after.status) && !["queued", "running", "awaiting"].includes(capability.runStatus ?? "")
          && capability.pending.length === 0 && interaction.pending.every(item => item.session_id !== selectedSession || item.turn_id !== selectedTurn || item.run_id !== selectedRun);
      } catch (requestError) {
        if (!live()) return;
        setRecord(null); setInteractions(null); setError(failure(requestError, true));
        const status = requestError instanceof Error && "status" in requestError ? requestError.status : null;
        stop = status === 401 || status === 403 || status === 404 || requestError instanceof Error && requestError.message === "记录格式无效";
      } finally { if (!stop) schedule(); }
    }
    schedule();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [apiKey, workspace, scope, pollingIdentity, pollingEpoch, pollingActive, current.runId, runId]);

  function sessionBase() {
    return `/v2/workspaces/${encodeURIComponent(workspace)}/sessions/${encodeURIComponent(current.sessionId)}`;
  }

  async function control(call: () => Promise<unknown>, marker: string) {
    if (busy || !phaseControls || !canWrite) return;
    setBusy(true); setActionError(null);
    try {
      await call();
      onChanged();
      await load(selected);
    } catch (requestError) {
      setActionError(`${marker}未完成：${failure(requestError).text}`);
    } finally {
      setBusy(false);
    }
  }

  async function stop() {
    if (!current.deliveryId || stopping || !canWrite || !phaseControls) return;
    setStopping(true); setStopError(null);
    try {
      await request(`/v2/workspaces/${encodeURIComponent(workspace)}/collaboration/conversations/${encodeURIComponent(roomId)}/deliveries/${encodeURIComponent(current.deliveryId)}/cancel`, apiKey, {});
      onChanged();
      await load(selected);
    } catch (requestError) {
      setStopError(failure(requestError).text);
    } finally {
      setStopping(false);
    }
  }

  async function replyApproval(item: CapabilityRecord["pending"][number], allow: boolean, scopeSession: boolean) {
    if (!phaseControls || !canApprove || !record || !current.turnId || !item.argumentsHash || !item.toolHash) return;
    const requestKey = crypto.randomUUID();
    await control(() => request(`${sessionBase()}/turns/${encodeURIComponent(current.turnId)}/approvals/${encodeURIComponent(item.requestId)}`, apiKey, {
      request_key: requestKey, call_id: item.callId,
      arguments_hash: item.argumentsHash ?? "", tool_hash: item.toolHash ?? "",
      allow, ...(allow && scopeSession ? { scope: "session" } : {}),
    }), "审批答复");
  }

  async function answerInteraction(item: InteractionRequest, body: Record<string, unknown>) {
    await control(() => request(`${sessionBase()}/interactions/${encodeURIComponent(item.id)}/answer`, apiKey, {
      request_key: crypto.randomUUID(), expected_revision: item.revision, ...body,
    }), "交互答复");
  }

  async function replyToQuestion(item: InteractionRequest, action: "answer" | "cancel", body: InteractionAnswerBody | InteractionCancelBody) {
    if (!phaseControls || !canWrite || item.session_id !== current.sessionId || item.turn_id !== current.turnId || item.run_id !== runId) return;
    await request(`${sessionBase()}/interactions/${encodeURIComponent(item.id)}/${action}`, apiKey, body);
    onChanged();
  }

  function select(index: number) {
    const launch = launches?.[index];
    if (!launch) return;
    setSelected(index); setPhasePick(null);
    const { controller, live } = begin();
    void loadDetail(launch, controller.signal, live);
  }

  const issue = record ? reasonLabel(record.bindingError ?? record.sourceError ?? record.environmentReason) : "";
  const environmentChanged = record?.bindingError === "environment_binding_changed" || workspaceState.review?.read_only_reason === "environment_binding_changed";
  const latestExecutionIndex = launches?.findIndex(item => !!item.sessionId) ?? -1;
  const rows: [string, string][] = record ? [
    ["会话 ID", record.sessionId],
    ["运行 ID", record.runId ?? "尚未运行"],
    ["关联项目", record.projectId ?? "未关联项目"],
    ["实际运行环境", record.environmentLabel],
    ["环境选择来源", record.environment && typeof record.environment.selection_source === "string"
      ? selectionSources[record.environment.selection_source] ?? "历史冻结" : "历史冻结"],
    ["环境绑定修订", record.environment && typeof record.environment.revision === "number" ? String(record.environment.revision) : "—"],
    ["配置模型", selectionText(record.configuredModel)],
    ["模型继承来源", modelSources[record.modelSource] ?? "—"],
    ["会话冻结模型", modelText(record.sessionModel)],
    ["运行实际冻结模型", modelText(record.runModel)],
    ["当前角色", record.configuredRoleName ?? "Code 会话"],
    ["冻结角色版本", record.roleVersion !== null ? "v" + record.roleVersion : "Code 会话"],
    ["环境支持工具", record.environmentTools.length + " 项"],
    ["运行角色上限", namesLine(record.roleCeiling)],
    ["来源工具上限", namesLine(record.sourceCeiling)],
    ["策略允许范围", record.eligible.length + " 项"],
    ["最近模型请求", record.lastRequestTools !== null ? record.lastRequestTools.length + " 个工具定义" : "尚无模型请求"],
    ["审批策略", policies[record.executionPolicy] ?? record.executionPolicy],
  ] : [];

  const statusTone = current.status === "running" || current.status === "queued" ? "is-info"
    : current.status === "waiting_input" || current.status === "waiting_child" || current.status === "waiting_resource" || current.status === "held" ? "is-warn"
      : current.status === "failed" ? "is-danger"
        : current.status === "completed" ? "is-ok" : "";

  const diffFileCount = workspaceState.artifact?.patch.changes.length ?? 0;
  const subagentCount = subagents?.length ?? 0;

  const effectiveRunId = record?.runId ?? runId ?? current.runId;
  const effectiveStatus = turnStatus || record?.runStatus || current.status;
  const timelineItems = useMemo(() => {
    if (!effectiveRunId) return [];
    const source: ExecutionPresentationSource = {
      run_id: effectiveRunId,
      status: mapTurnStatus(effectiveStatus),
      transcript: turnTranscript,
    };
    return projectTurn(source, turnEvents, []);
  }, [effectiveRunId, effectiveStatus, turnTranscript, turnEvents]);

  const groupedTimeline = useMemo(() => groupFileTools(timelineItems), [timelineItems]);
  const toolCallCount = useMemo(() => timelineItems.filter(item => item.type === "tool").length, [timelineItems]);
  const hasAssistantReply = useMemo(() => timelineItems.some(item => item.type === "assistant" && item.text.trim().length > 0), [timelineItems]);
  const isRunningStatus = ["queued", "running", "awaiting", "held", "waiting_input", "waiting_child", "waiting_resource"].includes(effectiveStatus);
  const triggerPreview = current.messageId ? messagePreviews?.[current.messageId] : undefined;
  const triggerTime = formatMessageTime(current.createdAt ?? triggerPreview?.createdAt ?? null);
  const displayRunNumber = launches ? launches.length - selected : 0;

  const timelineSummary = useMemo(() => {
    const parts: string[] = [];
    if (toolCallCount > 0) parts.push(`${toolCallCount} 次工具调用`);
    if (isRunningStatus) parts.push("进行中");
    else if (hasAssistantReply) parts.push("已回复");
    else if (current.status === "failed") parts.push("失败");
    else if (current.status === "cancelled") parts.push("已停止");
    return parts.join(" · ") || (turnEventsLoading ? "读取中" : "无工具调用");
  }, [toolCallCount, isRunningStatus, hasAssistantReply, current.status, turnEventsLoading]);

  const renderTimelineTool = useCallback((tool: ToolPresentation) => (
    <ToolCallCard
      key={tool.key}
      tool={tool.approval ? { ...tool, approval: undefined } : tool}
      canApprove={false}
      busy={false}
      pending={false}
      onInspect={() => undefined}
      onDecision={() => undefined}
    />
  ), []);

  function startResize(event: React.MouseEvent<HTMLDivElement>) {
    event.preventDefault();
    const startX = event.clientX;
    const startW = drawerWidth;
    const onMove = (e: MouseEvent) => {
      const next = Math.max(340, Math.min(720, startW + (startX - e.clientX)));
      setDrawerWidth(next);
    };
    const onUp = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  }

  return (
    <aside
      className="collab-right-drawer"
      style={{ width: drawerWidth }}
      role="complementary"
      aria-labelledby="collab-execution-title"
    >
      <div className="collab-drawer-resizer" onMouseDown={startResize} aria-hidden="true" />
      <header className="collab-drawer-head">
        <ParticipantAvatar id={memberId} name={memberName} kind="agent" avatarUrl={memberAvatar} size="xs" showKindBadge />
        <h2 id="collab-execution-title" className="collab-drawer-title">{memberName} · 执行与工作区</h2>
        {current.status && <span className={`collab-badge ${statusTone}`}>{statusLabels[current.status] ?? current.status}</span>}
        <Button variant="ghost" size="icon-sm" aria-label="关闭" onClick={onClose}>
          <X size={14} aria-hidden="true" />
        </Button>
      </header>

      <nav className="collab-drawer-tabs" role="tablist" aria-label="成员详情分页">
        <button type="button" role="tab" aria-selected={activeTab === "status"} className={`collab-drawer-tab${activeTab === "status" ? " is-active" : ""}`} onClick={() => setActiveTab("status")}>
          <span>状态</span>
        </button>
        <button type="button" role="tab" aria-selected={activeTab === "diff"} className={`collab-drawer-tab${activeTab === "diff" ? " is-active" : ""}`} onClick={() => setActiveTab("diff")}>
          <span>变更</span>
          {diffFileCount > 0 && <span className="collab-tab-count">{diffFileCount}</span>}
        </button>
        <button type="button" role="tab" aria-selected={activeTab === "subagents"} className={`collab-drawer-tab${activeTab === "subagents" ? " is-active" : ""}`} onClick={() => setActiveTab("subagents")}>
          <span>子代理</span>
          {subagentCount > 0 && <span className="collab-tab-count">{subagentCount}</span>}
        </button>
        <button type="button" role="tab" aria-selected={activeTab === "config"} className={`collab-drawer-tab${activeTab === "config" ? " is-active" : ""}`} onClick={() => setActiveTab("config")}>
          <span>配置</span>
        </button>
      </nav>

      <div className="collab-drawer-body">
        {error && <div className="collab-callout is-danger" role="alert"><AlertCircle aria-hidden="true" /><span>{error.text}{error.code && <code style={{ marginLeft: 8 }}>{error.code}</code>}</span></div>}
        {launches !== null && !launches.length && <div className="collab-empty-box" role="status"><Bot aria-hidden="true" /><span>该成员还没有已启动的执行记录。</span></div>}

        {launches !== null && launches.length > 1 && <div className="collab-field">
          <div className="collab-field-head">
            <label htmlFor="collab-execution-select">执行记录（共 {launches.length} 次）</label>
            {effectiveRunId && <code className="collab-exec-run-chip">{effectiveRunId.slice(0, 12)}</code>}
          </div>
          <div className="collab-select-wrap">
            <select id="collab-execution-select" value={selected} onChange={event => select(Number(event.target.value))}>
              {launches.map((item, index) => <option key={item.deliveryId} value={index}>
                {formatExecutionOptionLabel(item, index, launches.length, messagePreviews)}
              </option>)}
            </select>
            <ChevronDown aria-hidden="true" />
          </div>
        </div>}

        {current.deliveryId && !current.sessionId && <div className="collab-callout is-warn" role="status"><span>投递尚未启动{current.code ? `：${reasonLabel(current.code)}（${current.code}）` : "，尚未生成执行会话。"}</span></div>}
        {launches !== null && launches.length > 0 && current.sessionId && runResolved && !runId && !error
          ? <div className="collab-callout" role="status"><span>投递已启动，运行尚未开始；开始后此处显示配置记录。</span></div>
          : null}
        {launches === null && !error && <p className="collab-hint" role="status">正在读取执行记录…</p>}
        {historicalPhase && <div className="collab-callout is-warn" role="status"><AlertCircle aria-hidden="true" /><span>正在查看历史阶段，只读。</span></div>}

        {/* Tab 1: 状态（触发摘要、审批、提问、执行过程时间线、预览） */}
        <div className="collab-drawer-pane" hidden={activeTab !== "status"}>
          {triggerPreview?.text && (
            <div className="collab-trigger-bar" data-execution-trigger>
              <span className="collab-trigger-tag">触发</span>
              <div className="collab-trigger-body">
                <div className="collab-trigger-text">{triggerPreview.text}</div>
                <div className="collab-trigger-meta">
                  {displayRunNumber > 0 && <span>#{displayRunNumber}</span>}
                  {triggerTime && <span>{triggerTime}</span>}
                  {effectiveRunId && <span>{effectiveRunId.slice(0, 12)}</span>}
                </div>
              </div>
            </div>
          )}

          {record && record.sessionId === current.sessionId && (!current.runId || record.runId === current.runId) && <>
            {issue && <div className={`collab-callout ${environmentChanged ? "is-warn" : "is-danger"}`} role={environmentChanged ? "status" : "alert"}><AlertCircle aria-hidden="true" /><span>{issue}</span>{environmentChanged && latestExecutionIndex >= 0 && launches?.[latestExecutionIndex]?.deliveryId !== current.deliveryId && <Button variant="outline" size="sm" onClick={() => select(latestExecutionIndex)}>查看最新执行</Button>}</div>}
            {actionError && <div className="collab-callout is-danger" role="alert"><AlertCircle aria-hidden="true" /><span>{actionError}</span></div>}

            {record.pending.length > 0 && <section className="collab-exec-urgent">
              <div className="collab-exec-urgent-head">
                <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}><ShieldAlert size={14} aria-hidden="true" />等待审批</span>
                <span className="collab-badge is-warn">{record.pending.length} 项待处理</span>
              </div>
              <div className="collab-exec-urgent-body">
                {record.pending.map(item => <div key={item.requestId} className="collab-card">
                  <div className="collab-card-head">
                    <h4><code>{item.name}</code></h4>
                  </div>
                  <div className="collab-card-body">
                    <pre className="collab-code-pre">{JSON.stringify(item.arguments, null, 2)}</pre>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                      <Button variant="default" size="sm" disabled={busy || !phaseControls || !canWrite || !canApprove || !item.argumentsHash || !item.toolHash} onClick={() => void replyApproval(item, true, false)}>允许一次</Button>
                      <Button variant="outline" size="sm" disabled={busy || !phaseControls || !canWrite || !canApprove || !item.argumentsHash || !item.toolHash} onClick={() => void replyApproval(item, true, true)}>允许本会话</Button>
                      <Button variant="outline" size="sm" disabled={busy || !phaseControls || !canWrite || !canApprove || !item.argumentsHash || !item.toolHash} onClick={() => void replyApproval(item, false, false)}>拒绝</Button>
                    </div>
                  </div>
                </div>)}
              </div>
            </section>}

            {(interactionError || (interactions && interactions.pending.length > 0)) && (
              <Section title="等待回答" icon={<AlertCircle aria-hidden="true" />} badge={interactions?.pending.length ? <span className="collab-badge is-warn">{interactions.pending.length} 项</span> : undefined}>
                {interactionError && <p className="collab-callout is-danger" role="alert">{interactionError}</p>}
                {interactions?.pending.map(item => item.kind === "user_input" ? <UserQuestion key={item.id} request={item} disabled={busy || !canWrite || !phaseControls}
                  onAnswer={(request, body) => replyToQuestion(request, "answer", body)}
                  onCancel={(request, body) => replyToQuestion(request, "cancel", body)}/>
                  : <div key={item.id} className="collab-card">
                    <div className="collab-card-head"><h4>计划确认</h4></div>
                    <div className="collab-card-body">
                      <pre className="collab-code-pre">{item.payload.plan}</pre>
                      <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                        <Button variant="default" size="sm" disabled={busy || !canWrite || !phaseControls} onClick={() => void answerInteraction(item, { answers: [], confirmed: true })}>确认执行</Button>
                        <Button variant="outline" size="sm" disabled={busy || !canWrite || !phaseControls} onClick={() => void answerInteraction(item, { answers: [], confirmed: false })}>保持计划</Button>
                      </div>
                    </div>
                  </div>)}
              </Section>
            )}

            <Section title="执行过程" icon={<Activity aria-hidden="true" />} badge={<span className="collab-badge is-plain">{timelineSummary}</span>}>
              <div className="collab-exec-timeline workbench-shell" data-execution-timeline>
                {groupedTimeline.map(item => item.type === "assistant" ? (
                  <div key={item.key} className="collab-exec-reply">
                    <MessageMarkdown text={item.text} onCopy={copyFeedback.copy} />
                  </div>
                ) : item.type === "file-group" ? (
                  <FileToolGroupCard key={item.key} group={item} renderTool={renderTimelineTool} />
                ) : (
                  renderTimelineTool(item)
                ))}
                {turnEventsLoading && !groupedTimeline.length && (
                  <p className="collab-hint" role="status">正在读取执行过程…</p>
                )}
                {!turnEventsLoading && !groupedTimeline.length && (
                  isRunningStatus ? (
                    <p className="collab-hint" role="status">正在等待模型生成工具调用或回复…</p>
                  ) : (
                    <p className="collab-hint">此执行没有可展示的工具调用或回复记录。</p>
                  )
                )}
                {turnEventsTruncated && (
                  <p className="collab-hint">执行事件较多，仅展示前 1,280 条；可在左下角「查看 Trace」查看完整记录。</p>
                )}
              </div>
              <CopyFeedback {...copyFeedback} />
            </Section>

            {record.environment?.kind === "development" && record.projectId && runId && <Section title="项目预览">
              <ExecutionPreviews key={`${scope}:${current.deliveryId}:${runId}`} apiKey={apiKey} workspace={workspace} roomId={roomId} memberId={memberId} deliveryId={current.deliveryId} runId={runId} refresh={refresh}/>
            </Section>}
          </>}
        </div>

        {/* Tab 2: 变更（内嵌语法着色 Diff + 合并/放弃） */}
        <div className="collab-drawer-pane" hidden={activeTab !== "diff"}>
          <PeerWorkspaceReview
            key={`${scope}:${launch.deliveryId}:diff`}
            state={workspaceState}
            section="diff"
            canWrite={canWrite && !historicalPhase}
            canApprove={canApprove && !historicalPhase}
          />
        </div>

        {/* Tab 3: 子代理 */}
        <div className="collab-drawer-pane" hidden={activeTab !== "subagents"}>
          {record && record.sessionId === current.sessionId && (!current.runId || record.runId === current.runId) && (
            <Section title="子代理" icon={<Bot aria-hidden="true" />} badge={subagents !== null ? <span className="collab-badge is-plain">{subagents.length} 项</span> : undefined}>
              {subagentError && <p className="collab-callout is-danger" role="alert">{subagentError}</p>}
              {subagents !== null && subagents.length > 0 && <div className="collab-list">
                {subagents.map(member => <div key={member.agent_id} className="collab-list-row">
                  <ParticipantAvatar id={member.agent_id} name={member.profile} kind="agent" size="xs" />
                  <div className="collab-list-row-main">
                    <div className="collab-list-row-title">
                      <strong>{member.profile}</strong>
                      <code style={{ fontSize: 11, color: "var(--muted-foreground)" }}>{member.path}</code>
                    </div>
                  </div>
                  <span className={`collab-badge ${member.status === "closed" ? "" : member.scope.capabilities.write ? "is-info" : "is-ok"}`}>
                    {member.status === "closed" ? "已关闭" : member.scope.capabilities.write ? "当前执行" : "只读"}
                  </span>
                  <Button variant="outline" size="sm" onClick={() => setChild({ identity: `${scope}:${current.sessionId}:${current.turnId}`, agentId: member.agent_id, title: member.profile })}>查看</Button>
                </div>)}
              </div>}
              {subagents !== null && !subagents.length && <p className="collab-hint">这次执行没有后台子代理。</p>}
              {subagentsTruncated && <p className="collab-hint">子代理较多，仅显示前 50 个。</p>}
              {subagents === null && !subagentError && <p className="collab-hint">正在读取子代理列表…</p>}
            </Section>
          )}
        </div>

        {/* Tab 4: 配置（三态工作模式 + working_tree + 工具/上下文/提示词） */}
        <div className="collab-drawer-pane" hidden={activeTab !== "config"}>
          <PeerWorkspaceReview
            key={`${scope}:${launch.deliveryId}:config`}
            state={workspaceState}
            section="config"
            canWrite={canWrite && !historicalPhase}
            canApprove={canApprove && !historicalPhase}
            onInspectPhase={phase => { if (phase.turn_id) setPhasePick({ deliveryId: launch.deliveryId, sessionId: phase.session_id, turnId: phase.turn_id, runId: phase.run_id, status: phase.status, isCurrent: phase.is_current }); }}
          />

          {record && record.sessionId === current.sessionId && (!current.runId || record.runId === current.runId) && <>
            <details className="collab-meta-fold">
              <summary className="collab-meta-fold-head">
                <span className="collab-meta-fold-title"><Cpu size={14} aria-hidden="true" />运行配置与环境</span>
                <span className="collab-badge is-plain">{record.environmentLabel}</span>
              </summary>
              <div className="collab-meta-fold-body">
                <Facts rows={rows}/>
              </div>
            </details>

            {record.rolePrompt && <Section title="冻结角色提示词" icon={<Bot aria-hidden="true" />}>
              <pre className="collab-code-pre" style={{ fontFamily: "var(--krim-font-sans)" }}>{record.rolePrompt}</pre>
            </Section>}

            <Section title="会话上下文" icon={<Layers aria-hidden="true" />}>
              {record.contextPolicy ? <>
                <div className="collab-exec-stat-grid">
                  <div className="collab-exec-stat"><span>上下文上限</span><strong>{count(record.contextPolicy.max_tokens)} tokens</strong></div>
                  <div className="collab-exec-stat"><span>压缩触发</span><strong>{count(record.contextPolicy.compaction_trigger_tokens)} tokens</strong></div>
                  <div className="collab-exec-stat"><span>保留输出</span><strong>{count(record.contextPolicy.reserved_output_tokens)} tokens</strong></div>
                </div>
                <Facts rows={[
                  ["字节 / 消息上限", count(record.contextPolicy.max_bytes) + " / " + count(record.contextPolicy.max_messages)],
                  ["计数器", typeof record.contextPolicy.counter_version === "string" ? record.contextPolicy.counter_version : "—"],
                ]}/>
              </> : <p className="collab-hint">尚无会话上下文配置记录。</p>}
            </Section>

            <Section title="工具与授权范围" icon={<Wrench aria-hidden="true" />} badge={<span className="collab-badge is-plain">{record.eligible.length} / {record.tools.length} 可用</span>}>
              <div className="collab-field">
                <span className="collab-hint">环境工具集合</span>
                {record.environmentTools.length ? <p style={{ margin: 0, fontSize: 12, overflowWrap: "anywhere" }}>{record.environmentTools.join("、")}</p>
                  : <p className="collab-hint">无项目工具</p>}
              </div>
              <div className="collab-field">
                <span className="collab-hint">最近一次实际模型工具</span>
                {record.lastRequestTools !== null && record.lastRequestTools.length
                  ? <p style={{ margin: 0, fontSize: 12, overflowWrap: "anywhere" }}>{record.lastRequestTools.join("、")}</p>
                  : <p className="collab-hint">尚未向模型发送请求</p>}
              </div>
              <div className="collab-field">
                <span className="collab-hint">授权范围与执行前提</span>
                <ul className="collab-tool-auth-list">
                  {record.tools.map(row => <li key={row.name} className="collab-tool-auth-row">
                    <code>{row.name}</code>
                    <span>{row.unavailableReason
                      ? reasonLabel(row.unavailableReason)
                      : row.approval === "policy_evaluated_at_call" ? "按会话策略与具体参数审批" : "授权范围内，执行前复核"}</span>
                  </li>)}
                </ul>
              </div>
            </Section>
          </>}
        </div>

        {stopError && <div className="collab-callout is-danger" role="alert"><AlertCircle aria-hidden="true" /><span>{stopError}</span></div>}
      </div>

      <footer className="collab-drawer-footer">
        <div className="collab-footer-start">
          {record && onTrace && <Button variant="outline" size="sm" onClick={() => onTrace(current.sessionId, current.turnId)}>查看 Trace</Button>}
        </div>
        <Button variant="outline" size="sm" disabled={!canWrite || !phaseControls || stopping || !current.deliveryId
          || terminalStatuses.includes(current.status)}
          onClick={() => void stop()}>{stopping ? "停止中…" : "停止执行"}</Button>
        <Button variant="ghost" size="sm" onClick={onClose}>关闭</Button>
      </footer>

      {child?.identity === `${scope}:${current.sessionId}:${current.turnId}` && <ScopedSubagentDialog apiKey={apiKey} target={{ workspace, sessionId: current.sessionId, agentId: child.agentId, rootTurnId: current.turnId, identityKey: `${scope}:${current.sessionId}:${current.turnId}`, ...(childPrincipal ? { principal: childPrincipal } : {}) }} title={child.title} canWrite={canWrite && phaseControls} canApprove={canApprove && phaseControls} onClose={() => setChild(null)}/>}
    </aside>
  );
}
