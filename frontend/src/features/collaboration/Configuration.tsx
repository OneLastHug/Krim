/**
 * 正式协作配置弹窗（S7b）：角色、会话创建与邀请、项目执行环境、消息渠道。
 *
 * 所有显示项都来自已有协作、执行环境与渠道接口；读取不到的记录不在此推断。
 * 组件挂载即打开；卸载时中止读取，未完成的写入响应也会被丢弃。
 */
import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  AlertCircle,
  Bot,
  ChevronDown,
  Cpu,
  FolderKanban,
  Globe,
  Info,
  MessageSquare,
  Plus,
  Search,
  Settings2,
  ShieldCheck,
  Sparkles,
  Terminal,
  UserPlus,
  Users,
  Wrench,
} from "lucide-react";

import { object, request, RequestError } from "../../api";
import { Button } from "../../components/ui/button";
import { DependencySettingsPanel } from "../../components/DependencySettingsPanel";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "../../components/ui/dialog";
import { Input } from "../../components/ui/input";
import { Label } from "../../components/ui/label";
import { Textarea } from "../../components/ui/textarea";
import { useModelGateways } from "../../hooks/use-model-gateways";
import { chatReason } from "../../lib/copy";
import { parseProjectsPage, type SandboxProject } from "../../lib/development-contracts";
import {
  modelKey,
  parseGatewayDocument,
  parseWireSelection,
  toWireSelection,
  type GatewayDocument,
  type WireSelection,
} from "../../lib/model-gateways";
import { defaultFormalTarget } from "../../lib/run-requests";
import { parseActor } from "../../lib/session-contracts";
import {
  participantProfileKey,
  platformMeta,
  roomPath,
  workspacePath,
  type ParticipantProfile,
  type SubagentProfileInfo,
} from "./contracts";
import { AGENT_AVATAR_PRESETS, ParticipantAvatar } from "./ParticipantAvatar";
import "./collaboration.css";

export type CollaborationConfigurationMode = "create" | "invite" | "roles" | "project" | "channels";

export interface CollaborationConfigurationProps {
  apiKey: string;
  workspace: string;
  roomId: string;
  canWrite: boolean;
  mode: CollaborationConfigurationMode;
  onClose: () => void;
  onChanged: (roomId?: string) => void;
}

const pageLimit = 200;

const text = (value: unknown): value is string => typeof value === "string";
const integer = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value);

function fail(): never {
  throw new Error("响应结构无效");
}

// ---------------------------------------------------------------------------
// 后端记录解析：只接受接口实际返回的字段，不接受客户端推断出的状态。
// ---------------------------------------------------------------------------

type AgentStatus = "active" | "paused" | "archived";

interface AgentRecord {
  agentId: string;
  version: number;
  name: string;
  rolePrompt: string;
  avatarUrl: string | null;
  modelSelection: WireSelection | null;
  tools: string[] | null;
  mayDelegate: boolean;
  status: AgentStatus;
}

function parseAgent(raw: unknown): AgentRecord {
  const view = object(raw), configuration = object(view.configuration), agent = object(configuration.agent);
  const status = view.status, tools = configuration.tools;
  if (
    !text(agent.agent_id) || !agent.agent_id
    || !integer(agent.version) || agent.version < 1
    || !text(configuration.name) || !text(configuration.role_prompt)
    || typeof configuration.may_delegate !== "boolean"
    || (status !== "active" && status !== "paused" && status !== "archived")
    || (tools !== null && (!Array.isArray(tools) || !tools.every(text)))
  ) fail();
  return {
    agentId: agent.agent_id,
    version: agent.version,
    name: configuration.name,
    rolePrompt: configuration.role_prompt,
    avatarUrl: text(configuration.avatar_url) ? configuration.avatar_url : null,
    modelSelection: parseWireSelection(configuration.model_selection),
    tools: tools === null ? null : (tools as string[]),
    mayDelegate: configuration.may_delegate,
    status,
  };
}

function parseAgents(raw: unknown): AgentRecord[] {
  if (!Array.isArray(raw)) fail();
  return raw.map(parseAgent);
}

async function loadAgents(apiKey: string, workspace: string, signal: AbortSignal): Promise<AgentRecord[]> {
  const result: AgentRecord[] = [];
  let cursor = "";
  for (;;) {
    if (signal.aborted) throw new DOMException("Request aborted", "AbortError");
    const suffix = cursor ? `&after_id=${encodeURIComponent(cursor)}` : "";
    const page = parseAgents(await request(`${workspacePath(workspace)}/agents?limit=${pageLimit}${suffix}`, apiKey, undefined, signal));
    result.push(...page);
    if (page.length < pageLimit) return result;
    const next = page[page.length - 1]!.agentId;
    if (!next || next === cursor) throw new Error("角色列表分页无效");
    cursor = next;
  }
}

type ConversationKind = "group" | "direct";

interface ConversationRecord {
  id: string;
  kind: ConversationKind;
  title: string;
  revision: number;
  projectId: string | null;
}

function parseConversation(raw: unknown): ConversationRecord {
  const value = object(raw);
  const kind = value.kind, project = value.project_id;
  if (
    !text(value.id) || !value.id
    || (kind !== "group" && kind !== "direct")
    || !text(value.title)
    || !integer(value.revision) || value.revision < 1
    || !(project === null || text(project))
  ) fail();
  return { id: value.id, kind, title: value.title, revision: value.revision, projectId: project };
}

interface MemberRecord {
  kind: string;
  id: string;
  installationId: string | null;
  displayName: string | null;
  avatarUrl: string | null;
  platform: string | null;
  status: string;
  role: string;
}

function parseMember(raw: unknown): MemberRecord {
  const value = object(raw), participant = object(value.participant);
  if (
    !text(participant.kind) || !text(participant.id) || !participant.id
    || !["active", "paused", "left"].includes(String(value.status))
    || !["manager", "member"].includes(String(value.role))
  ) fail();
  return {
    kind: participant.kind,
    id: participant.id,
    installationId: text(participant.installation_id) ? participant.installation_id : null,
    displayName: text(participant.display_name) ? participant.display_name : null,
    avatarUrl: text(participant.avatar_url) ? participant.avatar_url : null,
    platform: text(participant.platform) ? participant.platform : null,
    status: String(value.status),
    role: String(value.role),
  };
}

function parseMembers(raw: unknown): MemberRecord[] {
  if (!Array.isArray(raw)) fail();
  return raw.map(parseMember);
}

interface InstallationRecordView {
  id: string;
  revision: number;
  provider: string;
  tenantId: string;
  accountId: string;
  active: boolean;
  features: [string, string][];
}

function parseInstallation(raw: unknown): InstallationRecordView {
  const record = object(raw), installation = object(record.installation);
  const capabilities = object(record.capabilities), rawFeatures = object(capabilities.features);
  if (
    !text(installation.id) || !installation.id
    || !text(installation.provider)
    || !text(installation.tenant_id)
    || !text(installation.account_id)
    || !integer(installation.revision) || installation.revision < 1
    || typeof record.active !== "boolean"
  ) fail();
  const features: [string, string][] = [];
  for (const [feature, state] of Object.entries(rawFeatures)) {
    if (text(state)) features.push([feature, state]);
  }
  return {
    id: installation.id,
    revision: installation.revision,
    provider: installation.provider,
    tenantId: installation.tenant_id,
    accountId: installation.account_id,
    active: record.active,
    features,
  };
}

function parseInstallations(raw: unknown): InstallationRecordView[] {
  const value = object(raw);
  if (!Array.isArray(value.items)) fail();
  return value.items.map(parseInstallation);
}

interface EndpointBindingView {
  id: string;
  installationId: string;
  roomId: string;
  threadId: string | null;
  kind: "group" | "direct";
  conversationId: string;
  topicId: string | null;
  revision: number;
  inbound: boolean;
  outbound: boolean;
  active: boolean;
}

function parseBindings(raw: unknown): EndpointBindingView[] {
  if (!raw || typeof raw !== "object") return [];
  const items = (raw as { items?: unknown }).items;
  if (!Array.isArray(items)) return [];
  const result: EndpointBindingView[] = [];
  for (const entry of items) {
    if (!entry || typeof entry !== "object") continue;
    const item = entry as Record<string, unknown>;
    const ep = item.endpoint && typeof item.endpoint === "object" ? (item.endpoint as Record<string, unknown>) : null;
    if (!ep || !text(item.id) || !text(ep.installation_id) || !text(ep.room_id) || !text(item.conversation_id) || !integer(item.revision)) continue;
    result.push({
      id: item.id,
      installationId: ep.installation_id,
      roomId: ep.room_id,
      threadId: text(ep.thread_id) ? ep.thread_id : null,
      kind: ep.kind === "direct" ? "direct" : "group",
      conversationId: item.conversation_id,
      topicId: text(item.topic_id) ? item.topic_id : null,
      revision: item.revision,
      inbound: Boolean(item.inbound),
      outbound: Boolean(item.outbound),
      active: Boolean(item.active),
    });
  }
  return result;
}

function parseProfilesMap(raw: unknown): Map<string, ParticipantProfile> {
  const map = new Map<string, ParticipantProfile>();
  if (!raw || typeof raw !== "object") return map;
  const items = (raw as { items?: unknown }).items;
  if (!Array.isArray(items)) return map;
  for (const item of items as ParticipantProfile[]) {
    if (item?.participant?.kind && item.participant.id) {
      map.set(participantProfileKey(item.participant), item);
    }
  }
  return map;
}

type EnvironmentMode = "auto" | "sandbox" | "development";

interface EnvironmentPreference {
  projectId: string;
  mode: EnvironmentMode;
  revision: number;
  resolved: Record<string, unknown> | null;
  unavailableReason: string | null;
}

function parseEnvironment(raw: unknown): EnvironmentPreference {
  const value = object(raw);
  const mode = value.mode, resolved = value.resolved, unavailable = value.unavailable_reason;
  if (
    !text(value.project_id) || !value.project_id
    || (mode !== "auto" && mode !== "sandbox" && mode !== "development")
    || !integer(value.revision) || value.revision < 0
    || !(resolved === null || resolved === undefined || (typeof resolved === "object" && !Array.isArray(resolved)))
    || !(unavailable === null || unavailable === undefined || text(unavailable))
  ) fail();
  return {
    projectId: value.project_id,
    mode,
    revision: value.revision,
    resolved: resolved ? (resolved as Record<string, unknown>) : null,
    unavailableReason: unavailable ?? null,
  };
}

interface ToolGroup {
  label: string;
  names: string[];
}

const toolGroupLabels: Record<string, string> = {
  "session/1": "会话通用",
  "development/1": "开发工作区",
  "sandbox/1": "脚本沙箱",
  "workspace/1": "工作区",
};

async function loadToolCatalog(apiKey: string, signal: AbortSignal): Promise<ToolGroup[]> {
  const actor = parseActor(await request("/v2/me", apiKey, undefined, signal));
  const target = defaultFormalTarget(actor.target_keys);
  if (!target) throw new Error("当前身份没有可读取的工具目标。");
  const raw = await request(`/v2/targets/${encodeURIComponent(target)}/tools`, apiKey, undefined, signal);
  if (!Array.isArray(raw)) throw new Error("工具目录无效。");
  const groups = new Map<string, string[]>();
  for (const item of raw) {
    const value = object(item);
    if (!text(value.name) || !value.name) throw new Error("工具目录无效。");
    const policy = text(value.policy_version) ? value.policy_version : "";
    const label = toolGroupLabels[policy] ?? "其他工具";
    const names = groups.get(label);
    if (names) names.push(value.name);
    else groups.set(label, [value.name]);
  }
  return [...groups].map(([label, names]) => ({ label, names: [...new Set(names)] }));
}

const reasonLabels: Record<string, string> = {
  environment_not_configured: "环境未配置",
  environment_not_prepared: "项目环境尚未准备",
  environment_not_ready: "环境当前不可执行",
  environment_project_not_ready: "项目尚未就绪",
  project_not_associated: "会话未关联项目",
  provider_not_configured: "模型网关未配置",
  source_not_authorized: "来源未授权",
  permission_denied: "当前身份无权执行此操作",
  revision_conflict: "记录已被更新，请重新读取后再试",
  key_conflict: "原请求内容冲突，请查找原请求",
  workspace_busy: "群聊仍有待处理或运行中的任务，请结束任务后再切换项目",
  invalid_input: "输入不符合接口要求",
  not_found: "未找到记录",
};

function reasonOf(error: unknown): string {
  if (error instanceof RequestError) return reasonLabels[error.code] ?? chatReason(error);
  return error instanceof Error && error.message ? error.message : chatReason(error);
}

const agentStatusLabels: Record<AgentStatus, string> = { active: "可用", paused: "已暂停", archived: "已归档" };
const agentStatusTone: Record<AgentStatus, string> = { active: "is-ok", paused: "is-warn", archived: "" };
const environmentModeLabels: Record<EnvironmentMode, string> = {
  auto: "自动（按项目准备情况）",
  sandbox: "脚本沙箱",
  development: "开发工作区",
};
const environmentKindLabels: Record<string, string> = {
  none: "无项目上下文",
  sandbox: "脚本沙箱",
  development: "开发工作区",
};
const environmentSourceLabels: Record<string, string> = {
  session: "会话明确选择",
  project: "项目默认",
  host: "宿主默认",
};
const channelFeatureLabels: Record<string, string> = {
  group: "群聊", direct: "私聊", topics: "话题",
  receive_unmentioned: "接收未提及消息", receive_bot_mentions: "接收提及机器人",
  receive_other_bots: "接收其他机器人", history: "历史记录",
  edits: "编辑", deletions: "删除", attachments: "附件",
  send: "发送", edit_sent: "编辑已发送", delete_sent: "删除已发送",
  proactive_send: "主动发送", query_send: "查询回执", idempotent_send: "幂等发送",
  create_group: "建群", invite: "邀请",
};
const inboundFeatures = new Set([
  "group", "direct", "topics", "receive_unmentioned", "receive_bot_mentions",
  "receive_other_bots", "history", "edits", "deletions", "attachments",
]);
const capabilityStateLabels: Record<string, string> = {
  supported: "支持", unsupported: "不支持", permission_required: "需授权", unknown: "未知",
};

interface RoleDraft {
  mode: "create" | "edit";
  agentId: string;
  name: string;
  prompt: string;
  avatarUrl: string | null;
  modelId: string | null;
  levelId: string | null;
  inheritTools: boolean;
  tools: string[];
  mayDelegate: boolean;
  status: AgentStatus;
  original: AgentRecord | null;
}

const ROLE_TEMPLATES = [
  {
    id: "tpl-architect",
    name: "架构师",
    subtitle: "只读 · 方案审阅",
    rolePrompt: "你是资深架构师，负责阅读代码、梳理模块边界与接口设计、审查实现方案并给出简洁明确的建议，不直接修改文件。",
    tools: ["read", "list", "find", "search", "collab_read", "collab_send", "collab_status"] as string[] | null,
  },
  {
    id: "tpl-engineer",
    name: "工程师",
    subtitle: "可写 · 后端实现",
    rolePrompt: "你是资深后端工程师，负责高质量实现功能、编写测试并验证通过；遇到关键接口变更时在群内同步相关成员。",
    tools: null as string[] | null,
  },
  {
    id: "tpl-frontend",
    name: "前端",
    subtitle: "可写 · UI 交互",
    rolePrompt: "你是资深前端工程师，负责组件实现、交互细节、样式一致性与前端测试验证。",
    tools: null as string[] | null,
  },
  {
    id: "tpl-auditor",
    name: "审计员",
    subtitle: "只读 · 安全复查",
    rolePrompt: "你是安全与代码质量审计员，负责排查权限边界、竞态条件、资源泄漏与回归风险，输出精确行号和修复建议。",
    tools: ["read", "list", "find", "search", "collab_read", "collab_send", "collab_status"] as string[] | null,
  },
  {
    id: "tpl-researcher",
    name: "研究员",
    subtitle: "只读 · 资料调研",
    rolePrompt: "你是技术研究员，负责快速检索代码库与方案对比，提炼结构化结论供团队决策。",
    tools: ["read", "list", "find", "search", "collab_read", "collab_send", "collab_status"] as string[] | null,
  },
  {
    id: "tpl-ops",
    name: "运维",
    subtitle: "可写 · 脚本部署",
    rolePrompt: "你是运维与发布工程师，负责构建脚本、部署检查、环境诊断与回归验证。",
    tools: null as string[] | null,
  },
] as const;

type Screen = "main" | "role";
type RoleTab = "basic" | "model" | "tools";

export default function CollaborationConfiguration({
  apiKey, workspace, roomId, canWrite, mode, onClose, onChanged,
}: CollaborationConfigurationProps) {
  const scope = JSON.stringify([apiKey, workspace, roomId, mode]);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const live = useRef(true);
  const epoch = useRef(0);
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; epoch.current += 1; };
  }, []);
  const mounted = () => live.current && scopeRef.current === scope;

  const [agents, setAgents] = useState<AgentRecord[]>([]);
  const [projects, setProjects] = useState<SandboxProject[]>([]);
  const [projectsUnavailable, setProjectsUnavailable] = useState(false);
  const [conversation, setConversation] = useState<ConversationRecord | null>(null);
  const [members, setMembers] = useState<MemberRecord[]>([]);
  const [memberProfiles, setMemberProfiles] = useState<Map<string, ParticipantProfile>>(new Map());
  const [installations, setInstallations] = useState<InstallationRecordView[]>([]);
  const [bindings, setBindings] = useState<EndpointBindingView[]>([]);
  const [environment, setEnvironment] = useState<EnvironmentPreference | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [reload, setReload] = useState(0);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const [pickedTemplates, setPickedTemplates] = useState<Set<string>>(() => new Set());
  const [shareHistory, setShareHistory] = useState(true);

  // Roles directory filter
  const [roleQuery, setRoleQuery] = useState("");
  const [roleFilter, setRoleFilter] = useState<"all" | AgentStatus>("all");
  const [roleTab, setRoleTab] = useState<RoleTab>("basic");
  const [toolQuery, setToolQuery] = useState("");

  useEffect(() => {
    const ticket = ++epoch.current;
    const controller = new AbortController();
    const current = () => live.current && ticket === epoch.current && scopeRef.current === scope;
    const get = (path: string) => request(path, apiKey, undefined, controller.signal);
    setLoading(true);
    setLoadError("");
    setActionError("");
    setAgents([]);
    setProjects([]);
    setProjectsUnavailable(false);
    setConversation(null);
    setMembers([]);
    setMemberProfiles(new Map());
    setInstallations([]);
    setBindings([]);
    setEnvironment(null);
    void (async () => {
      try {
        if (mode === "create") {
          const [agentList, projectList] = await Promise.all([
            loadAgents(apiKey, workspace, controller.signal),
            get("/v2/me/sandbox/projects?offset=0&limit=100")
              .then(raw => parseProjectsPage(raw).items.filter(project => project.workspace_id === workspace))
              .catch(error => {
                if (error instanceof RequestError && error.code === "sandbox_management_unavailable") return null;
                throw error;
              }),
          ]);
          if (!current()) return;
          setAgents(agentList);
          setProjects(projectList ?? []);
          setProjectsUnavailable(projectList === null);
        } else if (mode === "invite") {
          const [agentList, roomRaw, memberRaw, profileRaw] = await Promise.all([
            loadAgents(apiKey, workspace, controller.signal),
            get(roomPath(workspace, roomId)),
            get(`${roomPath(workspace, roomId)}/members`),
            get(`${roomPath(workspace, roomId)}/profiles`).catch(() => null),
          ]);
          if (!current()) return;
          setAgents(agentList);
          setConversation(parseConversation(roomRaw));
          setMembers(parseMembers(memberRaw));
          setMemberProfiles(parseProfilesMap(profileRaw));
        } else if (mode === "roles") {
          const agentList = await loadAgents(apiKey, workspace, controller.signal);
          if (!current()) return;
          setAgents(agentList);
        } else if (mode === "project") {
          const [roomRaw, projectPage] = await Promise.all([
            get(roomPath(workspace, roomId)),
            get("/v2/me/sandbox/projects?offset=0&limit=100").catch(error => {
              if (error instanceof RequestError && error.code === "sandbox_management_unavailable") return null;
              throw error;
            }),
          ]);
          const room = parseConversation(roomRaw);
          if (!current()) return;
          setConversation(room);
          setProjectId(room.projectId ?? "");
          setProjectsUnavailable(projectPage === null);
          setProjects(projectPage ? parseProjectsPage(projectPage).items.filter(project => project.workspace_id === workspace) : []);
          if (room.projectId) {
            const base = `/v2/workspaces/${encodeURIComponent(workspace)}/projects/${encodeURIComponent(room.projectId)}`;
            const environmentRaw = await get(`${base}/execution-environment`);
            if (!current()) return;
            setEnvironment(parseEnvironment(environmentRaw));
          }
        } else {
          const [raw, bindingsRaw] = await Promise.all([
            get(`/v3/channels/installations?workspace_id=${encodeURIComponent(workspace)}`),
            get(`/v3/channels/bindings?workspace_id=${encodeURIComponent(workspace)}`).catch(() => null),
          ]);
          if (!current()) return;
          setInstallations(parseInstallations(raw));
          setBindings(parseBindings(bindingsRaw));
        }
        if (current()) setLoading(false);
      } catch (error) {
        if (current()) {
          setLoadError(reasonOf(error));
          setLoading(false);
        }
      }
    })();
    return () => controller.abort();
  }, [apiKey, workspace, roomId, mode, scope, reload]);

  const gateway = useModelGateways();
  const [ownGateway, setOwnGateway] = useState<GatewayDocument | null>(null);
  const [ownGatewayError, setOwnGatewayError] = useState("");
  useEffect(() => {
    if (gateway) return;
    const controller = new AbortController();
    let alive = true;
    void request("/v2/me/model-gateways", apiKey, undefined, controller.signal)
      .then(raw => { if (alive) setOwnGateway(parseGatewayDocument(raw)); })
      .catch(error => { if (alive) setOwnGatewayError(reasonOf(error)); });
    return () => { alive = false; controller.abort(); };
  }, [gateway, apiKey]);
  const models = gateway?.models ?? ownGateway?.models ?? [];
  const modelsLoading = gateway?.loading === true || (!gateway && !ownGateway && !ownGatewayError);

  const [screen, setScreen] = useState<Screen>("main");
  const [draft, setDraft] = useState<RoleDraft | null>(null);
  const [catalog, setCatalog] = useState<{ status: "loading" | "ready" | "error"; groups: ToolGroup[]; error: string }>({
    status: "loading", groups: [], error: "",
  });
  const [subagentProfiles, setSubagentProfiles] = useState<{ enabled: boolean; defaultProfile: string | null; items: SubagentProfileInfo[] } | null>(null);
  useEffect(() => {
    if (screen !== "role") return;
    const controller = new AbortController();
    let alive = true;
    setCatalog({ status: "loading", groups: [], error: "" });
    void loadToolCatalog(apiKey, controller.signal)
      .then(groups => { if (alive) setCatalog({ status: "ready", groups, error: "" }); })
      .catch(error => { if (alive) setCatalog({ status: "error", groups: [], error: reasonOf(error) }); });
    void request(`${workspacePath(workspace)}/subagent-profiles`, apiKey, undefined, controller.signal)
      .then(raw => {
        if (!alive || !raw || typeof raw !== "object") return;
        const obj = raw as { enabled?: unknown; default_profile?: unknown; items?: unknown };
        setSubagentProfiles({
          enabled: Boolean(obj.enabled),
          defaultProfile: text(obj.default_profile) ? obj.default_profile : null,
          items: Array.isArray(obj.items) ? (obj.items as SubagentProfileInfo[]) : [],
        });
      })
      .catch(() => { if (alive) setSubagentProfiles(null); });
    return () => { alive = false; controller.abort(); };
  }, [screen, apiKey, workspace]);

  // 会话创建
  const [kind, setKind] = useState<ConversationKind>("group");
  const [title, setTitle] = useState("");
  const [projectId, setProjectId] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [conversationId] = useState(() => `conversation-${crypto.randomUUID()}`);

  // 邀请
  const [inviteSelected, setInviteSelected] = useState<Set<string>>(new Set());

  // 项目环境
  const [modeDraft, setModeDraft] = useState<EnvironmentMode>("auto");
  useEffect(() => { if (environment) setModeDraft(environment.mode); }, [environment]);

  const availableAgents = agents.filter(agent => agent.status !== "archived");
  const memberAgentIds = new Set(members.filter(member => member.kind === "agent").map(member => member.id));
  const inviteCandidates = availableAgents.filter(agent => !memberAgentIds.has(agent.agentId));

  const patch = (values: Partial<RoleDraft>) =>
    setDraft(current => (current ? { ...current, ...values } : current));
  const toggleTool = (name: string) => setDraft(current => {
    if (!current) return current;
    return {
      ...current,
      tools: current.tools.includes(name)
        ? current.tools.filter(item => item !== name)
        : [...current.tools, name],
    };
  });

  function openNewRole() {
    setDraft({
      mode: "create",
      agentId: `agent-${crypto.randomUUID()}`,
      name: "",
      prompt: "",
      avatarUrl: null,
      modelId: null,
      levelId: null,
      inheritTools: true,
      tools: [],
      mayDelegate: false,
      status: "active",
      original: null,
    });
    setRoleTab("basic");
    setToolQuery("");
    setActionError("");
    setScreen("role");
  }

  function openRole(agent: AgentRecord) {
    setDraft({
      mode: "edit",
      agentId: agent.agentId,
      name: agent.name,
      prompt: agent.rolePrompt,
      avatarUrl: agent.avatarUrl,
      modelId: agent.modelSelection ? modelKey(agent.modelSelection.gateway_id, agent.modelSelection.model_id) : null,
      levelId: agent.modelSelection?.reasoning_level ?? null,
      inheritTools: agent.tools === null,
      tools: agent.tools ?? [],
      mayDelegate: agent.mayDelegate,
      status: agent.status,
      original: agent,
    });
    setRoleTab("basic");
    setToolQuery("");
    setActionError("");
    setScreen("role");
  }

  function backToMain() {
    setScreen("main");
    setDraft(null);
    setActionError("");
  }

  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setActionError("");
    const ticket = epoch.current;
    try {
      await action();
    } catch (error) {
      if (live.current && ticket === epoch.current && scopeRef.current === scope) setActionError(reasonOf(error));
    } finally {
      if (live.current && ticket === epoch.current && scopeRef.current === scope) setBusy(false);
    }
  }

  function toggleMember(id: string) {
    setSelected(current => {
      if (kind === "direct") return new Set([id]);
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function chooseKind(value: ConversationKind) {
    setKind(value);
    if (value === "direct") {
      setSelected(current => new Set([...current].slice(0, 1)));
      setPickedTemplates(current => (selected.size > 0 ? new Set() : new Set([...current].slice(0, 1))));
    }
  }

  function toggleTemplate(templateId: string) {
    const tpl = ROLE_TEMPLATES.find(item => item.id === templateId);
    if (!tpl) return;
    setPickedTemplates(current => {
      if (kind === "direct") {
        setSelected(new Set());
        return current.has(templateId) ? new Set() : new Set([templateId]);
      }
      const next = new Set(current);
      if (next.has(templateId)) next.delete(templateId);
      else next.add(templateId);
      return next;
    });
  }

  async function createConversation() {
    if (!canWrite) return;
    const name = title.trim();
    if (!name) { setActionError("请输入会话名称。"); return; }
    const totalCount = selected.size + pickedTemplates.size;
    if (kind === "direct" && totalCount !== 1) { setActionError("私聊只能选择一个成员。"); return; }
    if (kind === "group" && totalCount === 0) { setActionError("至少选择一个成员。"); return; }
    await run(async () => {
      const participantIds = [...selected];
      const createdAgentIds: string[] = [];
      let conversationRequestStarted = false;
      try {
        for (const tplId of pickedTemplates) {
          const tpl = ROLE_TEMPLATES.find(item => item.id === tplId);
          if (!tpl) continue;
          const existing = agents.find(agent => agent.status === "active" && agent.name === tpl.name);
          if (existing) {
            if (!participantIds.includes(existing.agentId)) participantIds.push(existing.agentId);
            continue;
          }
          const createdRaw = await request(`${workspacePath(workspace)}/agents`, apiKey, {
            configuration: {
              name: tpl.name,
              role_prompt: tpl.rolePrompt,
              tools: tpl.tools,
              may_delegate: false,
            },
          });
          const createdAgent = parseAgent(createdRaw);
          createdAgentIds.push(createdAgent.agentId);
          participantIds.push(createdAgent.agentId);
        }
        conversationRequestStarted = true;
        const raw = await request(`${workspacePath(workspace)}/conversations`, apiKey, {
          conversation_id: conversationId,
          conversation: {
            kind,
            title: name,
            participants: participantIds.map(id => ({ kind: "agent", id })),
            project_id: projectsUnavailable ? null : projectId || null,
          },
        });
        const room = parseConversation(raw);
        if (!mounted()) return;
        onChanged(room.id);
        onClose();
      } catch (error) {
        // A definite conversation rejection leaves the template agents unused. Archive them
        // so a retry does not accumulate hidden roles. Unknown network results stay intact
        // because the server may have committed the conversation before the response was lost.
        const definiteConversationFailure = error instanceof RequestError
          && error.status >= 400 && error.status < 500;
        if (!conversationRequestStarted || definiteConversationFailure) {
          await Promise.allSettled(createdAgentIds.map(agentId => request(
            `${workspacePath(workspace)}/agents/${encodeURIComponent(agentId)}`,
            apiKey, undefined, undefined, "DELETE",
          )));
        }
        throw error;
      }
    });
  }

  async function refreshInvite() {
    try {
      const [roomRaw, memberRaw] = await Promise.all([
        request(roomPath(workspace, roomId), apiKey),
        request(`${roomPath(workspace, roomId)}/members`, apiKey),
      ]);
      if (!mounted()) return;
      setConversation(parseConversation(roomRaw));
      setMembers(parseMembers(memberRaw));
    } catch {
      /* Preserve primary error message. */
    }
  }

  async function inviteMembers() {
    if (!canWrite || !conversation || conversation.kind === "direct") return;
    if (inviteSelected.size === 0) { setActionError("请选择要邀请的成员。"); return; }
    await run(async () => {
      let revision = conversation.revision;
      let added = 0;
      for (const id of [...inviteSelected]) {
        try {
          const raw = await request(`${roomPath(workspace, roomId)}/members`, apiKey, {
            participant: { kind: "agent", id },
            expected_revision: revision,
            status: "active",
            share_history: shareHistory,
          }, undefined, "PUT");
          revision = parseConversation(raw).revision;
          added += 1;
        } catch (error) {
          await refreshInvite();
          if (mounted()) {
            setActionError(added > 0
              ? `已邀请 ${added} 位成员，其余未完成：${reasonOf(error)}`
              : reasonOf(error));
          }
          return;
        }
      }
      if (!mounted()) return;
      onChanged();
      onClose();
    });
  }

  async function saveRole() {
    if (!canWrite || !draft) return;
    const name = draft.name.trim(), prompt = draft.prompt.trim();
    if (!name) { setRoleTab("basic"); setActionError("请输入角色名称。"); return; }
    if (!prompt) { setRoleTab("basic"); setActionError("请填写角色提示词。"); return; }
    if (agents.some(agent => agent.agentId !== draft.agentId && agent.name === name)) {
      setRoleTab("basic");
      setActionError("角色名称已存在，请使用其他名称。");
      return;
    }
    if (draft.modelId && !models.some(model => model.id === draft.modelId)) {
      setRoleTab("model");
      setActionError("所选模型已从网关配置移除，请重新选择或改为跟随账号模型。");
      return;
    }
    let wire: WireSelection | null;
    try {
      wire = toWireSelection({ modelId: draft.modelId, levelId: draft.levelId }, models);
    } catch (error) {
      setRoleTab("model");
      setActionError(error instanceof Error ? error.message : "所选模型无效。");
      return;
    }
    const avatarTrimmed = draft.avatarUrl?.trim() ?? "";
    if (avatarTrimmed && !/^(?:https?:\/\/\S+|preset:[a-z0-9_-]{1,32}|data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+)$/.test(avatarTrimmed)) {
      setRoleTab("basic");
      setActionError("头像地址需为 http(s) 图片链接或选择内置预设头像。");
      return;
    }
    const configuration: Record<string, unknown> = {
      name,
      role_prompt: prompt,
      model_selection: wire,
      tools: draft.inheritTools ? null : [...draft.tools],
      may_delegate: draft.mayDelegate,
    };
    if (avatarTrimmed) {
      configuration.avatar_url = avatarTrimmed;
    } else if (draft.original?.avatarUrl) {
      configuration.avatar_url = null;
    }
    await run(async () => {
      let saved: AgentRecord;
      if (draft.mode === "create") {
        saved = parseAgent(await request(`${workspacePath(workspace)}/agents`, apiKey, {
          agent_id: draft.agentId,
          configuration,
        }));
      } else {
        const original = draft.original;
        if (!original) throw new Error("缺少角色版本记录。");
        let version = original.version;
        if (draft.status !== original.status) {
          const statusView = parseAgent(await request(
            `${workspacePath(workspace)}/agents/${encodeURIComponent(original.agentId)}/status`,
            apiKey,
            { expected_version: version, status: draft.status },
            undefined,
            "PUT",
          ));
          version = statusView.version;
        }
        saved = parseAgent(await request(
          `${workspacePath(workspace)}/agents/${encodeURIComponent(original.agentId)}`,
          apiKey,
          { expected_version: version, configuration },
          undefined,
          "PUT",
        ));
      }
      if (!mounted()) return;
      setAgents(current => [...current.filter(agent => agent.agentId !== saved.agentId), saved]);
      setScreen("main");
      setDraft(null);
      onChanged();
    });
  }

  async function saveEnvironment() {
    if (!canWrite || !environment) return;
    await run(async () => {
      const base = `/v2/workspaces/${encodeURIComponent(workspace)}/projects/${encodeURIComponent(environment.projectId)}/execution-environment`;
      await request(base, apiKey, { mode: modeDraft, expected_revision: environment.revision }, undefined, "PUT");
      const refreshed = parseEnvironment(await request(base, apiKey));
      if (!mounted()) return;
      setEnvironment(refreshed);
      onChanged();
    });
  }

  const projectChange = useRef<{ identity: string; body: { project_id: string; expected_revision: number; request_key: string } } | null>(null);
  const preparation = useRef<{ identity: string; request_key: string } | null>(null);
  async function prepareProjectEnvironment() {
    if (!canWrite || !conversation?.projectId || !environment || busy) return;
    const boundProject = conversation.projectId;
    const executionMode = environment.mode === "development" ? "development" : "sandbox";
    const identity = JSON.stringify([scope, boundProject, executionMode]);
    if (preparation.current?.identity !== identity) preparation.current = { identity, request_key: crypto.randomUUID() };
    const body = { request_key: preparation.current.request_key };
    await run(async () => {
      const base = executionMode === "development" ? "/v2/me/development/projects" : "/v2/me/sandbox/projects";
      await request(`${base}/${encodeURIComponent(boundProject)}/${executionMode === "development" ? "prepare" : "provision"}`, apiKey, body);
      if (!mounted()) return;
      preparation.current = null; setReload(value => value + 1); onChanged();
    });
  }
  async function saveProject() {
    if (!canWrite || !conversation || conversation.kind !== "group" || !projectId || busy) return;
    await run(async () => {
      const identity = JSON.stringify([scope, projectId, conversation.revision]);
      if (projectChange.current?.identity !== identity) projectChange.current = { identity, body: {
        project_id: projectId, expected_revision: conversation.revision, request_key: crypto.randomUUID(),
      } };
      const room = parseConversation(await request(`${roomPath(workspace, roomId)}/project`, apiKey, projectChange.current.body, undefined, "PUT"));
      if (!mounted()) return;
      projectChange.current = null; setConversation(room); setReload(value => value + 1); onChanged(room.id);
    });
  }

  async function toggleInstallation(item: InstallationRecordView) {
    if (!canWrite) return;
    await run(async () => {
      const saved = parseInstallation(await request(
        `/v3/channels/installations/${encodeURIComponent(item.id)}`,
        apiKey,
        {
          request_key: crypto.randomUUID(),
          expected_revision: item.revision,
          active: !item.active,
          capabilities: null,
        },
        undefined,
        "PUT",
      ));
      if (!mounted()) return;
      setInstallations(current => current.map(entry => (entry.id === saved.id ? saved : entry)));
      onChanged();
    });
  }

  async function unbindEndpoint(item: EndpointBindingView) {
    if (!canWrite) return;
    await run(async () => {
      await request(
        `/v3/channels/bindings/${encodeURIComponent(item.id)}?expected_revision=${item.revision}`,
        apiKey,
        undefined,
        undefined,
        "DELETE",
      );
      if (!mounted()) return;
      setBindings(current => current.filter(entry => entry.id !== item.id));
      onChanged();
    });
  }

  const headerIcon = screen === "role" ? <Bot aria-hidden="true" />
    : mode === "create" ? <MessageSquare aria-hidden="true" />
      : mode === "invite" ? <UserPlus aria-hidden="true" />
        : mode === "roles" ? <Settings2 aria-hidden="true" />
          : mode === "project" ? <FolderKanban aria-hidden="true" />
            : <Globe aria-hidden="true" />;

  const heading = screen === "role"
    ? (draft?.mode === "edit" ? `${draft.original?.name ?? "角色"} · 角色配置` : "新建角色")
    : mode === "create" ? "新建协作会话"
      : mode === "invite" ? "邀请成员"
        : mode === "roles" ? "角色与能力"
          : mode === "project" ? "项目执行环境" : "消息渠道";

  const description = screen === "role"
    ? "配置角色提示词、模型推理与工具上限；保存后自动生成新版本，后续运行生效。"
    : mode === "create" ? "选择会话形态与协作角色，每个 Agent 保留独立执行与子代理上下文。"
      : mode === "invite" ? "新增成员只获得当前会话明确授予的上下文与能力范围。"
        : mode === "roles" ? "集中管理工作区内的协作角色。角色名称仅标识分工，模型与工具上限不扩大来源授权。"
          : mode === "project" ? "项目决定代码与命令的执行环境；环境切换不影响模型配置与角色名称。"
            : "查看已接入的外接聊天平台与能力矩阵；此面板仅管理状态，不会向平台主动发消息。";

  function renderCurrentMembers() {
    if (!members.length) return null;
    const agentCount = members.filter(member => member.kind === "agent").length;
    const humanCount = members.filter(member => member.kind === "human").length;
    return (
      <div className="collab-field">
        <div className="collab-field-head">
          <span className="collab-field-label">当前会话成员</span>
          <span className="collab-counter">{agentCount} 位 Agent{humanCount > 0 ? " · 你" : ""}</span>
        </div>
        <div className="collab-list">
          {members.map(member => {
            const matchedAgent = member.kind === "agent" ? agents.find(agent => agent.agentId === member.id) : undefined;
            const profile = memberProfiles.get(participantProfileKey({
              kind: member.kind,
              id: member.id,
              installation_id: member.installationId,
            }));
            const displayName = member.kind === "agent"
              ? matchedAgent?.name ?? profile?.display_name ?? member.displayName ?? member.id
              : profile?.display_name ?? member.displayName ?? (member.kind === "human" ? "本地账号" : member.id);
            const avatarKind = member.kind === "agent" ? "agent" : member.kind === "external" ? "external" : "human";
            const resolvedPlatform = profile?.platform ?? member.platform;
            const resolvedAvatar = profile?.avatar_url ?? member.avatarUrl ?? matchedAgent?.avatarUrl;
            const roleLabel = member.role === "manager" ? "管理员"
              : member.status === "left" ? "已离开"
                : member.status === "paused" ? "已暂停" : "成员";
            const roleTone = member.status === "left" ? "" : member.status === "paused" ? "is-warn" : member.role === "manager" ? "is-info" : "is-ok";
            const platform = member.kind === "external" ? platformMeta(resolvedPlatform) : null;
            return (
              <div key={`${member.kind}:${member.installationId ?? ""}:${member.id}`} className="collab-list-row">
                <ParticipantAvatar
                  id={member.id}
                  name={displayName}
                  kind={avatarKind}
                  avatarUrl={resolvedAvatar}
                  platform={resolvedPlatform}
                  size="sm"
                />
                <div className="collab-list-row-main">
                  <div className="collab-list-row-title">
                    <strong>{displayName}</strong>
                    {member.kind === "agent" && <span className="collab-badge is-plain">Agent</span>}
                    {platform && (
                      <span className="collab-room-channel-tag" style={{ background: platform.color }}>
                        {platform.label}
                      </span>
                    )}
                  </div>
                  <span className="collab-list-row-sub">{member.id}</span>
                </div>
                <span className={`collab-badge ${roleTone}`}>{roleLabel}</span>
              </div>
            );
          })}
        </div>
      </div>
    );
  }

  function renderCreate(): ReactNode {
    return (
      <div className="collab-stack">
        <div className="collab-field">
          <span className="collab-field-label">会话类型</span>
          <div className="collab-choice-grid" role="group" aria-label="会话类型">
            <button
              type="button"
              className={`collab-choice-card${kind === "group" ? " is-selected" : ""}`}
              aria-pressed={kind === "group"}
              disabled={!canWrite || busy}
              onClick={() => chooseKind("group")}
            >
              <span className="collab-choice-icon"><Users aria-hidden="true" /></span>
              <span className="collab-choice-body">
                <strong>多人 / 多 Agent 群聊</strong>
                <span>通过 @ 精准唤醒一个或多个角色协作</span>
              </span>
            </button>
            <button
              type="button"
              className={`collab-choice-card${kind === "direct" ? " is-selected" : ""}`}
              aria-pressed={kind === "direct"}
              disabled={!canWrite || busy}
              onClick={() => chooseKind("direct")}
            >
              <span className="collab-choice-icon"><MessageSquare aria-hidden="true" /></span>
              <span className="collab-choice-body">
                <strong>1 对 1 私聊</strong>
                <span>固定与单一位角色直接对话，无需 @</span>
              </span>
            </button>
          </div>
        </div>

        <div className="collab-grid-2">
          <div className="collab-field">
            <Label htmlFor="collaboration-title">会话名称</Label>
            <Input
              id="collaboration-title"
              maxLength={256}
              value={title}
              disabled={!canWrite || busy}
              placeholder="例如：架构评审群 / 发布值班"
              onChange={event => setTitle(event.target.value)}
            />
          </div>
          <div className="collab-field">
            <Label htmlFor="collaboration-project">关联项目（可选）</Label>
            <div className="collab-select-wrap">
              <select
                id="collaboration-project"
                value={projectsUnavailable ? "" : projectId}
                disabled={!canWrite || busy || projectsUnavailable}
                onChange={event => setProjectId(event.target.value)}
              >
                <option value="">不关联项目</option>
                {projects.map(project => (
                  <option key={project.project_id} value={project.project_id}>{project.title}</option>
                ))}
              </select>
              <ChevronDown aria-hidden="true" />
            </div>
          </div>
        </div>
        <p className="collab-hint" style={{ marginTop: "-8px" }}>
          {projectsUnavailable
            ? "当前未启用项目管理，可以创建不关联项目的纯讨论会话。"
            : "不关联项目时，会话中的成员不会隐式继承账号的默认项目。"}
        </p>

        <div className="collab-field">
          <div className="collab-field-head">
            <span className="collab-field-label">快速选择内置角色模板</span>
          </div>
          <div className="collab-template-grid" role="group" aria-label="内置角色模板">
            {ROLE_TEMPLATES.map(tpl => {
              const existing = agents.find(agent => agent.status === "active" && agent.name === tpl.name);
              const picked = existing ? selected.has(existing.agentId) : pickedTemplates.has(tpl.id);
              return (
                <button
                  key={tpl.id}
                  type="button"
                  className={`collab-tpl-chip${picked ? " is-picked" : ""}`}
                  aria-pressed={picked}
                  disabled={!canWrite || busy}
                  onClick={() => toggleTemplate(tpl.id)}
                >
                  <span className="collab-tpl-name">{tpl.name}</span>
                  <span className="collab-tpl-role">{tpl.subtitle}</span>
                </button>
              );
            })}
          </div>
        </div>

        <div className="collab-field">
          <div className="collab-field-head">
            <span className="collab-field-label">
              选择成员（已选 {selected.size + pickedTemplates.size}{kind === "direct" ? " / 1" : ""}）
            </span>
            <Button type="button" size="sm" variant="outline" disabled={!canWrite || busy} onClick={openNewRole}>
              <Plus aria-hidden="true" />
              新建角色
            </Button>
          </div>
          {availableAgents.length === 0 && pickedTemplates.size > 0 ? (
            <div className="collab-picked-template-list" aria-label="已选择的模板角色">
              {[...pickedTemplates].map(templateId => {
                const template = ROLE_TEMPLATES.find(item => item.id === templateId);
                if (!template) return null;
                return <div className="collab-picked-template" key={template.id}><Bot aria-hidden="true" /><div><strong>{template.name}</strong><span>{template.subtitle} · 创建时自动加入会话</span></div></div>;
              })}
            </div>
          ) : availableAgents.length === 0 ? (
            <div className="collab-empty-box is-compact">
              <Bot aria-hidden="true" />
              <span>还没有已创建的角色。可以直接使用上方模板，或新建角色。</span>
            </div>
          ) : (
            <div className="collab-list">
              {availableAgents.map(agent => {
                const checked = selected.has(agent.agentId);
                const disabled = !canWrite || busy || agent.status === "paused";
                return (
                  <label
                    key={agent.agentId}
                    className={`collab-list-row${checked ? " is-checked" : ""}${disabled ? " is-disabled" : ""}`}
                  >
                    <input
                      type={kind === "direct" ? "radio" : "checkbox"}
                      name="collaboration-member"
                      checked={checked}
                      disabled={disabled}
                      onChange={() => toggleMember(agent.agentId)}
                    />
                    <ParticipantAvatar
                      id={agent.agentId}
                      name={agent.name}
                      kind="agent"
                      avatarUrl={agent.avatarUrl}
                      size="sm"
                    />
                    <div className="collab-list-row-main">
                      <div className="collab-list-row-title">
                        <strong>{agent.name}</strong>
                        <span className="collab-badge is-plain">v{agent.version}</span>
                      </div>
                      <span className="collab-list-row-sub">
                        {agent.modelSelection
                          ? `${agent.modelSelection.gateway_id} / ${agent.modelSelection.model_id}`
                          : "跟随账号默认模型"}
                        {" · "}
                        {agent.tools === null ? "继承来源工具" : agent.tools.length ? `${agent.tools.length} 项工具` : "无工具"}
                      </span>
                    </div>
                    {agent.status === "paused" && (
                      <span className="collab-badge is-warn">{agentStatusLabels.paused}</span>
                    )}
                  </label>
                );
              })}
            </div>
          )}
        </div>
      </div>
    );
  }

  function renderInvite(): ReactNode {
    if (!conversation) return null;
    if (conversation.kind === "direct") {
      return (
        <div className="collab-stack">
          <div className="collab-callout">
            <Info aria-hidden="true" />
            <span>这段私聊固定为与单一位成员的 1 对 1 对话，不能追加其他成员。如需多人协作，请新建群聊。</span>
          </div>
          {renderCurrentMembers()}
        </div>
      );
    }
    return (
      <div className="collab-stack">
        <div className="collab-field">
          <div className="collab-field-head">
            <span className="collab-field-label">可邀请角色（已选 {inviteSelected.size}）</span>
            <Button type="button" size="sm" variant="outline" disabled={!canWrite || busy} onClick={openNewRole}>
              <Plus aria-hidden="true" />
              新建角色
            </Button>
          </div>
          {inviteCandidates.length === 0 ? (
            <div className="collab-empty-box">
              <Users aria-hidden="true" />
              <span>所有可用角色都已在当前会话中。</span>
            </div>
          ) : (
            <div className="collab-list">
              {inviteCandidates.map(agent => {
                const checked = inviteSelected.has(agent.agentId);
                const disabled = !canWrite || busy || agent.status === "paused";
                return (
                  <label
                    key={agent.agentId}
                    className={`collab-list-row${checked ? " is-checked" : ""}${disabled ? " is-disabled" : ""}`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={disabled}
                      onChange={() => setInviteSelected(current => {
                        const next = new Set(current);
                        if (next.has(agent.agentId)) next.delete(agent.agentId);
                        else next.add(agent.agentId);
                        return next;
                      })}
                    />
                    <ParticipantAvatar
                      id={agent.agentId}
                      name={agent.name}
                      kind="agent"
                      avatarUrl={agent.avatarUrl}
                      size="sm"
                    />
                    <div className="collab-list-row-main">
                      <div className="collab-list-row-title">
                        <strong>{agent.name}</strong>
                        <span className="collab-badge is-plain">v{agent.version}</span>
                      </div>
                      <span className="collab-list-row-sub">
                        {agent.modelSelection
                          ? `${agent.modelSelection.gateway_id} / ${agent.modelSelection.model_id}`
                          : "跟随账号默认模型"}
                      </span>
                    </div>
                    {agent.status === "paused" && (
                      <span className="collab-badge is-warn">{agentStatusLabels.paused}</span>
                    )}
                  </label>
                );
              })}
            </div>
          )}
        </div>
        <label className="collab-share-history-row">
          <input
            type="checkbox"
            checked={shareHistory}
            disabled={!canWrite || busy}
            onChange={event => setShareHistory(event.target.checked)}
          />
          <span>共享入群前历史消息</span>
        </label>
        {renderCurrentMembers()}
      </div>
    );
  }

  function renderRoles(): ReactNode {
    const q = roleQuery.trim().toLocaleLowerCase();
    const filtered = agents.filter(agent => {
      if (roleFilter !== "all" && agent.status !== roleFilter) return false;
      if (!q) return true;
      return agent.name.toLocaleLowerCase().includes(q) || agent.rolePrompt.toLocaleLowerCase().includes(q);
    });

    return (
      <div className="collab-stack">
        <div className="collab-field-head" style={{ flexWrap: "wrap", gap: "10px" }}>
          <div className="collab-search-bar" style={{ flex: "1 1 200px" }}>
            <Search aria-hidden="true" />
            <input
              aria-label="筛选角色"
              placeholder="按名称或提示词搜索角色…"
              value={roleQuery}
              onChange={event => setRoleQuery(event.target.value)}
            />
          </div>
          <div className="collab-segmented" role="group" aria-label="按状态筛选">
            {([["all", "全部"], ["active", "可用"], ["paused", "已暂停"], ["archived", "已归档"]] as const).map(([key, label]) => (
              <button
                key={key}
                type="button"
                aria-pressed={roleFilter === key}
                onClick={() => setRoleFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        {agents.length === 0 ? (
          <div className="collab-empty-box">
            <Bot aria-hidden="true" />
            <span>还没有协作角色。新建角色后可邀请到任意群聊或私聊。</span>
          </div>
        ) : filtered.length === 0 ? (
          <div className="collab-empty-box">
            <Search aria-hidden="true" />
            <span>当前筛选条件下没有匹配的角色。</span>
          </div>
        ) : (
          <div className="collab-list">
            {filtered.map(agent => (
              <div key={agent.agentId} className="collab-list-row">
                <ParticipantAvatar
                  id={agent.agentId}
                  name={agent.name}
                  kind="agent"
                  avatarUrl={agent.avatarUrl}
                  size="md"
                  showKindBadge
                />
                <div className="collab-list-row-main">
                  <div className="collab-list-row-title">
                    <strong>{agent.name}</strong>
                    <span className={`collab-badge ${agentStatusTone[agent.status]}`}>
                      {agentStatusLabels[agent.status]}
                    </span>
                    <span className="collab-badge is-plain">v{agent.version}</span>
                    {agent.mayDelegate && <span className="collab-badge is-info is-plain">可派子代理</span>}
                  </div>
                  <span className="collab-list-row-sub">
                    {agent.modelSelection
                      ? `${agent.modelSelection.gateway_id} / ${agent.modelSelection.model_id}${agent.modelSelection.reasoning_level ? ` · ${agent.modelSelection.reasoning_level}` : ""}`
                      : "跟随账号默认模型"}
                    {" · "}
                    {agent.tools === null ? "继承来源工具" : agent.tools.length ? `限定 ${agent.tools.length} 项工具` : "禁用工具"}
                  </span>
                  <span className="collab-list-row-sub" style={{ opacity: 0.85 }}>
                    {agent.rolePrompt}
                  </span>
                </div>
                <div className="collab-list-row-end">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={!canWrite || busy}
                    onClick={() => openRole(agent)}
                  >
                    配置
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    );
  }

  function renderRoleEditor(): ReactNode {
    if (!draft) return null;
    const selectedModel = draft.modelId ? models.find(model => model.id === draft.modelId) : undefined;
    const modelRemoved = !!draft.modelId && !selectedModel;
    const catalogNames = new Set(catalog.groups.flatMap(group => group.names));
    const extraTools = draft.tools.filter(name => !catalogNames.has(name));
    const tq = toolQuery.trim().toLocaleLowerCase();

    return (
      <div className="collab-stack">
        <div className="collab-role-banner">
          <ParticipantAvatar
            id={draft.agentId}
            name={draft.name.trim() || "新角色"}
            kind="agent"
            avatarUrl={draft.avatarUrl}
            size="lg"
            showKindBadge
          />
          <div className="collab-role-banner-info">
            <strong>{draft.name.trim() || "未命名角色"}</strong>
            <span>
              {draft.mode === "edit" && draft.original ? `当前版本 v${draft.original.version} · 保存后升至 v${draft.original.version + 1}` : "新建角色草稿 · 保存后创建 v1"}
            </span>
          </div>
          <span className={`collab-badge ${agentStatusTone[draft.status]}`}>
            {agentStatusLabels[draft.status]}
          </span>
        </div>

        {roleTab === "basic" && (
          <div className="collab-stack">
            <div className={draft.mode === "edit" ? "collab-grid-2" : "collab-field"}>
              <div className="collab-field">
                <Label htmlFor="collaboration-role-name">角色名称</Label>
                <Input
                  id="collaboration-role-name"
                  maxLength={128}
                  value={draft.name}
                  placeholder="例如：架构审阅员、发布助手"
                  disabled={!canWrite || busy}
                  onChange={event => patch({ name: event.target.value })}
                />
              </div>
              {draft.mode === "edit" && (
                <div className="collab-field">
                  <span className="collab-field-label">角色状态</span>
                  <div className="collab-segmented" role="group" aria-label="角色状态">
                    {(["active", "paused", "archived"] as const).map(value => (
                      <button
                        key={value}
                        type="button"
                        disabled={!canWrite || busy}
                        aria-pressed={draft.status === value}
                        onClick={() => patch({ status: value })}
                      >
                        {agentStatusLabels[value]}
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>

            <div className="collab-field">
              <div className="collab-field-head">
                <Label htmlFor="collaboration-role-avatar">角色头像</Label>
                {draft.avatarUrl && (
                  <button
                    type="button"
                    className="collab-inline-link"
                    disabled={!canWrite || busy}
                    onClick={() => patch({ avatarUrl: null })}
                  >
                    恢复默认首字母
                  </button>
                )}
              </div>
              <div className="collab-avatar-picker">
                <ParticipantAvatar
                  id={draft.agentId}
                  name={draft.name.trim() || "新角色"}
                  kind="agent"
                  avatarUrl={draft.avatarUrl}
                  size="lg"
                />
                <div className="collab-avatar-picker-body">
                  <div className="collab-avatar-presets" role="group" aria-label="预设头像">
                    {AGENT_AVATAR_PRESETS.map(preset => (
                      <button
                        key={preset.id}
                        type="button"
                        className={`collab-avatar-preset-btn${draft.avatarUrl === preset.value ? " is-selected" : ""}`}
                        aria-pressed={draft.avatarUrl === preset.value}
                        disabled={!canWrite || busy}
                        title={preset.label}
                        onClick={() => patch({ avatarUrl: draft.avatarUrl === preset.value ? null : preset.value })}
                      >
                        <ParticipantAvatar
                          id={preset.id}
                          name={preset.label}
                          kind="agent"
                          avatarUrl={preset.value}
                          size="xs"
                        />
                        <span>{preset.label}</span>
                      </button>
                    ))}
                  </div>
                  <Input
                    id="collaboration-role-avatar"
                    maxLength={2048}
                    value={draft.avatarUrl?.startsWith("preset:") ? "" : (draft.avatarUrl ?? "")}
                    placeholder="或粘贴图片 URL（https://...）"
                    disabled={!canWrite || busy}
                    onChange={event => patch({ avatarUrl: event.target.value || null })}
                  />
                </div>
              </div>
            </div>

            <div className="collab-field">
              <div className="collab-field-head">
                <Label htmlFor="collaboration-role-prompt">角色提示词</Label>
                <span className="collab-counter">{Array.from(draft.prompt).length.toLocaleString("en-US")} / 262,144</span>
              </div>
              <Textarea
                id="collaboration-role-prompt"
                maxLength={262144}
                rows={7}
                placeholder="定义该角色的职责边界、回复风格与协作规则…"
                value={draft.prompt}
                disabled={!canWrite || busy}
                onChange={event => patch({ prompt: event.target.value })}
              />
              <p className="collab-hint">提示词随版本冻结，仅对保存后的新运行生效，不改写历史执行记录。</p>
            </div>
          </div>
        )}

        {roleTab === "model" && (
          <div className="collab-stack">
            <div className="collab-field">
              <Label htmlFor="collaboration-role-model">模型</Label>
              <div className="collab-select-wrap">
                <select
                  id="collaboration-role-model"
                  value={draft.modelId ?? ""}
                  disabled={!canWrite || busy || modelsLoading}
                  onChange={event => patch({ modelId: event.target.value || null, levelId: null })}
                >
                  <option value="">跟随账号默认模型</option>
                  {modelRemoved && draft.modelId && <option value={draft.modelId}>已移除：{draft.modelId}</option>}
                  {models.map(model => (
                    <option key={model.id} value={model.id}>{model.displayName} · {model.gatewayId}</option>
                  ))}
                </select>
                <ChevronDown aria-hidden="true" />
              </div>
              {modelRemoved && (
                <div className="collab-callout is-danger" role="alert">
                  <AlertCircle aria-hidden="true" />
                  <span>原模型已不在账号网关配置中，保存前请重新选择或改为「跟随账号默认模型」。</span>
                </div>
              )}
              {ownGatewayError && !gateway && (
                <div className="collab-callout is-danger" role="alert">
                  <AlertCircle aria-hidden="true" />
                  <span>无法读取模型目录：{ownGatewayError}</span>
                </div>
              )}
            </div>

            <div className="collab-field">
              <Label htmlFor="collaboration-role-level">思考档位</Label>
              <div className="collab-select-wrap">
                <select
                  id="collaboration-role-level"
                  value={draft.levelId ?? ""}
                  disabled={!canWrite || busy || !selectedModel || selectedModel.levels.length <= 1}
                  onChange={event => patch({ levelId: event.target.value || null })}
                >
                  <option value="">跟随模型默认</option>
                  {(selectedModel?.levels ?? []).map(level => (
                    <option key={level.id} value={level.id}>{level.label}</option>
                  ))}
                </select>
                <ChevronDown aria-hidden="true" />
              </div>
              <p className="collab-hint">
                {!selectedModel
                  ? "选择具体模型后，可按需指定该模型的思考强度档位。"
                  : selectedModel.levels.length <= 1
                    ? "当前模型仅提供默认档位。"
                    : "运行启动时会冻结所选模型与档位，保证同一次运行行为稳定。"}
              </p>
            </div>

            <div className="collab-callout">
              <ShieldCheck aria-hidden="true" />
              <span>模型目录直接读取自账号网关配置记录；角色配置本身不保存任何 API 密钥。</span>
            </div>
          </div>
        )}

        {roleTab === "tools" && (
          <div className="collab-stack">
            <label className="collab-toggle-card">
              <input
                type="checkbox"
                checked={draft.inheritTools}
                disabled={!canWrite || busy}
                onChange={event => patch({ inheritTools: event.target.checked })}
              />
              <span className="collab-toggle-card-body">
                <strong>不额外收窄来源授权（继承默认上限）</strong>
                <span>开启时按会话环境、来源与审批策略决定可用工具；关闭后仅允许下方显式勾选的工具。</span>
              </span>
            </label>

            {!draft.inheritTools && draft.tools.length === 0 && (
              <div className="collab-callout is-warn">
                <AlertCircle aria-hidden="true" />
                <span>当前处于显式白名单模式且未勾选任何工具，该角色运行时将禁止调用任何模型工具（零工具模式）。</span>
              </div>
            )}

            <div className="collab-field">
              <div className="collab-field-head">
                <span className="collab-field-label">
                  工具目录{!draft.inheritTools ? `（已勾选 ${draft.tools.length} 项）` : "（当前为继承模式）"}
                </span>
              </div>

              {catalog.status === "loading" && <p className="collab-hint" role="status">正在读取工具目录…</p>}
              {catalog.status === "error" && (
                <div className="collab-callout is-danger" role="alert">
                  <AlertCircle aria-hidden="true" />
                  <span>无法读取工具目录：{catalog.error}</span>
                </div>
              )}

              {catalog.status === "ready" && (
                <>
                  <div className="collab-search-bar">
                    <Search aria-hidden="true" />
                    <input
                      aria-label="筛选工具"
                      placeholder="按工具名搜索…"
                      value={toolQuery}
                      onChange={event => setToolQuery(event.target.value)}
                    />
                  </div>
                  <div className="collab-tool-groups">
                    {catalog.groups.map(group => {
                      const names = tq ? group.names.filter(name => name.toLocaleLowerCase().includes(tq)) : group.names;
                      if (!names.length) return null;
                      const pickedCount = names.filter(name => draft.tools.includes(name)).length;
                      return (
                        <details key={group.label} className="collab-tool-group" open={!draft.inheritTools || Boolean(tq)}>
                          <summary>
                            <span>{group.label}</span>
                            <small>
                              {!draft.inheritTools ? `已选 ${pickedCount} / ${names.length}` : `${names.length} 项`}
                            </small>
                          </summary>
                          <div className="collab-tool-grid">
                            {names.map(name => {
                              const disabled = !canWrite || busy || draft.inheritTools;
                              return (
                                <label key={name} className={`collab-tool-pill${disabled ? " is-disabled" : ""}`}>
                                  <input
                                    type="checkbox"
                                    checked={draft.tools.includes(name)}
                                    disabled={disabled}
                                    onChange={() => toggleTool(name)}
                                  />
                                  <code title={name}>{name}</code>
                                </label>
                              );
                            })}
                          </div>
                        </details>
                      );
                    })}
                    {extraTools.length > 0 && (
                      <details className="collab-tool-group" open>
                        <summary>
                          <span>当前配置中的其他工具</span>
                          <small>{extraTools.length} 项</small>
                        </summary>
                        <div className="collab-tool-grid">
                          {extraTools.map(name => {
                            const disabled = !canWrite || busy || draft.inheritTools;
                            return (
                              <label key={name} className={`collab-tool-pill${disabled ? " is-disabled" : ""}`}>
                                <input
                                  type="checkbox"
                                  checked={draft.tools.includes(name)}
                                  disabled={disabled}
                                  onChange={() => toggleTool(name)}
                                />
                                <code title={name}>{name}</code>
                              </label>
                            );
                          })}
                        </div>
                      </details>
                    )}
                  </div>
                </>
              )}
            </div>

            <label className="collab-toggle-card">
              <input
                type="checkbox"
                checked={draft.mayDelegate}
                disabled={!canWrite || busy}
                onChange={event => patch({ mayDelegate: event.target.checked })}
              />
              <span className="collab-toggle-card-body">
                <strong>允许派生自己的子代理</strong>
                <span>开启后，该角色可在独立作用域内拆分子任务并委派子代理并行执行。</span>
              </span>
            </label>

            {draft.mayDelegate && subagentProfiles && (
              <div className="collab-card">
                <div className="collab-card-head">
                  <h3><Sparkles aria-hidden="true" />宿主已注册的子代理 Profile</h3>
                  <span className={`collab-badge ${subagentProfiles.enabled ? "is-ok" : "is-warn"}`}>
                    {subagentProfiles.enabled ? `${subagentProfiles.items.length} 个可用` : "宿主未启用"}
                  </span>
                </div>
                <div className="collab-card-body">
                  {subagentProfiles.items.length === 0 ? (
                    <p className="collab-hint">当前宿主尚未在 <code>krim.yaml</code> 中声明子代理 Profile；启用后角色运行时将通过 <code>spawn_agent(profile=...)</code> 按名选用。</p>
                  ) : (
                    <div className="collab-list">
                      {subagentProfiles.items.map(profile => (
                        <div key={profile.name} className="collab-list-row">
                          <div className="collab-list-row-main">
                            <div className="collab-list-row-title">
                              <strong>{profile.name}</strong>
                              {subagentProfiles.defaultProfile === profile.name && (
                                <span className="collab-badge is-info">默认</span>
                              )}
                              <span className="collab-badge is-plain">
                                {profile.workspace === "isolated_write" ? "隔离可写" : "共享只读"}
                              </span>
                            </div>
                            <span className="collab-list-row-sub">
                              模型路由：{profile.model} · 最大嵌套深度 {profile.max_depth}
                              {profile.tools ? ` · ${profile.tools.length} 项工具` : " · 继承工具上限"}
                            </span>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    );
  }

  function renderProject(): ReactNode {
    if (!conversation) return null;
    const picker = conversation.kind === "group" && projectsUnavailable ? <div className="collab-callout is-warn" role="status">
      <AlertCircle aria-hidden="true" />
      <span>项目管理服务未启用。当前群聊仍可讨论，启用项目服务后才能绑定项目、写入文件和运行测试。</span>
    </div> : conversation.kind === "group" ? <div className="collab-field">
      <Label htmlFor="collaboration-project-binding">群聊绑定项目</Label>
      <div className="collab-select-wrap">
        <select id="collaboration-project-binding" value={projectId} disabled={!canWrite || busy} onChange={event => setProjectId(event.target.value)}>
          <option value="" disabled>选择项目</option>
          {projects.map(project => <option key={project.project_id} value={project.project_id}>{project.title}</option>)}
        </select>
        <ChevronDown aria-hidden="true" />
      </div>
      <p className="collab-hint">仅管理者可在群聊空闲时绑定或切换。历史执行保留原项目，后续任务使用新项目。</p>
      {conversation.projectId && projectId === conversation.projectId && <p className="collab-hint">当前群聊已绑定此项目，无需重复绑定；请在下方查看或准备执行环境。</p>}
      <Button variant="outline" disabled={!canWrite || busy || !projectId || projectId === conversation.projectId} onClick={() => void saveProject()}>{busy ? "正在保存…" : conversation.projectId ? "切换项目" : "绑定项目"}</Button>
    </div> : null;
    if (!conversation.projectId) {
      return (
        <div className="collab-stack">{picker}<div className="collab-callout">
          <Info aria-hidden="true" />
          <span>当前会话没有关联项目，可以讨论；读写项目和运行命令前需要绑定项目并准备环境。</span>
        </div></div>
      );
    }
    const projectTitle = projects.find(project => project.project_id === conversation.projectId)?.title ?? conversation.projectId;
    const resolved = environment?.resolved ?? null;
    const facts: [string, string][] = [];
    if (resolved?.kind !== undefined && text(resolved.kind) && environmentKindLabels[resolved.kind]) {
      facts.push(["实际环境", environmentKindLabels[resolved.kind]!]);
    }
    if (resolved?.mode !== undefined && text(resolved.mode) && environmentModeLabels[resolved.mode as EnvironmentMode]) {
      facts.push(["解析模式", environmentModeLabels[resolved.mode as EnvironmentMode]!]);
    }
    if (resolved?.selection_source !== undefined && text(resolved.selection_source)
      && environmentSourceLabels[resolved.selection_source]) {
      facts.push(["选择来源", environmentSourceLabels[resolved.selection_source]!]);
    }
    if (resolved?.reason !== undefined && text(resolved.reason) && resolved.reason) {
      facts.push(["环境说明", resolved.reason]);
    }

    const modeOptions: { id: EnvironmentMode; title: string; desc: string; icon: ReactNode }[] = [
      { id: "auto", title: "自动匹配", desc: "按项目当前准备情况自动选用最佳环境", icon: <Sparkles aria-hidden="true" /> },
      { id: "sandbox", title: "脚本沙箱", desc: "轻量受限沙箱，适合快速检索与脚本验证", icon: <Terminal aria-hidden="true" /> },
      { id: "development", title: "开发工作区", desc: "完整代码仓库、构建工具与隔离副本审阅", icon: <Cpu aria-hidden="true" /> },
    ];

    return (
      <div className="collab-stack">
        {picker}
        <div className="collab-card">
          <div className="collab-card-head">
            <h3><FolderKanban aria-hidden="true" />{projectTitle}</h3>
            {environment && <span className="collab-badge is-plain">修订 r{environment.revision}</span>}
          </div>
          <div className="collab-card-body">
            <dl className="collab-kv">
              <div className="collab-kv-row"><dt>项目 ID</dt><dd><code>{conversation.projectId}</code></dd></div>
              {environment && <div className="collab-kv-row"><dt>当前偏好</dt><dd>{environmentModeLabels[environment.mode]}</dd></div>}
              {facts.map(([name, value]) => (
                <div className="collab-kv-row" key={name}><dt>{name}</dt><dd>{value}</dd></div>
              ))}
            </dl>
            {environment?.unavailableReason && (
              <div className="collab-callout is-warn">
                <AlertCircle aria-hidden="true" />
                <span>不可用原因：{reasonLabels[environment.unavailableReason] ?? environment.unavailableReason}</span>
                <Button variant="outline" disabled={!canWrite || busy} onClick={() => void prepareProjectEnvironment()}>{busy ? "正在准备…" : "准备项目环境"}</Button>
              </div>
            )}
            {resolved && !environment?.unavailableReason && <p className="collab-hint" role="status">项目执行环境已就绪。后续新任务使用就绪环境，历史运行保留原有配置。</p>}
            <DependencySettingsPanel projectId={conversation.projectId!} apiKey={apiKey} canWrite={canWrite} runtimeReady={resolved?.kind === "development" && !environment?.unavailableReason} />
          </div>
        </div>

        <div className="collab-field">
          <span className="collab-field-label">执行环境偏好</span>
          <div className="collab-choice-grid" role="group" aria-label="执行环境">
            {modeOptions.map(option => (
              <button
                key={option.id}
                type="button"
                className={`collab-choice-card${modeDraft === option.id ? " is-selected" : ""}`}
                aria-pressed={modeDraft === option.id}
                disabled={!canWrite || busy}
                onClick={() => setModeDraft(option.id)}
              >
                <span className="collab-choice-icon">{option.icon}</span>
                <span className="collab-choice-body">
                  <strong>{option.title}</strong>
                  <span>{option.desc}</span>
                </span>
              </button>
            ))}
          </div>
          <p className="collab-hint">保存仅更新此项目的默认偏好；已经开始的运行将继续沿用启动时冻结的环境配置。</p>
        </div>
      </div>
    );
  }

  function renderChannels(): ReactNode {
    if (!installations.length) {
      return (
        <div className="collab-empty-box">
          <Globe aria-hidden="true" />
          <span>当前工作区还没有已注册的消息渠道。渠道安装由对应平台适配器完成后自动呈现在此。</span>
        </div>
      );
    }
    return (
      <div className="collab-stack">
        {installations.map(item => {
          const platform = platformMeta(item.provider);
          const inbound = item.features.filter(([feature]) => inboundFeatures.has(feature));
          const outbound = item.features.filter(([feature]) => !inboundFeatures.has(feature));
          return (
            <section key={item.id} className="collab-card">
              <div className="collab-card-head">
                <div className="collab-dialog-header-row" style={{ gap: "10px" }}>
                  <span
                    className="collab-room-channel-tag"
                    style={{ background: platform.color, height: "22px", lineHeight: "22px", padding: "0 7px", fontSize: "11px" }}
                  >
                    {platform.label}
                  </span>
                  <span className={`collab-badge ${item.active ? "is-ok" : ""}`}>
                    {item.active ? "已启用" : "已停用"}
                  </span>
                </div>
                <Button
                  type="button"
                  size="sm"
                  variant={item.active ? "outline" : "default"}
                  disabled={!canWrite || busy}
                  onClick={() => { void toggleInstallation(item); }}
                >
                  {item.active ? "停用渠道" : "启用渠道"}
                </Button>
              </div>
              <div className="collab-card-body">
                <dl className="collab-kv">
                  <div className="collab-kv-row"><dt>安装 ID</dt><dd><code>{item.id}</code></dd></div>
                  <div className="collab-kv-row"><dt>租户 / 账号</dt><dd><code>{item.tenantId}</code> · <code>{item.accountId}</code>（修订 {item.revision}）</dd></div>
                </dl>

                {inbound.length > 0 && (
                  <div className="collab-field">
                    <span className="collab-hint">消息接收与同步</span>
                    <div className="collab-channel-cap-grid">
                      {inbound.map(([feature, state]) => (
                        <div key={feature} className="collab-cap-chip">
                          <span title={channelFeatureLabels[feature] ?? feature}>{channelFeatureLabels[feature] ?? feature}</span>
                          <span className={`collab-cap-state is-${state}`}>{capabilityStateLabels[state] ?? state}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {outbound.length > 0 && (
                  <div className="collab-field">
                    <span className="collab-hint">外发与群组能力</span>
                    <div className="collab-channel-cap-grid">
                      {outbound.map(([feature, state]) => (
                        <div key={feature} className="collab-cap-chip">
                          <span title={channelFeatureLabels[feature] ?? feature}>{channelFeatureLabels[feature] ?? feature}</span>
                          <span className={`collab-cap-state is-${state}`}>{capabilityStateLabels[state] ?? state}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {(() => {
                  const itemBindings = bindings.filter(b => b.installationId === item.id);
                  if (!itemBindings.length) return null;
                  return (
                    <div className="collab-field">
                      <div className="collab-field-head">
                        <span className="collab-hint">已绑定的外部群组 / 端点</span>
                        <span className="collab-counter">{itemBindings.length} 项</span>
                      </div>
                      <div className="collab-list">
                        {itemBindings.map(entry => (
                          <div key={entry.id} className="collab-list-row">
                            <div className="collab-list-row-main">
                              <div className="collab-list-row-title">
                                <strong>{entry.kind === "direct" ? "私聊" : "群聊"} · {entry.roomId}</strong>
                                {entry.inbound && <span className="collab-badge is-ok">收消息</span>}
                                {entry.outbound && <span className="collab-badge is-info">发消息</span>}
                              </div>
                              <span className="collab-list-row-sub">
                                协作会话：<code>{entry.conversationId}</code>
                                {entry.threadId ? ` · 话题 ${entry.threadId}` : ""}
                              </span>
                            </div>
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={!canWrite || busy}
                              onClick={() => { void unbindEndpoint(entry); }}
                            >
                              解除绑定
                            </Button>
                          </div>
                        ))}
                      </div>
                    </div>
                  );
                })()}
              </div>
            </section>
          );
        })}
        <p className="collab-hint">会话与平台端点的绑定由渠道适配器建立；实际外发状态以消息投递回执为准。</p>
      </div>
    );
  }

  function renderBody(): ReactNode {
    if (screen === "role") return renderRoleEditor();
    if (mode === "create") return renderCreate();
    if (mode === "invite") return renderInvite();
    if (mode === "roles") return renderRoles();
    if (mode === "project") return renderProject();
    return renderChannels();
  }

  const isWide = screen === "role" || mode === "roles" || mode === "channels";

  return (
    <Dialog open onOpenChange={next => { if (!next) onClose(); }}>
      <DialogContent className={`collab-dialog${isWide ? " is-wide" : ""}`}>
        <DialogHeader className="collab-dialog-header">
          <div className="collab-dialog-header-row">
            <span className="collab-dialog-header-icon">{headerIcon}</span>
            <DialogTitle>{heading}</DialogTitle>
          </div>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>

        {screen === "role" && draft && (
          <div className="collab-tabs" role="tablist" aria-label="角色配置分区">
            <button
              type="button"
              role="tab"
              className="collab-tab-btn"
              aria-selected={roleTab === "basic"}
              onClick={() => setRoleTab("basic")}
            >
              <Bot size={13} aria-hidden="true" />
              <span>基础与提示词</span>
            </button>
            <button
              type="button"
              role="tab"
              className="collab-tab-btn"
              aria-selected={roleTab === "model"}
              onClick={() => setRoleTab("model")}
            >
              <Cpu size={13} aria-hidden="true" />
              <span>模型与推理</span>
              <span className="collab-tab-pill">{draft.modelId ? "指定" : "默认"}</span>
            </button>
            <button
              type="button"
              role="tab"
              className="collab-tab-btn"
              aria-selected={roleTab === "tools"}
              onClick={() => setRoleTab("tools")}
            >
              <Wrench size={13} aria-hidden="true" />
              <span>工具与权限</span>
              <span className="collab-tab-pill">
                {draft.inheritTools ? "继承" : `${draft.tools.length} 项`}
              </span>
            </button>
          </div>
        )}

        <div className="collab-dialog-body">
          {!canWrite && (
            <div className="collab-callout" role="status">
              <Info aria-hidden="true" />
              <span>当前身份对该工作区为只读权限，仅可查看配置。</span>
            </div>
          )}
          {loadError ? (
            <div className="collab-callout is-danger" role="alert">
              <AlertCircle aria-hidden="true" />
              <div style={{ display: "grid", gap: "8px", flex: 1 }}>
                <span>{loadError}</span>
                <div>
                  <Button type="button" size="sm" variant="outline" onClick={() => setReload(value => value + 1)}>
                    重新读取
                  </Button>
                </div>
              </div>
            </div>
          ) : loading ? (
            <p className="collab-hint" role="status">正在读取配置…</p>
          ) : (
            renderBody()
          )}
          {actionError && (
            <div className="collab-callout is-danger" role="alert">
              <AlertCircle aria-hidden="true" />
              <span>{actionError}</span>
            </div>
          )}
        </div>

        <DialogFooter className="collab-dialog-footer">
          <Button
            type="button"
            variant="ghost"
            disabled={busy}
            onClick={screen === "role" ? backToMain : onClose}
          >
            {screen === "role" ? "返回" : mode === "project" || mode === "channels" || mode === "roles" ? "关闭" : "取消"}
          </Button>
          {screen === "role" && draft && (
            <Button type="button" disabled={!canWrite || busy} onClick={() => { void saveRole(); }}>
              {busy ? "保存中…" : "保存角色"}
            </Button>
          )}
          {screen === "main" && mode === "create" && (
            <Button type="button" disabled={!canWrite || busy || loading} onClick={() => { void createConversation(); }}>
              {busy ? "创建中…" : "创建会话"}
            </Button>
          )}
          {screen === "main" && mode === "invite" && conversation?.kind !== "direct" && (
            <Button type="button" disabled={!canWrite || busy || loading} onClick={() => { void inviteMembers(); }}>
              {busy ? "邀请中…" : "邀请所选成员"}
            </Button>
          )}
          {screen === "main" && mode === "roles" && (
            <Button type="button" disabled={!canWrite || busy} onClick={openNewRole}>
              <Plus aria-hidden="true" />
              新建角色
            </Button>
          )}
          {screen === "main" && mode === "project" && (
            <Button
              type="button"
              disabled={!canWrite || busy || loading || !environment || modeDraft === environment.mode}
              onClick={() => { void saveEnvironment(); }}
            >
              {busy ? "保存中…" : "保存环境"}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
