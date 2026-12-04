export type Conversation = {
  id: string; workspace_id: string; title: string; kind: "group" | "direct";
  project_id: string | null; owner_id: string; revision: number; visibility_revision: number;
  event_seq: number; message_seq: number;
};
export type Member = { participant: { kind: string; id: string }; status: string; role: string };
export type Role = { configuration: { name: string; agent: { agent_id: string } } };
export type Delivery = { id: string; message_id: string; target: { agent_id: string }; status: string; reply_message_id: string | null };
export type Message = {
  id: string; seq: number; sender: { kind: string; id: string }; content: { kind: string; text?: string | null; artifact?: { name: string }; target?: "all_agents" | { id: string } }[];
  audience: { agent_ids: string[]; rejected: { agent_id: string; code: string }[] };
};
export type Destination = { id: string; name: string };
export type Mention = Destination & { token: string };

export const allAgents: Mention = { id: "", name: "全体成员", token: "@全体成员" };
export const deliveryLabels: Record<string, string> = {
  queued: "排队中", held: "已暂停", running: "执行中", waiting_input: "等待审批或输入", waiting_child: "等待子代理", waiting_resource: "等待资源", completed: "已完成", cancelled: "已停止", failed: "执行失败",
};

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

export function messageIntent(text: string, kind: Conversation["kind"], mentions: Mention[], members: Destination[], request_key: string) {
  const tokens = new Set(mentions.filter(item => {
    if (item.id && !members.some(member => member.id === item.id && member.name === item.name)) return false;
    const escaped = item.token.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return new RegExp(`(^|\\s)${escaped}(?=\\s|$)`, "u").test(text);
  }).map(item => item.id));
  const agent_ids = [...tokens].filter(Boolean);
  const audience = kind === "direct" ? { kind: "none" }
    : tokens.has("") ? { kind: "all_agents" }
    : agent_ids.length ? { kind: "agents", agent_ids } : { kind: "none" };
  return { request_key, content: [{ kind: "text", text }], audience };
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
