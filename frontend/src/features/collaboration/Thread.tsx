import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ArrowDown, Check, Copy, FileText, PanelRight, SlidersHorizontal, Square, UserPlus } from "lucide-react";
import { object, RequestError, request } from "../../api";
import { chatReason } from "../../lib/copy";
import { Button } from "../../components/ui/button";
import { MessageMarkdown } from "../../components/messages/MessageMarkdown";
import { CollaborationComposer } from "./CollaborationComposer";
import ExecutionDetails, { type ExecutionDrawerTab } from "./ExecutionDetails";
import { ParticipantAvatar, type PresenceTone } from "./ParticipantAvatar";
import {
  allAgents,
  deliveryLabels,
  formatMessageTime,
  latestDeliveries,
  participantProfileKey,
  platformMeta,
  roomPath,
  type Destination,
  type Delivery,
  type Mention,
  type Message,
  type Topic,
} from "./contracts";
import { useRoom } from "./use-collaboration";
import { useRoomApprovals } from "./use-room-approvals";
import "./collaboration.css";

type Props = {
  apiKey: string;
  workspace: string;
  roomId: string;
  canWrite: boolean;
  canApprove: boolean;
  refresh: number;
  currentUserId?: string;
  currentUserName?: string;
  currentUserAvatar?: string | null;
  onInvite: () => void;
  onTrace: (sessionId: string, turnId: string) => void;
};

function presenceTone(memberStatus: string | undefined, deliveryStatus: string | undefined): PresenceTone {
  if (memberStatus === "paused") return "paused";
  if (!deliveryStatus) return "idle";
  if (deliveryStatus === "running" || deliveryStatus === "queued") return "running";
  if (deliveryStatus === "waiting_input" || deliveryStatus === "waiting_child" || deliveryStatus === "waiting_resource" || deliveryStatus === "held") return "waiting";
  if (deliveryStatus === "failed") return "error";
  if (deliveryStatus === "completed") return "ok";
  return "idle";
}

function sameSender(a: Message | undefined, b: Message): boolean {
  if (!a) return false;
  if (b.sender.kind === "agent") return false;
  if (a.sender.kind !== b.sender.kind || a.sender.id !== b.sender.id) return false;
  if ((a.sender.installation_id ?? null) !== (b.sender.installation_id ?? null)) return false;
  if (typeof a.created_at === "number" && typeof b.created_at === "number") {
    return Math.abs(b.created_at - a.created_at) <= 180;
  }
  return false;
}

const rejectedReasons = new Map<string, string>([
  ["not_member", "已不在会话"],
  ["agent_unavailable", "成员不可用"],
  ["permission_denied", "无权唤醒"],
]);

const failureStages: Record<string, string> = {
  workspace_binding: "工作区解析或绑定阶段",
  execution_admission: "执行准入阶段",
  workspace_preparation: "工作区准备阶段",
  tool_authorization: "工具授权阶段",
  tool_execution: "工具执行阶段",
  model_execution: "模型请求阶段",
  workspace_planning: "自动工作区规划阶段",
  resource_conflict: "项目资源占用阶段",
};

const failureReasons: Record<string, string> = {
  workspace_contract_required: "工作区模式或准备条件尚未满足",
  permission_denied: "授权检查未通过",
  project_readonly: "当前项目仅允许读取",
  environment_not_ready: "开发环境尚未就绪",
  environment_project_not_ready: "项目环境尚未准备",
  environment_binding_changed: "执行环境绑定已变化",
  source_changed: "原始用户指令已变化，请核对当前任务与基线",
  workspace_unavailable: "工作区或基线当前不可用",
  execution_unknown: "准备结果未确认，需先核实",
  revision_conflict: "配置已更新，本次未执行",
  step_limit: "已达到本轮步骤预算",
  provider_http_error: "模型请求失败",
  work_mode_selection_required: "规划尚未完成，任务执行尚未开始",
  workspace_initialization_failed: "工作区初始化未能启动",
  project_service_running: "项目常驻服务占用工作区，请先停止对应服务",
};

export default function CollaborationThread({
  apiKey,
  workspace,
  roomId,
  canWrite,
  canApprove,
  refresh,
  currentUserId,
  currentUserName,
  currentUserAvatar,
  onInvite,
  onTrace,
}: Props) {
  const [updates, setUpdates] = useState(0);
  const [topics, setTopics] = useState<Topic[]>([]);
  const [selectedTopicId, setSelectedTopicId] = useState("");
  const [topicFormOpen, setTopicFormOpen] = useState(false);
  const [topicTitle, setTopicTitle] = useState("");
  const [topicBusy, setTopicBusy] = useState(false);
  const { thread, error } = useRoom(apiKey, workspace, roomId, refresh + updates, selectedTopicId || null);
  const [memberId, setMemberId] = useState("");
  const [selectedDeliveryId, setSelectedDeliveryId] = useState("");
  const [drawerTab, setDrawerTab] = useState<ExecutionDrawerTab>("status");
  const [actionError, setActionError] = useState("");
  const [stoppingAll, setStoppingAll] = useState(false);
  const [retrying, setRetrying] = useState<string[]>([]);
  const [retried, setRetried] = useState<string[]>([]);
  const retryFlights = useRef(new Set<string>());
  const [copiedId, setCopiedId] = useState("");
  const [atBottom, setAtBottom] = useState(true);
  const mounted = useRef(false);
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);

  useEffect(() => {
    if (!workspace || !roomId) return;
    const ctrl = new AbortController();
    setTopics([]);
    setSelectedTopicId("");
    void request(`${roomPath(workspace, roomId)}/topics`, apiKey, undefined, ctrl.signal)
      .then(raw => {
        const value = object(raw);
        if (!Array.isArray(value.items)) return;
        const next = value.items.filter((item): item is Topic =>
          typeof item === "object" && item !== null
          && typeof (item as Topic).id === "string"
          && typeof (item as Topic).title === "string"
          && typeof (item as Topic).conversation_id === "string"
          && typeof (item as Topic).created_at === "number",
        );
        if (!ctrl.signal.aborted) setTopics(next);
      })
      .catch(() => undefined);
    return () => ctrl.abort();
  }, [apiKey, workspace, roomId]);

  const openMember = useCallback((id: string, deliveryId = "", tab?: ExecutionDrawerTab) => {
    setSelectedDeliveryId(deliveryId);
    setMemberId(id);
    if (tab) setDrawerTab(tab);
  }, []);

  const bumpUpdates = useCallback(() => setUpdates(value => value + 1), []);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useLayoutEffect(() => {
    if (scroll.current && follow.current) {
      scroll.current.scrollTop = scroll.current.scrollHeight;
    }
  }, [thread?.messages]);

  const copyMarkdown = useCallback(async (value: string) => {
    try { await navigator.clipboard.writeText(value); return true; } catch { return false; }
  }, []);

  const room = thread?.room;
  const members = thread?.members ?? [];
  const messages = thread?.messages ?? [];
  const roles = thread?.roles ?? [];
  const deliveries = thread?.deliveries ?? [];
  const profiles = thread?.profiles;

  const roleById = useMemo(
    () => new Map(roles.map(role => [role.configuration.agent.agent_id, role])),
    [roles],
  );
  const memberByKey = useMemo(
    () => new Map(members.map(member => [participantProfileKey(member.participant), member])),
    [members],
  );

  const roleName = useCallback((id: string) => (
    roleById.get(id)?.configuration.name
    ?? profiles?.get(participantProfileKey({ kind: "agent", id }))?.display_name
    ?? id
  ), [roleById, profiles]);

  const roleAvatar = useCallback((id: string) => (
    roleById.get(id)?.configuration.avatar_url
    ?? profiles?.get(participantProfileKey({ kind: "agent", id }))?.avatar_url
    ?? null
  ), [roleById, profiles]);

  const agents: Destination[] = useMemo(() => members
    .filter(member => member.participant.kind === "agent" && member.status !== "left")
    .map(member => ({
      id: member.participant.id,
      name: roleName(member.participant.id),
      avatarUrl: member.participant.avatar_url ?? roleAvatar(member.participant.id),
    })), [members, roleName, roleAvatar]);

  const choices: Mention[] = useMemo(() => [
    allAgents,
    ...agents.map(agent => ({
      ...agent,
      token: `@${agent.name}${agent.name === "全体成员" || agents.filter(other => other.name === agent.name).length > 1 ? `（${agent.id}）` : ""}`,
    })),
  ], [agents]);

  const activity = useMemo(() => latestDeliveries(messages, deliveries), [messages, deliveries]);

  // Pre-index deliveries for O(1) lookup per message (F-P2).
  const failedDeliveriesByMessageId = useMemo(() => {
    const map = new Map<string, Delivery[]>();
    for (const d of deliveries) {
      if (!["failed", "cancelled"].includes(d.status)) continue;
      const bucket = map.get(d.message_id);
      if (bucket) bucket.push(d);
      else map.set(d.message_id, [d]);
    }
    return map;
  }, [deliveries]);

  const replyDeliveryByKey = useMemo(() => {
    const map = new Map<string, string>();
    for (const d of deliveries) {
      if (d.reply_message_id) {
        map.set(`${d.target.agent_id}:${d.reply_message_id}`, d.id);
      }
    }
    return map;
  }, [deliveries]);

  const activeDeliveries = useMemo(
    () => deliveries.filter(delivery =>
      !delivery.id.startsWith("peer-notice-")
      && ["queued", "running", "held", "waiting_input", "waiting_child", "waiting_resource"].includes(delivery.status),
    ),
    [deliveries],
  );

  const messagePreviews = useMemo(() => {
    const map: Record<string, { text: string; createdAt?: number | null }> = {};
    for (const msg of messages) {
      const text = msg.content
        .map(part => (part.kind === "text" ? (part.text ?? "") : part.kind === "artifact" && part.artifact?.name ? `[附件 ${part.artifact.name}]` : ""))
        .join(" ")
        .replace(/\s+/g, " ")
        .trim();
      map[msg.id] = { text, createdAt: msg.created_at ?? null };
    }
    return map;
  }, [messages]);

  const roomApprovals = useRoomApprovals({
    apiKey,
    workspace,
    deliveries,
    roleName,
    onMutated: bumpUpdates,
  });

  const handleSent = useCallback(() => {
    follow.current = true;
    setAtBottom(true);
    setActionError("");
    bumpUpdates();
  }, [bumpUpdates]);

  if (!thread || !room) {
    return (
      <div className="capability-page" role="status">
        {error || "正在读取协作会话…"}
      </div>
    );
  }

  const currentMember = agents.find(agent => agent.id === memberId);
  const liveRows = [...roomApprovals.liveSummaries.values()];

  async function retryDelivery(message: Message, delivery: Delivery) {
    if (!canWrite || delivery.id.startsWith("peer-notice-") || retryFlights.current.has(delivery.id) || retried.includes(delivery.id)) return;
    retryFlights.current.add(delivery.id); setRetrying(value => [...value, delivery.id]); setActionError("");
    const prefix = `retry.${delivery.id}.`;
    const rejectedAttempt = currentUserId ? [...messages].reverse().find(item =>
      item.sender.kind === "human" && item.sender.id === currentUserId && item.request_key?.startsWith(prefix)
      && item.audience.rejected.some(value => value.agent_id === delivery.target.agent_id)) : undefined;
    try {
      const accepted = object(await request(`${roomPath(workspace, roomId)}/messages`, apiKey, {
        request_key: prefix + (rejectedAttempt?.id ?? "first"),
        topic_id: message.topic_id ?? null,
        content: [
          { kind: "text", text: "请按当前有效工作模式和权限重试引用的任务，保持原任务范围，完成后定向报告结果。" },
          { kind: "quote", message_id: message.id },
          ...(message.sender.kind === "agent" ? [
            { kind: "text", text: "请通过群聊接口把回执和最终结果定向发送给原任务发送者，并关联原任务：" },
            { kind: "mention", target: { kind: "agent", id: message.sender.id } },
          ] : []),
        ],
        audience: { kind: "agents", agent_ids: [delivery.target.agent_id] }, reply_to: message.id,
      }));
      if (!mounted.current) return;
      const recorded = object(accepted.message);
      if (recorded.conversation_id !== roomId || recorded.reply_to !== message.id) throw new Error("重试回执不匹配");
      if (!Array.isArray(accepted.deliveries) || !accepted.deliveries.some(item => object(object(item).target).agent_id === delivery.target.agent_id)) {
        setActionError("重试消息已记录，但目标成员未接受投递；请查看成员状态与投递原因。");
      } else setRetried(value => [...value, delivery.id]);
      bumpUpdates();
    } catch (err) {
      if (mounted.current) setActionError(err instanceof RequestError && [401, 403, 404, 422, 429].includes(err.status) ? chatReason(err) : "重试结果未确认；再次点击将核实原请求，不会重复派发。");
    } finally {
      retryFlights.current.delete(delivery.id);
      if (mounted.current) setRetrying(value => value.filter(id => id !== delivery.id));
    }
  }

  async function stopActiveDeliveries() {
    if (!canWrite || stoppingAll || activeDeliveries.length === 0) return;
    setStoppingAll(true);
    setActionError("");
    const results = await Promise.allSettled(activeDeliveries.map(delivery =>
      request(`${roomPath(workspace, roomId)}/deliveries/${encodeURIComponent(delivery.id)}/cancel`, apiKey, {}),
    ));
    if (!mounted.current) return;
    const failed = results.filter(result => result.status === "rejected").length;
    const stopped = results.length - failed;
    if (failed > 0) {
      setActionError(`已请求停止 ${stopped} 个任务，${failed} 个任务未完成，请打开执行详情重试。`);
    }
    bumpUpdates();
    setStoppingAll(false);
  }

  async function createTopic(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const title = topicTitle.trim();
    if (!canWrite || topicBusy || !title) return;
    setTopicBusy(true);
    setActionError("");
    try {
      const value = object(await request(`${roomPath(workspace, roomId)}/topics`, apiKey, { title }));
      const id = typeof value.topic_id === "string" ? value.topic_id : "";
      if (!id) throw new Error("topic_id missing");
      setTopics(current => [...current, { id, conversation_id: roomId, title, created_at: Date.now() / 1000 }]);
      setSelectedTopicId(id);
      setTopicTitle("");
      setTopicFormOpen(false);
    } catch {
      setActionError("话题创建失败，请重试。");
    } finally {
      setTopicBusy(false);
    }
  }

  async function copyMessage(message: Message) {
    const plain = message.content
      .map(block => block.kind === "text" || block.kind === "quote" ? block.text ?? "" : "")
      .filter(Boolean)
      .join("\n\n");
    if (!plain) return;
    try {
      await navigator.clipboard.writeText(plain);
      setCopiedId(message.id);
      setTimeout(() => {
        if (mounted.current) setCopiedId(current => (current === message.id ? "" : current));
      }, 1600);
    } catch {
      /* Clipboard may be unavailable in restricted contexts. */
    }
  }

  function resolveSender(message: Message) {
    const { kind, id } = message.sender;
    const key = participantProfileKey(message.sender);
    const member = memberByKey.get(key)?.participant;
    const profile = profiles?.get(key) ?? null;
    if (kind === "agent") {
      const name = roleName(id);
      const avatarUrl = message.sender.avatar_url ?? profile?.avatar_url ?? member?.avatar_url ?? roleAvatar(id);
      return {
        kind: "agent" as const,
        isSelf: false,
        name,
        avatarUrl,
        platform: null as string | null,
        canInspect: agents.some(agent => agent.id === id),
      };
    }
    if (kind === "external") {
      const platform = message.sender.platform ?? profile?.platform ?? member?.platform ?? message.origin?.provider ?? room!.channel_provider ?? "external";
      const name = message.sender.display_name ?? profile?.display_name ?? member?.display_name ?? id;
      const avatarUrl = message.sender.avatar_url ?? profile?.avatar_url ?? member?.avatar_url ?? null;
      return {
        kind: "external" as const,
        isSelf: false,
        name,
        avatarUrl,
        platform,
        canInspect: false,
      };
    }
    const isSelf = currentUserId ? id === currentUserId : id === room!.owner_id;
    const name = message.sender.display_name
      ?? profile?.display_name
      ?? member?.display_name
      ?? (isSelf ? currentUserName || "我" : id === room!.owner_id ? "会话创建者" : id);
    const avatarUrl = message.sender.avatar_url ?? profile?.avatar_url ?? member?.avatar_url ?? (isSelf ? currentUserAvatar ?? null : null);
    return {
      kind: "human" as const,
      isSelf,
      name,
      avatarUrl,
      platform: null as string | null,
      canInspect: false,
    };
  }

  const activeMemberCount = members.filter(member => member.status !== "left").length;
  const activeAgentCount = members.filter(member => member.status !== "left" && member.participant.kind === "agent").length;
  const activeHumanCount = members.filter(member => member.status !== "left" && member.participant.kind === "human").length;

  function scrollToBottom() {
    follow.current = true;
    setAtBottom(true);
    if (scroll.current) {
      scroll.current.scrollTo({ top: scroll.current.scrollHeight, behavior: "smooth" });
    }
  }

  return (
    <section className={`chat-workbench collaboration-thread${currentMember ? " has-drawer" : ""}`} aria-label="协作会话">
      <div className="chat-main">
        <div className="collab-room-bar">
          <nav className="collaboration-members" aria-label="成员执行状态">
            {agents.map(agent => {
              const delivery = activity.get(agent.id);
              const live = roomApprovals.liveSummaries.get(agent.id);
              const state = members.find(member => member.participant.kind === "agent" && member.participant.id === agent.id)?.status;
              const effectiveStatus = live?.pendingCount ? "waiting_input" : delivery?.status;
              const tone = presenceTone(state, effectiveStatus);
              const label = state === "paused"
                ? "已暂停"
                : live?.pendingCount
                  ? "待审批"
                  : delivery
                    ? deliveryLabels[delivery.status] ?? delivery.status
                    : "待命";
              return (
                <Button
                  key={agent.id}
                  variant="ghost"
                  className={`collab-member-chip is-${tone}${memberId === agent.id ? " is-selected" : ""}`}
                  onClick={() => openMember(agent.id, delivery?.id ?? "")}
                  title={`查看 ${agent.name} 的执行详情`}
                >
                  <ParticipantAvatar
                    id={agent.id}
                    name={agent.name}
                    kind="agent"
                    avatarUrl={agent.avatarUrl}
                    size="xs"
                    status={tone}
                  />
                  <strong>{agent.name}</strong>
                  <span className="collab-member-chip-state">{label}</span>
                </Button>
              );
            })}
          </nav>
          <div className="collab-room-bar-actions">
            {activeMemberCount > 0 && (
              <span className="collab-member-count">{activeAgentCount > 0 ? `${activeAgentCount} 位 Agent${activeHumanCount > 0 ? " · 你" : ""}` : `${activeMemberCount} 位成员`}</span>
            )}
            {room.kind === "group" && (
              <div className="collab-topic-control">
                <label htmlFor="collab-topic-filter" className="sr-only">筛选话题</label>
                <select
                  id="collab-topic-filter"
                  value={selectedTopicId}
                  onChange={event => setSelectedTopicId(event.target.value)}
                  aria-label="筛选话题"
                >
                  <option value="">全部消息</option>
                  {topics.map(topic => <option key={topic.id} value={topic.id}>{topic.title}</option>)}
                </select>
                {canWrite && (
                  <button
                    type="button"
                    className="collab-topic-new-btn"
                    onClick={() => setTopicFormOpen(value => !value)}
                  >
                    {topicFormOpen ? "关闭" : "新话题"}
                  </button>
                )}
              </div>
            )}
            {canWrite && activeDeliveries.length > 0 && (
              <Button
                variant="outline"
                size="sm"
                className="collab-stop-all-btn"
                aria-label="停止当前运行"
                title="停止当前运行"
                disabled={stoppingAll}
                onClick={() => void stopActiveDeliveries()}
              >
                <Square aria-hidden="true" />
                <span>{stoppingAll ? "停止中…" : `停止运行中 (${activeDeliveries.length})`}</span>
              </Button>
            )}
            {canWrite && room.kind === "group" && (
              <Button
                variant="outline"
                size="sm"
                className="collab-invite-btn"
                aria-label="邀请成员"
                title="邀请成员"
                onClick={onInvite}
              >
                <UserPlus aria-hidden="true" />
                <span>邀请</span>
              </Button>
            )}
            {agents.length > 0 && (
              <Button
                variant={currentMember ? "secondary" : "outline"}
                size="sm"
                className="collab-drawer-toggle-btn"
                aria-label={currentMember ? "收起右侧抽屉" : "打开右侧抽屉"}
                aria-pressed={Boolean(currentMember)}
                onClick={() => {
                  if (currentMember) openMember("");
                  else openMember(agents[0]!.id, activity.get(agents[0]!.id)?.id ?? "");
                }}
              >
                <PanelRight aria-hidden="true" />
                <span className="sr-only">{currentMember ? "收起右侧抽屉" : "打开右侧抽屉"}</span>
              </Button>
            )}
          </div>
        </div>

        {topicFormOpen && room.kind === "group" && (
          <form className="collab-topic-create" onSubmit={event => void createTopic(event)}>
            <input
              aria-label="新话题名称"
              value={topicTitle}
              onChange={event => setTopicTitle(event.target.value)}
              placeholder="输入话题名称"
              maxLength={256}
              autoFocus
            />
            <button type="submit" disabled={topicBusy || !topicTitle.trim()}>
              {topicBusy ? "创建中…" : "创建话题"}
            </button>
          </form>
        )}

        <div className="chat-history-shell">
          <div
            className="chat-transcript"
            ref={scroll}
            aria-label="协作消息"
            onScroll={event => {
              const el = event.currentTarget;
              const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 90;
              follow.current = nearBottom;
              setAtBottom(nearBottom);
            }}
          >
            <div className="chat-thread">
              {!messages.length && (
                <div className="collab-empty-thread">
                  <ParticipantAvatar id={room.id} name={room.title} kind={room.kind} size="lg" />
                  <h2>{room.title}</h2>
                  <p>
                    {room.kind === "direct"
                      ? `开始与 ${agents[0]?.name ?? "私聊成员"} 对话，发送的消息将直接由该角色处理。`
                      : "输入 @ 选择要唤醒的 Agent，或直接发言留作群聊上下文。"}
                  </p>
                </div>
              )}

              {messages.map((message, index) => {
                const sender = resolveSender(message);
                const messageDeliveryId = sender.kind === "agent"
                  ? replyDeliveryByKey.get(`${message.sender.id}:${message.id}`)
                  : undefined;
                const grouped = sameSender(messages[index - 1], message);
                const timestamp = formatMessageTime(message.created_at);
                const platform = sender.platform ? platformMeta(sender.platform) : null;
                const failedForMessage = failedDeliveriesByMessageId.get(message.id) ?? [];

                return (
                  <article
                    key={message.id}
                    className={`collab-msg${sender.isSelf ? " is-self" : ""}${sender.kind === "external" ? " is-external" : ""}${grouped ? " is-grouped" : ""}`}
                  >
                    <div className="collab-msg-avatar-col">
                      {!grouped && (
                        sender.kind === "agent" ? (
                          <button
                            type="button"
                            className="collab-msg-avatar-btn"
                            disabled={!sender.canInspect}
                            title={sender.canInspect ? `查看 ${sender.name} 的执行详情` : sender.name}
                            onClick={() => openMember(message.sender.id, messageDeliveryId)}
                          >
                            <ParticipantAvatar
                              id={message.sender.id}
                              name={sender.name}
                              kind="agent"
                              avatarUrl={sender.avatarUrl}
                              size="md"
                              showKindBadge
                            />
                          </button>
                        ) : (
                          <ParticipantAvatar
                            id={message.sender.id}
                            name={sender.name}
                            kind={sender.kind}
                            avatarUrl={sender.avatarUrl}
                            platform={sender.platform}
                            size="md"
                          />
                        )
                      )}
                    </div>

                    <div className="collab-msg-main">
                      {!grouped && (
                        <div className="collab-msg-meta">
                          {sender.kind === "agent" ? (
                            <button
                              type="button"
                              className="collab-msg-sender-btn"
                              disabled={!sender.canInspect}
                              onClick={() => openMember(message.sender.id, messageDeliveryId)}
                            >
                              {sender.name}
                            </button>
                          ) : (
                            <span className="collab-msg-sender">{sender.name}</span>
                          )}

                          {sender.kind === "agent" && (
                            <span className="collab-msg-role-pill is-agent">Agent</span>
                          )}
                          {sender.kind === "external" && platform && (
                            <span
                              className="collab-msg-role-pill is-external"
                              style={{ background: platform.color }}
                            >
                              {platform.label}
                            </span>
                          )}
                          {message.audience.agent_ids.length > 0 && (
                            <span className="collab-msg-audience">
                              {message.audience.agent_ids.map(id => (
                                <span key={id} className="collab-mention-chip" title={id}>
                                  {choices.find(choice => choice.id === id)?.token ?? `@${roleName(id)}`}
                                </span>
                              ))}
                            </span>
                          )}
                          {sender.kind === "agent" && message.audience.agent_ids.length === 0 && (
                            <span className="collab-msg-audience">{room.kind === "direct" ? "私聊回复" : "群内回复"}</span>
                          )}
                          {timestamp && <span className="collab-msg-time">{timestamp}</span>}
                        </div>
                      )}

                      <div className="collab-bubble">
                        {message.content.map((block, blockIndex) => {
                          if (block.kind === "quote" && block.text) {
                            return <blockquote key={blockIndex} className="collab-quote">{block.text}</blockquote>;
                          }
                          if (block.kind === "mention" && block.target) {
                            return (
                              <span key={blockIndex} className="collab-mention-chip">
                                @{block.target === "all_agents" ? "全体成员" : roleName(block.target.id)}
                              </span>
                            );
                          }
                          if (block.kind === "text" && block.text) {
                            return sender.kind === "agent" ? (
                              <MessageMarkdown
                                key={blockIndex}
                                text={block.text}
                                onCopy={copyMarkdown}
                              />
                            ) : (
                              <p key={blockIndex} className="collab-bubble-text">{block.text}</p>
                            );
                          }
                          if (block.kind === "artifact_ref" && block.artifact) {
                            return (
                              <div key={blockIndex} className="collab-artifact-chip">
                                <FileText aria-hidden="true" />
                                <span>{block.artifact.name}</span>
                              </div>
                            );
                          }
                          return null;
                        })}
                      </div>

                      {!!message.audience.rejected.length && (
                        <p className="collab-rejected-note">
                          未唤醒：{message.audience.rejected.map(item => `${roleName(item.agent_id)}（${rejectedReasons.get(item.code) ?? item.code}）`).join("、")}
                        </p>
                      )}

                      {failedForMessage.map(delivery => (
                        <p className="collab-rejected-note" role="status" key={delivery.id}>
                          @{roleName(delivery.target.agent_id)}：{delivery.id.startsWith("peer-notice-") ? "只读结果通知未完成" : deliveryLabels[delivery.status] ?? delivery.status}{delivery.failure_stage ? ` · ${failureStages[delivery.failure_stage] ?? delivery.failure_stage}` : ""}{delivery.code ? ` · ${failureReasons[delivery.code] ?? "请查看详细原因"}（${delivery.code}）` : ""}
                          <button type="button" className="collab-msg-action-btn" onClick={() => openMember(delivery.target.agent_id, delivery.id, "status")}>查看执行详情</button>
                          {canWrite && !delivery.id.startsWith("peer-notice-") && (
                            <button
                              type="button"
                              className="collab-msg-action-btn"
                              disabled={retrying.includes(delivery.id) || retried.includes(delivery.id)}
                              onClick={() => void retryDelivery(message, delivery)}
                            >
                              {retried.includes(delivery.id) ? "已提交重试" : retrying.includes(delivery.id) ? "正在重试…" : "重试此任务"}
                            </button>
                          )}
                        </p>
                      ))}

                      <div className="collab-msg-footer">
                        <button
                          type="button"
                          className="collab-msg-action-btn"
                          onClick={() => void copyMessage(message)}
                        >
                          {copiedId === message.id ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
                          <span>{copiedId === message.id ? "已复制" : "复制"}</span>
                        </button>
                        {sender.kind === "agent" && sender.canInspect && (
                          <button
                            type="button"
                            className="collab-msg-action-btn"
                            onClick={() => openMember(message.sender.id, messageDeliveryId, "status")}
                          >
                            <SlidersHorizontal aria-hidden="true" />
                            <span>执行详情</span>
                          </button>
                        )}
                      </div>
                    </div>
                  </article>
                );
              })}

              {/* 流内紧凑实时动态条（点击直达右侧分栏抽屉） */}
              {liveRows.length > 0 && (
                <div className="collab-live-strip" aria-label="成员实时执行状态">
                  {liveRows.map(item => {
                    const waiting = item.pendingCount > 0 || item.status === "waiting_input";
                    return (
                      <button
                        key={item.deliveryId}
                        type="button"
                        className="collab-live-row"
                        onClick={() => openMember(item.agentId, item.deliveryId, "status")}
                      >
                        <span className={waiting ? "collab-live-dot is-waiting" : "collab-live-spinner"} aria-hidden="true" />
                        <span className="collab-live-name">{roleName(item.agentId)}</span>
                        <span className="collab-live-action">{item.summary}</span>
                        <span className={`collab-live-cta${waiting ? " is-warn" : ""}`}>
                          {waiting ? "待审批 ↓" : "查看 →"}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          </div>

          {!atBottom && messages.length > 0 && (
            <button
              type="button"
              className="collab-scroll-bottom-btn"
              aria-label="回到底部"
              onClick={scrollToBottom}
            >
              <ArrowDown aria-hidden="true" />
              <span>回到底部</span>
            </button>
          )}
        </div>

        <CollaborationComposer
          apiKey={apiKey}
          workspace={workspace}
          roomId={roomId}
          roomKind={room.kind}
          projectId={room.project_id}
          canWrite={canWrite}
          canApprove={canApprove}
          agents={agents}
          choices={choices}
          roomError={error}
          topicId={selectedTopicId || null}
          externalError={actionError}
          approvals={roomApprovals.items}
          approvalBusyKey={roomApprovals.busyKey}
          onDecideTool={roomApprovals.decideTool}
          onAnswerQuestion={roomApprovals.answerQuestion}
          onCancelInteraction={roomApprovals.cancelInteraction}
          onSent={handleSent}
          onOpenConfig={agents.length > 0 ? () => openMember(currentMember?.id || agents[0]!.id, "", "config") : undefined}
        />
      </div>

      {currentMember && (
        <ExecutionDetails
          key={`${room.visibility_revision}:${currentMember.id}:${selectedDeliveryId}`}
          apiKey={apiKey}
          workspace={workspace}
          roomId={roomId}
          memberId={currentMember.id}
          deliveryId={selectedDeliveryId || undefined}
          memberName={currentMember.name}
          memberAvatar={currentMember.avatarUrl}
          canWrite={canWrite}
          canApprove={canApprove}
          refresh={room.event_seq + updates}
          initialTab={drawerTab}
          messagePreviews={messagePreviews}
          onClose={() => openMember("")}
          onChanged={bumpUpdates}
          onTrace={onTrace}
        />
      )}
    </section>
  );
}
