import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Check, Copy, CornerDownLeft, FileText, Plus, SlidersHorizontal, UserPlus, Users } from "lucide-react";
import { object, RequestError, request } from "../../api";
import { chatReason } from "../../lib/copy";
import { Button } from "../../components/ui/button";
import { Textarea } from "../../components/ui/textarea";
import { MessageMarkdown } from "../../components/messages/MessageMarkdown";
import ExecutionDetails from "./ExecutionDetails";
import { ParticipantAvatar, type PresenceTone } from "./ParticipantAvatar";
import {
  allAgents,
  deliveryLabels,
  formatMessageTime,
  latestDeliveries,
  messageIntent,
  participantProfileKey,
  platformMeta,
  roomPath,
  type Destination,
  type Delivery,
  type Mention,
  type Message,
} from "./contracts";
import { useRoom } from "./use-collaboration";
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
  const { thread, error } = useRoom(apiKey, workspace, roomId, refresh + updates);
  const [memberId, setMemberId] = useState("");
  const [selectedDeliveryId, setSelectedDeliveryId] = useState("");
  const [draft, setDraft] = useState("");
  const [mentions, setMentions] = useState<Mention[]>([]);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [pending, setPending] = useState<ReturnType<typeof messageIntent> | null>(null);
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState("");
  const [retrying, setRetrying] = useState<string[]>([]);
  const [retried, setRetried] = useState<string[]>([]);
  const retryFlights = useRef(new Set<string>());
  const [copiedId, setCopiedId] = useState("");
  const mounted = useRef(false), inFlight = useRef(false), composing = useRef(false);
  const input = useRef<HTMLTextAreaElement>(null), scroll = useRef<HTMLDivElement>(null);
  function openMember(id: string, deliveryId = "") { setSelectedDeliveryId(deliveryId); setMemberId(id); }

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useLayoutEffect(() => {
    const el = input.current;
    if (!el) return;
    const resize = () => {
      const limit = Math.max(20, Math.min(220, window.innerHeight * 0.34));
      el.style.height = "0px";
      const height = el.scrollHeight;
      el.style.height = `${Math.max(20, Math.min(height, limit))}px`;
      el.style.overflowY = height > limit + 1 ? "auto" : "hidden";
    };
    resize();
    let width = el.clientWidth;
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => {
      if (el.clientWidth !== width) { width = el.clientWidth; resize(); }
    });
    observer?.observe(el);
    window.addEventListener("resize", resize);
    document.fonts?.addEventListener("loadingdone", resize);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", resize);
      document.fonts?.removeEventListener("loadingdone", resize);
    };
  }, [draft, !!thread]);

  const follow = useRef(true);
  useLayoutEffect(() => {
    if (scroll.current && follow.current) scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [thread?.messages]);

  if (!thread) {
    return (
      <div className="capability-page" role="status">
        {error || "正在读取协作会话…"}
      </div>
    );
  }

  const { room, members, messages, roles, deliveries, profiles } = thread;
  const roleById = new Map(roles.map(role => [role.configuration.agent.agent_id, role]));
  const memberByKey = new Map(members.map(member => [participantProfileKey(member.participant), member]));
  const profileOf = (p: { kind: string; id: string; installation_id?: string | null }) =>
    profiles?.get(participantProfileKey(p)) ?? null;
  const roleName = (id: string) =>
    roleById.get(id)?.configuration.name ?? profileOf({ kind: "agent", id })?.display_name ?? id;
  const roleAvatar = (id: string) =>
    roleById.get(id)?.configuration.avatar_url ?? profileOf({ kind: "agent", id })?.avatar_url ?? null;

  const agents: Destination[] = members
    .filter(member => member.participant.kind === "agent" && member.status !== "left")
    .map(member => ({
      id: member.participant.id,
      name: roleName(member.participant.id),
      avatarUrl: member.participant.avatar_url ?? roleAvatar(member.participant.id),
    }));

  const choices: Mention[] = [
    allAgents,
    ...agents.map(agent => ({
      ...agent,
      token: `@${agent.name}${agent.name === "全体成员" || agents.filter(other => other.name === agent.name).length > 1 ? `（${agent.id}）` : ""}`,
    })),
  ];

  const matches = !canWrite || sending || pending || room.kind === "direct"
    ? null
    : /(^|\s)@([^\s@]*)$/.exec(draft.slice(0, input.current?.selectionStart ?? draft.length));
  const candidates = matches
    ? choices.filter(item => item.token.toLocaleLowerCase().startsWith(`@${matches[2]!.toLocaleLowerCase()}`))
    : [];
  const safeMentionIndex = candidates.length ? Math.min(mentionIndex, candidates.length - 1) : 0;

  const activity = latestDeliveries(messages, deliveries);
  const currentMember = agents.find(agent => agent.id === memberId);
  const intent = messageIntent(draft, room.kind, mentions, agents, "preview");
  const hasWakeTarget = room.kind === "direct" || intent.audience.kind === "all_agents" || Boolean(intent.audience.agent_ids?.length);
  const audience = room.kind === "direct"
    ? `私聊直达 · ${agents[0]?.name ?? "私聊成员"}`
    : intent.audience.kind === "all_agents"
      ? "将唤醒：全体成员"
      : intent.audience.agent_ids?.length
        ? `将唤醒：${intent.audience.agent_ids.map(roleName).join("、")}`
        : "未 @ 提及成员时，仅记录消息";

  function pick(item: Mention) {
    if (!matches) return;
    const end = input.current?.selectionStart ?? draft.length;
    const start = matches.index + matches[1]!.length;
    setDraft(`${draft.slice(0, start)}${item.token} ${draft.slice(end)}`);
    setMentions(previous => [...previous.filter(old => old.id !== item.id), item]);
    setMentionIndex(0);
    requestAnimationFrame(() => {
      input.current?.focus();
      input.current?.setSelectionRange(start + item.token.length + 1, start + item.token.length + 1);
    });
  }

  async function send() {
    if (inFlight.current || !canWrite || !draft.trim() || composing.current) return;
    const body = pending ?? messageIntent(draft.trim(), room.kind, mentions, agents, crypto.randomUUID());
    inFlight.current = true;
    setPending(body);
    setSending(true);
    setSendError("");
    try {
      await request(`${roomPath(workspace, roomId)}/messages`, apiKey, body);
      if (!mounted.current) return;
      setPending(null);
      setDraft("");
      setMentions([]);
      follow.current = true;
      setUpdates(value => value + 1);
      requestAnimationFrame(() => input.current?.focus());
    } catch (err) {
      if (!mounted.current) return;
      if (err instanceof RequestError && [401, 403, 404, 422, 429].includes(err.status)) {
        setPending(null);
        setSendError(chatReason(err));
      } else {
        setSendError("提交结果未确认。重试会使用原请求，不会重复发送。");
      }
    } finally {
      inFlight.current = false;
      if (mounted.current) setSending(false);
    }
  }

  async function retryDelivery(message: Message, delivery: Delivery) {
    if (!canWrite || delivery.id.startsWith("peer-notice-") || retryFlights.current.has(delivery.id) || retried.includes(delivery.id)) return;
    retryFlights.current.add(delivery.id); setRetrying(value => [...value, delivery.id]); setSendError("");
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
        setSendError("重试消息已记录，但目标成员未接受投递；请查看成员状态与投递原因。");
      } else setRetried(value => [...value, delivery.id]);
      setUpdates(value => value + 1);
    } catch (err) {
      if (mounted.current) setSendError(err instanceof RequestError && [401, 403, 404, 422, 429].includes(err.status) ? chatReason(err) : "重试结果未确认；再次点击将核实原请求，不会重复派发。");
    } finally {
      retryFlights.current.delete(delivery.id);
      if (mounted.current) setRetrying(value => value.filter(id => id !== delivery.id));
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
      const platform = message.sender.platform ?? profile?.platform ?? member?.platform ?? message.origin?.provider ?? room.channel_provider ?? "external";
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
    const isSelf = currentUserId ? id === currentUserId : id === room.owner_id;
    const name = message.sender.display_name
      ?? profile?.display_name
      ?? member?.display_name
      ?? (isSelf ? currentUserName || "我" : id === room.owner_id ? "会话创建者" : id);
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
  const rejected = new Map<string, string>([
    ["not_member", "已不在会话"],
    ["agent_unavailable", "成员不可用"],
    ["permission_denied", "无权唤醒"],
  ]);
  const failureStages: Record<string, string> = { workspace_binding: "工作区解析或绑定阶段", execution_admission: "执行准入阶段", workspace_preparation: "工作区准备阶段", tool_authorization: "工具授权阶段", tool_execution: "工具执行阶段", model_execution: "模型请求阶段" };
  const failureReasons: Record<string, string> = { workspace_contract_required: "工作区模式或准备条件尚未满足", permission_denied: "授权检查未通过", project_readonly: "当前项目仅允许读取", environment_not_ready: "开发环境尚未就绪", environment_project_not_ready: "项目环境尚未准备", environment_binding_changed: "执行环境绑定已变化", source_changed: "原始用户指令已变化，请核对当前任务与基线", workspace_unavailable: "工作区或基线当前不可用", execution_unknown: "准备结果未确认，需先核实", revision_conflict: "配置已更新，本次未执行", step_limit: "已达到本轮步骤预算", provider_http_error: "模型请求失败" };

  failureStages.workspace_planning = "自动工作区规划阶段";
  failureReasons.work_mode_selection_required = "规划尚未完成，任务执行尚未开始";
  failureReasons.workspace_initialization_failed = "工作区初始化未能启动";
  failureReasons.project_service_running = "项目常驻服务占用工作区，请先停止对应服务";
  failureStages.resource_conflict = "项目资源占用阶段";

  return (
    <section className="chat-workbench collaboration-thread" aria-label="协作会话">
      <div className="chat-main">
        <div className="collab-room-bar">
          <nav className="collaboration-members" aria-label="成员执行状态">
            {agents.map(agent => {
              const delivery = activity.get(agent.id);
              const state = members.find(member => member.participant.kind === "agent" && member.participant.id === agent.id)?.status;
              const tone = presenceTone(state, delivery?.status);
              const label = state === "paused" ? "已暂停" : delivery ? deliveryLabels[delivery.status] ?? delivery.status : "待命";
              return (
                <Button
                  key={agent.id}
                  variant="ghost"
                  className={`collab-member-chip is-${tone}`}
                  onClick={() => openMember(agent.id)}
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
              <span className="collab-member-count">{activeMemberCount} 位成员</span>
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
          </div>
        </div>

        <div className="chat-history-shell">
          <div
            className="chat-transcript"
            ref={scroll}
            aria-label="协作消息"
            onScroll={event => {
              const el = event.currentTarget;
              follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 90;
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
                      : "输入 @ 选择要唤醒的 Agent，或直接发言留作群聊上下文。外部渠道接入后，群友消息也会同步显示在这里。"}
                  </p>
                </div>
              )}

              {messages.map((message, index) => {
                const sender = resolveSender(message);
                const messageDeliveryId = sender.kind === "agent" ? deliveries.find(delivery => delivery.target.agent_id === message.sender.id && delivery.reply_message_id === message.id)?.id : undefined;
                const grouped = sameSender(messages[index - 1], message);
                const timestamp = formatMessageTime(message.created_at);
                const platform = sender.platform ? platformMeta(sender.platform) : null;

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
                              {message.audience.agent_ids.map(id => <span key={id} className="collab-mention-chip" title={id}>{choices.find(choice => choice.id === id)?.token ?? `@${roleName(id)}`}</span>)}
                            </span>
                          )}
                          {sender.kind === "agent" && message.audience.agent_ids.length === 0 && <span className="collab-msg-audience">{room.kind === "direct" ? "私聊回复" : "群内回复"}</span>}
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
                                onCopy={async value => {
                                  try { await navigator.clipboard.writeText(value); return true; } catch { return false; }
                                }}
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
                          未唤醒：{message.audience.rejected.map(item => `${roleName(item.agent_id)}（${rejected.get(item.code) ?? item.code}）`).join("、")}
                        </p>
                      )}

                      {deliveries.filter(delivery => delivery.message_id === message.id && ["failed", "cancelled"].includes(delivery.status)).map(delivery => (
                        <p className="collab-rejected-note" role="status" key={delivery.id}>
                          @{roleName(delivery.target.agent_id)}：{delivery.id.startsWith("peer-notice-") ? "只读结果通知未完成" : deliveryLabels[delivery.status] ?? delivery.status}{delivery.failure_stage ? ` · ${failureStages[delivery.failure_stage] ?? delivery.failure_stage}` : ""}{delivery.code ? ` · ${failureReasons[delivery.code] ?? "请查看详细原因"}（${delivery.code}）` : ""}
                          <button type="button" className="collab-msg-action-btn" onClick={() => openMember(delivery.target.agent_id, delivery.id)}>查看执行详情</button>
                          {canWrite && !delivery.id.startsWith("peer-notice-") && <button type="button" className="collab-msg-action-btn" disabled={retrying.includes(delivery.id) || retried.includes(delivery.id)} onClick={() => void retryDelivery(message, delivery)}>{retried.includes(delivery.id) ? "已提交重试" : retrying.includes(delivery.id) ? "正在重试…" : "重试此任务"}</button>}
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
                            onClick={() => openMember(message.sender.id, messageDeliveryId)}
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
            </div>
          </div>
        </div>

        <div className="collab-composer-dock">
          {(error || sendError) && (
            <p className="collab-banner-alert" role="alert">{sendError || error}</p>
          )}
          {!canWrite && (
            <p className="collab-banner-info" role="status">此工作区仅可查看，当前身份不能发送消息。</p>
          )}
          <form className="chat-composer collaboration-composer" onSubmit={event => { event.preventDefault(); void send(); }}>
            <Button type="button" className="composer-add" variant="ghost" title="添加附件（规划中）" aria-label="添加" disabled>
              <Plus aria-hidden="true" />
            </Button>
            {candidates.length > 0 && (
              <div className="collaboration-mentions" role="listbox" aria-label="选择提及成员">
                {candidates.map((item, index) => (
                  <Button
                    key={item.id || "__all__"}
                    type="button"
                    size="sm"
                    variant="ghost"
                    className={`collab-mention-option${index === safeMentionIndex ? " is-active" : ""}`}
                    onMouseEnter={() => setMentionIndex(index)}
                    onClick={() => pick(item)}
                  >
                    {item.id ? (
                      <ParticipantAvatar
                        id={item.id}
                        name={item.name}
                        kind="agent"
                        avatarUrl={item.avatarUrl}
                        size="xs"
                      />
                    ) : (
                      <span className="collab-avatar collab-avatar-xs collab-avatar-group">
                        <Users className="collab-avatar-icon" aria-hidden="true" />
                      </span>
                    )}
                    <span>{item.token}</span>
                    <small>{item.id ? "Agent" : "唤醒全部"}</small>
                  </Button>
                ))}
              </div>
            )}
            <Textarea
              id="agent-chat-prompt"
              aria-label="协作消息"
              ref={input}
              rows={1}
              value={draft}
              disabled={!canWrite || sending || !!pending}
              placeholder={room.kind === "direct" ? `发消息给 ${agents[0]?.name ?? "私聊成员"}…` : "输入消息，@ 提及成员…"}
              onChange={event => {
                setDraft(event.target.value);
                setMentionIndex(0);
              }}
              onCompositionStart={() => { composing.current = true; }}
              onCompositionEnd={() => { composing.current = false; }}
              onKeyDown={event => {
                if (candidates.length > 0) {
                  if (event.key === "ArrowDown") {
                    event.preventDefault();
                    setMentionIndex(value => (value + 1) % candidates.length);
                    return;
                  }
                  if (event.key === "ArrowUp") {
                    event.preventDefault();
                    setMentionIndex(value => (value - 1 + candidates.length) % candidates.length);
                    return;
                  }
                  if (event.key === "Escape") {
                    event.preventDefault();
                    setMentionIndex(0);
                    return;
                  }
                }
                if (event.key === "Enter" && !event.shiftKey && !composing.current && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
                  event.preventDefault();
                  if (candidates.length) pick(candidates[safeMentionIndex]!);
                  else void send();
                }
              }}
            />
            <div className="chat-compose-actions">
              <Button
                className="chat-send"
                type="submit"
                variant="ghost"
                aria-label={pending && !sending ? "重试发送" : "发送"}
                title={pending && !sending ? "重试发送" : "发送"}
                disabled={!canWrite || sending || !draft.trim()}
              >
                <CornerDownLeft aria-hidden="true" />
              </Button>
            </div>
          </form>
          <div className="collab-composer-status">
            <span className={`collab-audience-indicator${hasWakeTarget ? " is-active" : ""}`}>
              <span className="collab-audience-dot" aria-hidden="true" />
              <span>{audience}</span>
            </span>
            <span className="collab-composer-shortcut">Enter 发送 · Shift+Enter 换行</span>
          </div>
        </div>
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
          onClose={() => openMember("")}
          onChanged={() => setUpdates(value => value + 1)}
          onTrace={onTrace}
        />
      )}
    </section>
  );
}
