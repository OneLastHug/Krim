export type Conversation = {
  id: string;
  workspace_id: string;
  title: string;
  kind: "group" | "direct";
  project_id: string | null;
  owner_id: string;
  revision: number;
  visibility_revision: number;
  event_seq: number;
  message_seq: number;
  /** 可选扩展字段：待后端补充后直接展示，缺失时前端安全降级。 */
  last_message_preview?: string | null;
  last_message_at?: number | null;
  unread_count?: number | null;
  channel_provider?: string | null;
  member_count?: number | null;
};

export type Participant = {
  kind: string;
  id: string;
  installation_id?: string | null;
  display_name?: string | null;
  avatar_url?: string | null;
  platform?: string | null;
};

export type Member = { participant: Participant; status: string; role: string };

export type ParticipantProfile = {
  participant: Participant;
  display_name: string;
  avatar_url?: string | null;
  platform?: string | null;
};

export type ConversationSummary = {
  conversation_id: string;
  member_count: number;
  last_message_preview?: string | null;
  last_message_at?: number | null;
  last_sender_kind?: "human" | "agent" | "external" | null;
  channel_provider?: string | null;
};

export type Topic = {
  id: string;
  conversation_id: string;
  title: string;
  created_at: number;
};

export type SubagentProfileInfo = {
  name: string;
  model: string;
  provider: "sdk_session" | "process";
  workspace: "shared_read_only" | "isolated_write";
  max_depth: number;
  tools: string[] | null;
  structured_output: boolean;
};

export function participantProfileKey(participant: { kind: string; id: string; installation_id?: string | null }): string {
  return participant.kind === "external"
    ? `external:${participant.installation_id ?? ""}:${participant.id}`
    : `${participant.kind}:${participant.id}`;
}

export type Role = {
  configuration: {
    name: string;
    agent: { agent_id: string; version?: number };
    role_prompt?: string;
    avatar_url?: string | null;
  };
  status?: string;
};

export type Delivery = {
  id: string;
  message_id: string;
  target: { agent_id: string };
  status: string;
  reply_message_id: string | null;
  code?: string | null;
  failure_stage?: string | null;
  launch?: { session_id: string; turn_id: string; run_id: string | null } | null;
};

export type MessageOrigin = {
  source: string;
  installation_id?: string | null;
  provider?: string | null;
  external_event_id?: string | null;
  external_message_id?: string | null;
  source_run_id?: string | null;
};

export type Message = {
  id: string;
  request_key?: string;
  topic_id?: string | null;
  seq: number;
  created_at?: number;
  revision?: number;
  reply_to?: string | null;
  sender: Participant;
  origin?: MessageOrigin;
  content: {
    kind: string;
    text?: string | null;
    message_id?: string;
    artifact?: { name: string; media_type?: string; size_bytes?: number };
    target?: "all_agents" | { id: string; kind?: string };
  }[];
  audience: { agent_ids: string[]; rejected: { agent_id: string; code: string }[] };
};

export type Destination = { id: string; name: string; avatarUrl?: string | null };
export type Mention = Destination & { token: string };

export const allAgents: Mention = { id: "", name: "全体成员", token: "@全体成员" };
export const deliveryLabels: Record<string, string> = {
  queued: "排队中",
  held: "已暂停",
  running: "执行中",
  waiting_input: "等待审批或输入",
  waiting_child: "等待子代理",
  waiting_resource: "等待资源",
  completed: "已完成",
  cancelled: "已停止",
  failed: "执行失败",
};

export type PlatformInfo = {
  id: string;
  label: string;
  short: string;
  color: string;
};

const platformCatalog: Record<string, PlatformInfo> = {
  telegram: { id: "telegram", label: "Telegram", short: "TG", color: "#229ED9" },
  whatsapp: { id: "whatsapp", label: "WhatsApp", short: "WA", color: "#25D366" },
  feishu: { id: "feishu", label: "飞书", short: "飞", color: "#00B6A0" },
  lark: { id: "lark", label: "Lark", short: "LK", color: "#00B6A0" },
  discord: { id: "discord", label: "Discord", short: "DC", color: "#5865F2" },
  slack: { id: "slack", label: "Slack", short: "SL", color: "#611F69" },
  wecom: { id: "wecom", label: "企业微信", short: "企", color: "#2B7DE9" },
  wechat: { id: "wechat", label: "微信", short: "微", color: "#07C160" },
  dingtalk: { id: "dingtalk", label: "钉钉", short: "钉", color: "#1677FF" },
  qq: { id: "qq", label: "QQ", short: "QQ", color: "#12B7F5" },
};

export function platformMeta(raw?: string | null): PlatformInfo {
  const key = (raw ?? "").trim().toLowerCase();
  if (key && platformCatalog[key]) return platformCatalog[key]!;
  for (const [id, info] of Object.entries(platformCatalog)) {
    if (key.includes(id)) return info;
  }
  return {
    id: key || "external",
    label: raw?.trim() || "外接平台",
    short: (raw?.trim()[0] ?? "外").toUpperCase(),
    color: "#64748b",
  };
}

export function formatMessageTime(epochSeconds?: number | null): string {
  if (typeof epochSeconds !== "number" || !Number.isFinite(epochSeconds) || epochSeconds <= 0) return "";
  const ms = epochSeconds > 1e12 ? epochSeconds : epochSeconds * 1000;
  const date = new Date(ms);
  const hours = String(date.getHours()).padStart(2, "0");
  const minutes = String(date.getMinutes()).padStart(2, "0");
  return `${hours}:${minutes}`;
}

export function workspacePath(workspace: string) {
  return `/v2/workspaces/${encodeURIComponent(workspace)}/collaboration`;
}

export function roomPath(workspace: string, room: string) {
  return `${workspacePath(workspace)}/conversations/${encodeURIComponent(room)}`;
}

export function readSurface(url: URL): "agent" | "code" {
  return url.searchParams.get("surface") === "agent" ? "agent" : "code";
}

export function selectedRoom(url: URL, workspace: string) {
  return url.searchParams.get("agent_workspace") === workspace ? url.searchParams.get("agent_room") ?? "" : "";
}

const MENTION_BOUNDARY_BEFORE = "(^|[\\s，。！？、；：（）()【】\\[\\]《》\"'“”‘’])";
const MENTION_BOUNDARY_AFTER = "(?=$|[\\s，。！？、；：（）()【】\\[\\]《》\"'“”‘’.,!?;:])";

export function messageIntent(
  text: string,
  kind: Conversation["kind"],
  mentions: Mention[],
  members: Destination[],
  request_key: string,
  topic_id: string | null = null,
) {
  const tokens = new Set<string>();
  const matchesToken = (token: string) => {
    const escaped = token.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return new RegExp(`${MENTION_BOUNDARY_BEFORE}${escaped}${MENTION_BOUNDARY_AFTER}`, "u").test(text);
  };
  for (const item of mentions) {
    if (item.id && !members.some(member => member.id === item.id && member.name === item.name)) continue;
    if (matchesToken(item.token)) tokens.add(item.id);
  }
  // Support typed @全体成员 and unambiguous @name directly (including Chinese punctuation boundaries).
  if (matchesToken(allAgents.token)) tokens.add("");
  const nameCounts = new Map<string, number>();
  for (const member of members) {
    nameCounts.set(member.name, (nameCounts.get(member.name) ?? 0) + 1);
  }
  for (const member of members) {
    if (nameCounts.get(member.name) === 1 && member.name !== allAgents.name) {
      if (matchesToken(`@${member.name}`)) tokens.add(member.id);
    }
    const disambiguated = `@${member.name}（${member.id}）`;
    if (matchesToken(disambiguated)) tokens.add(member.id);
  }
  const agent_ids = [...tokens].filter(Boolean);
  const audience = kind === "direct" ? { kind: "none" }
    : tokens.has("") ? { kind: "all_agents" }
    : agent_ids.length ? { kind: "agents", agent_ids } : { kind: "none" };
  return {
    request_key,
    ...(topic_id ? { topic_id } : {}),
    content: [{ kind: "text", text }],
    audience,
  };
}

export function sortRoomsByActivity(rooms: Conversation[]): Conversation[] {
  return [...rooms].sort((a, b) => {
    const aTime = a.last_message_at ?? 0;
    const bTime = b.last_message_at ?? 0;
    if (bTime !== aTime) return bTime - aTime;
    if (b.event_seq !== a.event_seq) return b.event_seq - a.event_seq;
    return a.id.localeCompare(b.id);
  });
}

export function upsertMessages(current: Message[], updated: Message[]): Message[] {
  const records = new Map(current.map(message => [message.id, message]));
  for (const message of updated) records.set(message.id, message);
  return [...records.values()].sort((a, b) => a.seq - b.seq);
}

export function latestDeliveries(messages: Message[], deliveries: Delivery[]) {
  const sequence = new Map(messages.map(message => [message.id, message.seq]));
  const byMember = new Map<string, Delivery>();
  for (const delivery of deliveries) {
    const previous = byMember.get(delivery.target.agent_id);
    if (!previous || (sequence.get(delivery.message_id) ?? 0) > (sequence.get(previous.message_id) ?? 0)) {
      byMember.set(delivery.target.agent_id, delivery);
    }
  }
  return byMember;
}
