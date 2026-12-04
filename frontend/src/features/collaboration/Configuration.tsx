/**
 * 正式协作配置弹窗（S7b）：角色、会话创建与邀请、项目执行环境、消息渠道。
 *
 * 所有显示项都来自已有协作、执行环境与渠道接口；读取不到的记录不在此推断。
 * 组件挂载即打开；卸载时中止读取，未完成的写入响应也会被丢弃。
 */
import { useEffect, useRef, useState, type ReactNode } from "react";

import { object, request, RequestError } from "../../api";
import { Button } from "../../components/ui/button";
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
import { roomPath, workspacePath } from "./contracts";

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
  return { kind: participant.kind, id: participant.id, status: String(value.status), role: String(value.role) };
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
  invalid_input: "输入不符合接口要求",
  not_found: "未找到记录",
};

function reasonOf(error: unknown): string {
  if (error instanceof RequestError) return reasonLabels[error.code] ?? chatReason(error);
  return error instanceof Error && error.message ? error.message : chatReason(error);
}

const agentStatusLabels: Record<AgentStatus, string> = { active: "可用", paused: "已暂停", archived: "已归档" };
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
const capabilityStateLabels: Record<string, string> = {
  supported: "支持", unsupported: "不支持", permission_required: "需要授权", unknown: "未知",
};

const environmentMode = (value: string): EnvironmentMode =>
  value === "sandbox" ? "sandbox" : value === "development" ? "development" : "auto";
const agentStatus = (value: string): AgentStatus =>
  value === "paused" ? "paused" : value === "archived" ? "archived" : "active";

interface RoleDraft {
  mode: "create" | "edit";
  agentId: string;
  name: string;
  prompt: string;
  modelId: string | null;
  levelId: string | null;
  inheritTools: boolean;
  tools: string[];
  mayDelegate: boolean;
  status: AgentStatus;
  original: AgentRecord | null;
}

type Screen = "main" | "role";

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
  const [installations, setInstallations] = useState<InstallationRecordView[]>([]);
  const [environment, setEnvironment] = useState<EnvironmentPreference | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [reload, setReload] = useState(0);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);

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
    setInstallations([]);
    setEnvironment(null);
    void (async () => {
      try {
        if (mode === "create") {
          const [agentList, projectList] = await Promise.all([
            loadAgents(apiKey, workspace, controller.signal),
            get("/v2/me/sandbox/projects?offset=0&limit=100").then(raw => parseProjectsPage(raw).items).catch(error => {
              if (error instanceof RequestError && error.code === "sandbox_management_unavailable") return null;
              throw error;
            }),
          ]);
          if (!current()) return;
          setAgents(agentList);
          setProjects(projectList ?? []);
          setProjectsUnavailable(projectList === null);
        } else if (mode === "invite") {
          const [agentList, roomRaw, memberRaw] = await Promise.all([
            loadAgents(apiKey, workspace, controller.signal),
            get(roomPath(workspace, roomId)),
            get(`${roomPath(workspace, roomId)}/members`),
          ]);
          if (!current()) return;
          setAgents(agentList);
          setConversation(parseConversation(roomRaw));
          setMembers(parseMembers(memberRaw));
        } else if (mode === "roles") {
          const agentList = await loadAgents(apiKey, workspace, controller.signal);
          if (!current()) return;
          setAgents(agentList);
        } else if (mode === "project") {
          const room = parseConversation(await get(roomPath(workspace, roomId)));
          if (!current()) return;
          setConversation(room);
          if (room.projectId) {
            const base = `/v2/workspaces/${encodeURIComponent(workspace)}/projects/${encodeURIComponent(room.projectId)}`;
            const [environmentRaw, projectPage] = await Promise.all([
              get(`${base}/execution-environment`),
              get("/v2/me/sandbox/projects?offset=0&limit=100"),
            ]);
            if (!current()) return;
            setEnvironment(parseEnvironment(environmentRaw));
            setProjects(parseProjectsPage(projectPage).items);
          }
        } else {
          const raw = await get(`/v3/channels/installations?workspace_id=${encodeURIComponent(workspace)}`);
          if (!current()) return;
          setInstallations(parseInstallations(raw));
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

  // 模型目录：优先使用共享网关上下文；未挂载 Provider 时读取同一真实接口。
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
  useEffect(() => {
    if (screen !== "role") return;
    const controller = new AbortController();
    let alive = true;
    setCatalog({ status: "loading", groups: [], error: "" });
    void loadToolCatalog(apiKey, controller.signal)
      .then(groups => { if (alive) setCatalog({ status: "ready", groups, error: "" }); })
      .catch(error => { if (alive) setCatalog({ status: "error", groups: [], error: reasonOf(error) }); });
    return () => { alive = false; controller.abort(); };
  }, [screen, apiKey]);

  // ---- 会话创建 -----------------------------------------------------------
  const [kind, setKind] = useState<ConversationKind>("group");
  const [title, setTitle] = useState("");
  const [projectId, setProjectId] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [conversationId] = useState(() => `conversation-${crypto.randomUUID()}`);

  // ---- 邀请 ---------------------------------------------------------------
  const [inviteSelected, setInviteSelected] = useState<Set<string>>(new Set());

  // ---- 项目环境 -----------------------------------------------------------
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
      modelId: null,
      levelId: null,
      inheritTools: true,
      tools: [],
      mayDelegate: false,
      status: "active",
      original: null,
    });
    setActionError("");
    setScreen("role");
  }

  function openRole(agent: AgentRecord) {
    setDraft({
      mode: "edit",
      agentId: agent.agentId,
      name: agent.name,
      prompt: agent.rolePrompt,
      modelId: agent.modelSelection ? modelKey(agent.modelSelection.gateway_id, agent.modelSelection.model_id) : null,
      levelId: agent.modelSelection?.reasoning_level ?? null,
      inheritTools: agent.tools === null,
      tools: agent.tools ?? [],
      mayDelegate: agent.mayDelegate,
      status: agent.status,
      original: agent,
    });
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
    if (value === "direct") setSelected(current => new Set([...current].slice(0, 1)));
  }

  async function createConversation() {
    if (!canWrite) return;
    const name = title.trim();
    if (!name) { setActionError("请输入会话名称。"); return; }
    if (kind === "direct" && selected.size !== 1) { setActionError("私聊只能选择一个成员。"); return; }
    if (kind === "group" && selected.size === 0) { setActionError("至少选择一个成员。"); return; }
    await run(async () => {
      const raw = await request(`${workspacePath(workspace)}/conversations`, apiKey, {
        conversation_id: conversationId,
        conversation: {
          kind,
          title: name,
          participants: [...selected].map(id => ({ kind: "agent", id })),
          project_id: projectsUnavailable ? null : projectId || null,
        },
      });
      const room = parseConversation(raw);
      if (!mounted()) return;
      onChanged(room.id);
      onClose();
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
      // 保留原始错误提示，由调用方展示。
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
    if (!name) { setActionError("请输入角色名称。"); return; }
    if (!prompt) { setActionError("请填写角色提示词。"); return; }
    if (agents.some(agent => agent.agentId !== draft.agentId && agent.name === name)) {
      setActionError("角色名称已存在，请使用其他名称。");
      return;
    }
    if (draft.modelId && !models.some(model => model.id === draft.modelId)) {
      setActionError("所选模型已从网关配置移除，请重新选择或改为跟随账号模型。");
      return;
    }
    let wire: WireSelection | null;
    try {
      wire = toWireSelection({ modelId: draft.modelId, levelId: draft.levelId }, models);
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "所选模型无效。");
      return;
    }
    const configuration = {
      name,
      role_prompt: prompt,
      model_selection: wire,
      tools: draft.inheritTools ? null : [...draft.tools],
      may_delegate: draft.mayDelegate,
    };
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

  const heading = screen === "role"
    ? (draft?.mode === "edit" ? `${draft.original?.name ?? "角色"} · 角色配置` : "新建角色")
    : mode === "create" ? "新建会话"
      : mode === "invite" ? "邀请成员"
        : mode === "roles" ? "角色与能力"
          : mode === "project" ? "共享项目" : "消息渠道";

  const description = screen === "role"
    ? "提示词、模型、档位与工具上限；保存后创建新版本，之后的运行使用新版本。"
    : mode === "create" ? "选定成员后开始协作。每个成员保留独立的执行与子代理。"
      : mode === "invite" ? "新增成员只获得当前会话明确授予的上下文与能力。"
        : mode === "roles" ? "名称只说明分工；模型与工具上限不能扩大来源授权。"
          : mode === "project" ? "项目决定执行环境；环境选择不影响模型与角色名称。"
            : "查看渠道接收范围与外发能力；这里不会向平台发送消息。";

  function renderMembers() {
    if (!members.length) return null;
    return <section>
      <h3>当前成员</h3>
      <ul>
        {members.map(member => <li key={`${member.kind}:${member.id}`}>
          <span>{member.kind === "human"
            ? "本地账号"
            : agents.find(agent => agent.agentId === member.id)?.name ?? member.id}</span>
          <span>{member.role === "manager"
            ? "管理员"
            : member.status === "left" ? "已离开"
              : member.status === "paused" ? "已暂停" : "成员"}</span>
        </li>)}
      </ul>
    </section>;
  }

  function renderCreate(): ReactNode {
    return <div className="collaboration-fields">
      <div>
        <Label htmlFor="collaboration-kind">会话类型</Label>
        <select id="collaboration-kind" value={kind} disabled={!canWrite || busy}
          onChange={event => chooseKind(event.target.value === "direct" ? "direct" : "group")}>
          <option value="group">群聊</option>
          <option value="direct">私聊</option>
        </select>
      </div>
      <div>
        <Label htmlFor="collaboration-title">名称</Label>
        <Input id="collaboration-title" maxLength={256} value={title} disabled={!canWrite || busy}
          placeholder="例如：文档检查" onChange={event => setTitle(event.target.value)} />
      </div>
      <div>
        <Label htmlFor="collaboration-project">关联项目</Label>
        <select id="collaboration-project" value={projectsUnavailable ? "" : projectId} disabled={!canWrite || busy || projectsUnavailable}
          onChange={event => setProjectId(event.target.value)}>
          <option value="">不关联项目</option>
          {projects.map(project => <option key={project.project_id} value={project.project_id}>{project.title}</option>)}
        </select>
        <p>{projectsUnavailable ? "当前未启用项目管理，可以创建不关联项目的会话。" : "不关联时，成员不会继承账号的默认项目。"}</p>
      </div>
      <section>
        <div>
          <h3>选择成员</h3>
          <Button type="button" size="sm" variant="ghost" disabled={!canWrite || busy} onClick={openNewRole}>新建角色</Button>
        </div>
        {availableAgents.length === 0
          ? <p>还没有可用的角色。先新建一个角色，再创建会话。</p>
          : availableAgents.map(agent => <label key={agent.agentId}>
            <input
              type={kind === "direct" ? "radio" : "checkbox"}
              name="collaboration-member"
              checked={selected.has(agent.agentId)}
              disabled={!canWrite || busy || agent.status === "paused"}
              onChange={() => toggleMember(agent.agentId)}
            />
            <span>{agent.name}</span>
            {agent.status === "paused" && <span>{agentStatusLabels.paused}</span>}
          </label>)}
        {kind === "direct" && <p>私聊只能选择一个成员。</p>}
      </section>
    </div>;
  }

  function renderInvite(): ReactNode {
    if (!conversation) return null;
    if (conversation.kind === "direct") {
      return <div className="collaboration-fields">
        <p>这段私聊固定为与一位成员的对话，不能再加入其他成员。需要多人协作时请新建群聊。</p>
        {renderMembers()}
      </div>;
    }
    return <div className="collaboration-fields">
      <section>
        <div>
          <h3>已有角色</h3>
          <Button type="button" size="sm" variant="ghost" disabled={!canWrite || busy} onClick={openNewRole}>新建角色</Button>
        </div>
        {inviteCandidates.length === 0
          ? <p>所有可用角色都已在当前会话中。</p>
          : inviteCandidates.map(agent => <label key={agent.agentId}>
            <input
              type="checkbox"
              checked={inviteSelected.has(agent.agentId)}
              disabled={!canWrite || busy || agent.status === "paused"}
              onChange={() => setInviteSelected(current => {
                const next = new Set(current);
                if (next.has(agent.agentId)) next.delete(agent.agentId);
                else next.add(agent.agentId);
                return next;
              })}
            />
            <span>{agent.name}</span>
            {agent.status === "paused" && <span>{agentStatusLabels.paused}</span>}
          </label>)}
      </section>
      {renderMembers()}
    </div>;
  }

  function renderRoles(): ReactNode {
    return <div className="collaboration-fields">
      {agents.length === 0
        ? <p>还没有角色。新建角色后可以邀请到会话。</p>
        : <ul>
          {agents.map(agent => <li key={agent.agentId}>
            <div>
              <strong>{agent.name}</strong>
              <p>
                {agentStatusLabels[agent.status]} · v{agent.version} ·{" "}
                {agent.modelSelection
                  ? `${agent.modelSelection.gateway_id} / ${agent.modelSelection.model_id}`
                  : "跟随账号模型"}
              </p>
            </div>
            <Button type="button" size="sm" variant="ghost" disabled={!canWrite || busy}
              onClick={() => openRole(agent)}>编辑</Button>
          </li>)}
        </ul>}
    </div>;
  }

  function renderRoleEditor(): ReactNode {
    if (!draft) return null;
    const selectedModel = draft.modelId ? models.find(model => model.id === draft.modelId) : undefined;
    const modelRemoved = !!draft.modelId && !selectedModel;
    const catalogNames = new Set(catalog.groups.flatMap(group => group.names));
    const extraTools = draft.tools.filter(name => !catalogNames.has(name));
    return <div className="collaboration-fields">
      <div>
        <Label htmlFor="collaboration-role-name">角色名称</Label>
        <Input id="collaboration-role-name" maxLength={128} value={draft.name} disabled={!canWrite || busy}
          onChange={event => patch({ name: event.target.value })} />
      </div>
      <div>
        <Label htmlFor="collaboration-role-prompt">角色提示词</Label>
        <Textarea id="collaboration-role-prompt" maxLength={262144} rows={6} value={draft.prompt}
          disabled={!canWrite || busy} onChange={event => patch({ prompt: event.target.value })} />
        <p>{Array.from(draft.prompt).length} / 262144 字符 · 保存用于之后的运行。</p>
      </div>
      <div>
        <Label htmlFor="collaboration-role-model">模型</Label>
        <select id="collaboration-role-model" value={draft.modelId ?? ""}
          disabled={!canWrite || busy || modelsLoading}
          onChange={event => patch({ modelId: event.target.value || null, levelId: null })}>
          <option value="">跟随账号模型</option>
          {modelRemoved && draft.modelId && <option value={draft.modelId}>已移除：{draft.modelId}</option>}
          {models.map(model => <option key={model.id} value={model.id}>{model.displayName} · {model.gatewayId}</option>)}
        </select>
        {modelRemoved && <p role="alert">这个模型已不在账号网关配置中，保存前请重新选择或改为跟随账号模型。</p>}
        {ownGatewayError && !gateway && <p role="alert">无法读取模型目录：{ownGatewayError}</p>}
        <p>目录来自账号网关配置记录；角色不保存密钥。</p>
      </div>
      <div>
        <Label htmlFor="collaboration-role-level">思考档位</Label>
        <select id="collaboration-role-level" value={draft.levelId ?? ""}
          disabled={!canWrite || busy || !selectedModel || selectedModel.levels.length <= 1}
          onChange={event => patch({ levelId: event.target.value || null })}>
          <option value="">跟随模型默认</option>
          {(selectedModel?.levels ?? []).map(level => <option key={level.id} value={level.id}>{level.label}</option>)}
        </select>
      </div>
      <section>
        <h3>工具上限</h3>
        <label>
          <input type="checkbox" checked={draft.inheritTools} disabled={!canWrite || busy}
            onChange={event => patch({ inheritTools: event.target.checked })} />
          <span>不额外收窄来源授权</span>
        </label>
        <p>关闭继承且不勾选工具，表示不允许模型工具。实际工具仍由环境、来源与审批决定。</p>
        {catalog.status === "loading" && <p role="status">正在读取工具目录…</p>}
        {catalog.status === "error" && <p role="alert">无法读取工具目录：{catalog.error}</p>}
        {catalog.status === "ready" && catalog.groups.map(group => <details key={group.label}>
          <summary>{group.label} · {group.names.length} 项</summary>
          {group.names.map(name => <label key={name}>
            <input type="checkbox" checked={draft.tools.includes(name)}
              disabled={!canWrite || busy || draft.inheritTools} onChange={() => toggleTool(name)} />
            <code>{name}</code>
          </label>)}
        </details>)}
        {extraTools.length > 0 && <details>
          <summary>当前配置中的其他工具 · {extraTools.length} 项</summary>
          {extraTools.map(name => <label key={name}>
            <input type="checkbox" checked={draft.tools.includes(name)}
              disabled={!canWrite || busy || draft.inheritTools} onChange={() => toggleTool(name)} />
            <code>{name}</code>
          </label>)}
        </details>}
      </section>
      <label>
        <input type="checkbox" checked={draft.mayDelegate} disabled={!canWrite || busy}
          onChange={event => patch({ mayDelegate: event.target.checked })} />
        <span>允许派生自己的子代理</span>
      </label>
      {draft.mode === "edit" && <div>
        <Label htmlFor="collaboration-role-status">状态</Label>
        <select id="collaboration-role-status" value={draft.status} disabled={!canWrite || busy}
          onChange={event => patch({ status: agentStatus(event.target.value) })}>
          <option value="active">可用</option>
          <option value="paused">暂停</option>
          <option value="archived">归档</option>
        </select>
      </div>}
    </div>;
  }

  function renderProject(): ReactNode {
    if (!conversation) return null;
    if (!conversation.projectId) {
      return <div className="collaboration-fields">
        <p>这段会话没有关联项目。项目在创建会话时选择；已有会话不能追加项目关联。</p>
      </div>;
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
    return <div className="collaboration-fields">
      <dl>
        <div><dt>项目</dt><dd>{projectTitle}</dd></div>
        <div><dt>项目 ID</dt><dd><code>{conversation.projectId}</code></dd></div>
      </dl>
      <div>
        <Label htmlFor="collaboration-environment-mode">执行环境</Label>
        <select id="collaboration-environment-mode" value={modeDraft} disabled={!canWrite || busy}
          onChange={event => setModeDraft(environmentMode(event.target.value))}>
          <option value="auto">自动（按项目准备情况）</option>
          <option value="sandbox">脚本沙箱</option>
          <option value="development">开发工作区</option>
        </select>
        <p>环境由项目与执行配置决定，不由角色名称或模型选择改变。</p>
      </div>
      {environment && <>
        <dl>
          <div><dt>当前偏好</dt><dd>{environmentModeLabels[environment.mode]}（修订 {environment.revision}）</dd></div>
          {facts.map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}
          {environment.unavailableReason && <div>
            <dt>不可用原因</dt>
            <dd>{reasonLabels[environment.unavailableReason] ?? environment.unavailableReason}</dd>
          </div>}
        </dl>
        <p>保存只改变这个项目的偏好；已经开始的运行保持原来的冻结配置。</p>
      </>}
    </div>;
  }

  function renderChannels(): ReactNode {
    if (!installations.length) {
      return <div className="collaboration-fields">
        <p>这个工作区还没有已注册的消息渠道。渠道安装由对应平台适配器完成；这里只显示已注册渠道的真实能力状态。</p>
      </div>;
    }
    return <div className="collaboration-fields">
      {installations.map(item => <section key={item.id}>
        <div>
          <strong>{item.provider}</strong>
          <span>{item.active ? "已启用" : "已停用"}</span>
        </div>
        <p>租户 {item.tenantId} · 账号 {item.accountId} · 修订 {item.revision}</p>
        <Button type="button" size="sm" variant="ghost" disabled={!canWrite || busy}
          onClick={() => { void toggleInstallation(item); }}>{item.active ? "停用渠道" : "启用渠道"}</Button>
        <table>
          <tbody>
            {item.features.map(([feature, state]) => <tr key={feature}>
              <td>{channelFeatureLabels[feature] ?? feature}</td>
              <td>{capabilityStateLabels[state] ?? state}</td>
            </tr>)}
          </tbody>
        </table>
      </section>)}
      <p>会话与平台端点的绑定由渠道适配器建立；外发结果以投递记录为准。</p>
    </div>;
  }

  function renderBody(): ReactNode {
    if (screen === "role") return renderRoleEditor();
    if (mode === "create") return renderCreate();
    if (mode === "invite") return renderInvite();
    if (mode === "roles") return renderRoles();
    if (mode === "project") return renderProject();
    return renderChannels();
  }

  return <Dialog open onOpenChange={next => { if (!next) onClose(); }}>
    <DialogContent className="collaboration-dialog">
      <DialogHeader>
        <DialogTitle>{heading}</DialogTitle>
        <DialogDescription>{description}</DialogDescription>
      </DialogHeader>
      <div className="collaboration-scroll">
        {!canWrite && <p role="status">当前身份对该工作区只读，只能查看配置。</p>}
        {loadError
          ? <div>
            <p role="alert">{loadError}</p>
            <Button type="button" variant="ghost" onClick={() => setReload(value => value + 1)}>重新读取</Button>
          </div>
          : loading ? <p role="status">正在读取配置…</p> : renderBody()}
        {actionError && <p role="alert">{actionError}</p>}
      </div>
      <DialogFooter>
        <Button type="button" variant="ghost" disabled={busy}
          onClick={screen === "role" ? backToMain : onClose}>
          {screen === "role" ? "返回" : mode === "project" || mode === "channels" || mode === "roles" ? "关闭" : "取消"}
        </Button>
        {screen === "role" && draft && <Button type="button" disabled={!canWrite || busy} onClick={() => { void saveRole(); }}>
          {busy ? "保存中…" : "保存角色"}
        </Button>}
        {screen === "main" && mode === "create" && <Button type="button" disabled={!canWrite || busy || loading}
          onClick={() => { void createConversation(); }}>{busy ? "创建中…" : "创建会话"}</Button>}
        {screen === "main" && mode === "invite" && conversation?.kind !== "direct"
          && <Button type="button" disabled={!canWrite || busy || loading}
            onClick={() => { void inviteMembers(); }}>{busy ? "邀请中…" : "邀请所选成员"}</Button>}
        {screen === "main" && mode === "roles" && <Button type="button" disabled={!canWrite || busy}
          onClick={openNewRole}>新建角色</Button>}
        {screen === "main" && mode === "project" && <Button type="button"
          disabled={!canWrite || busy || loading || !environment || modeDraft === environment.mode}
          onClick={() => { void saveEnvironment(); }}>{busy ? "保存中…" : "保存环境"}</Button>}
      </DialogFooter>
    </DialogContent>
  </Dialog>;
}