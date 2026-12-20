import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { AtSign, CornerDownLeft, RotateCcw, Users, Zap } from "lucide-react";
import { RequestError, request } from "../../api";
import { ComposerApprovalMenu } from "../../components/ComposerApprovalMenu";
import { Button } from "../../components/ui/button";
import { Textarea } from "../../components/ui/textarea";
import { chatReason } from "../../lib/copy";
import type { ApprovalScope } from "../../lib/execution-policy";
import type { InteractionAnswerBody, InteractionCancelBody } from "../../lib/interaction-contracts";
import { ParticipantAvatar } from "./ParticipantAvatar";
import {
  messageIntent,
  roomPath,
  type Conversation,
  type Destination,
  type Mention,
} from "./contracts";
import type { RoomApprovalQueueItem } from "./use-room-approvals";

export interface CollaborationComposerProps {
  apiKey: string;
  workspace: string;
  roomId: string;
  roomKind: Conversation["kind"];
  projectId: string | null;
  canWrite: boolean;
  canApprove: boolean;
  agents: Destination[];
  choices: Mention[];
  roleName: (id: string) => string;
  topicId?: string | null;
  roomError: string;
  externalError: string;
  approvals: RoomApprovalQueueItem[];
  approvalBusyKey: string;
  onDecideTool: (item: RoomApprovalQueueItem, allow: boolean, scope: ApprovalScope) => Promise<void>;
  onAnswerQuestion: (item: RoomApprovalQueueItem, body: InteractionAnswerBody) => Promise<void>;
  onCancelInteraction: (item: RoomApprovalQueueItem, body: InteractionCancelBody) => Promise<void>;
  onSent: () => void;
  onOpenConfig?: () => void;
}

export const CollaborationComposer = memo(function CollaborationComposer({
  apiKey,
  workspace,
  roomId,
  roomKind,
  projectId,
  canWrite,
  canApprove,
  agents,
  choices,
  roleName,
  topicId = null,
  roomError,
  externalError,
  approvals,
  approvalBusyKey,
  onDecideTool,
  onAnswerQuestion,
  onCancelInteraction,
  onSent,
  onOpenConfig,
}: CollaborationComposerProps) {
  const [draft, setDraft] = useState("");
  const [mentions, setMentions] = useState<Mention[]>([]);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [dismissedQuery, setDismissedQuery] = useState<string | null>(null);
  const [pending, setPending] = useState<ReturnType<typeof messageIntent> | null>(null);
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState("");
  const [queueIndex, setQueueIndex] = useState(0);
  const [approvalHidden, setApprovalHidden] = useState(false);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const composing = useRef(false);
  const input = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (approvals.length === 0) {
      setQueueIndex(0);
      setApprovalHidden(false);
    } else if (queueIndex >= approvals.length) {
      setQueueIndex(0);
    }
  }, [approvals.length, queueIndex]);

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
  }, [draft]);

  const cursorPos = input.current?.selectionStart ?? draft.length;
  const rawMatch = !canWrite || sending || pending || roomKind === "direct"
    ? null
    : /(^|[\s，。！？、；：（）()【】\[\]])@([^@，。！？、；：（）()【】\[\]]*)$/.exec(draft.slice(0, cursorPos));
  const matchSignature = rawMatch ? `${rawMatch.index}:${rawMatch[0]}` : null;
  const matches = rawMatch && matchSignature !== dismissedQuery ? rawMatch : null;

  const candidates = useMemo(() => {
    if (!matches) return [];
    const query = matches[2]!.trim().toLocaleLowerCase();
    return choices.filter(item =>
      item.token.toLocaleLowerCase().startsWith(`@${query}`)
      || item.name.toLocaleLowerCase().includes(query),
    );
  }, [matches, choices]);

  const safeMentionIndex = candidates.length ? Math.min(mentionIndex, candidates.length - 1) : 0;

  const intent = useMemo(
    () => messageIntent(draft, roomKind, mentions, agents, "preview", topicId),
    [draft, roomKind, mentions, agents, topicId],
  );
  const hasWakeTarget = roomKind === "direct"
    || intent.audience.kind === "all_agents"
    || Boolean(intent.audience.agent_ids?.length);
  const audience = roomKind === "direct"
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
    setDismissedQuery(null);
    requestAnimationFrame(() => {
      input.current?.focus();
      input.current?.setSelectionRange(start + item.token.length + 1, start + item.token.length + 1);
    });
  }

  function triggerMention() {
    if (!canWrite || sending || pending || roomKind === "direct") return;
    const el = input.current;
    const pos = el?.selectionStart ?? draft.length;
    const before = draft.slice(0, pos);
    const needsSpace = before.length > 0 && !/[\s，。！？、；：]$/.test(before);
    const insert = `${needsSpace ? " " : ""}@`;
    const next = `${before}${insert}${draft.slice(pos)}`;
    setDraft(next);
    setMentionIndex(0);
    setDismissedQuery(null);
    requestAnimationFrame(() => {
      el?.focus();
      el?.setSelectionRange(pos + insert.length, pos + insert.length);
    });
  }

  function abandonPending() {
    setPending(null);
    setSendError("");
    requestAnimationFrame(() => input.current?.focus());
  }

  async function send() {
    if (inFlight.current || !canWrite || !draft.trim() || composing.current) return;
    const body = pending ?? messageIntent(draft.trim(), roomKind, mentions, agents, crypto.randomUUID(), topicId);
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
      setDismissedQuery(null);
      onSent();
      requestAnimationFrame(() => input.current?.focus());
    } catch (err) {
      if (!mounted.current) return;
      if (err instanceof RequestError && [401, 403, 404, 422, 429].includes(err.status)) {
        setPending(null);
        setSendError(chatReason(err));
      } else {
        setSendError("提交结果未确认。重试将复用原请求，不会重复发送。");
      }
    } finally {
      inFlight.current = false;
      if (mounted.current) setSending(false);
    }
  }

  const activeApproval = approvals.length > 0 ? approvals[Math.min(queueIndex, approvals.length - 1)]! : null;
  const activeTool = activeApproval?.toolApproval
    ? { ...activeApproval.toolApproval, busy: approvalBusyKey === activeApproval.key }
    : null;
  const bannerError = sendError || externalError || roomError;

  return (
    <div className="collab-composer-dock">
      <div className="collab-composer-wrap">
        {activeApproval && (
          <ComposerApprovalMenu
            toolApproval={activeTool}
            planConfirmation={activeApproval.planConfirmation}
            userQuestion={activeApproval.userQuestion}
            canApprove={canApprove}
            canRespond={canWrite}
            canSwitchExecutionMode={false}
            sourceLabel={activeApproval.agentName}
            queueIndex={Math.min(queueIndex, approvals.length - 1)}
            queueTotal={approvals.length}
            onQueueNavigate={delta => setQueueIndex(prev => (prev + delta + approvals.length) % approvals.length)}
            hidden={approvalHidden}
            onToggleHidden={setApprovalHidden}
            onToolDecision={async (_item, allow, scope) => {
              await onDecideTool(activeApproval, allow, scope);
            }}
            onPlanConfirm={async (_request, body) => {
              await onAnswerQuestion(activeApproval, body);
            }}
            onPlanReject={async (_request, body) => {
              await onAnswerQuestion(activeApproval, body);
            }}
            onQuestionAnswer={async (_req, body) => {
              await onAnswerQuestion(activeApproval, body);
            }}
            onCancelInteraction={async (_req, body) => {
              await onCancelInteraction(activeApproval, body);
            }}
          />
        )}

        {bannerError && (
          <div className="collab-banner-alert" role="alert">
            <span>{bannerError}</span>
            {pending && !sending && (
              <div className="collab-banner-actions">
                <button type="button" className="collab-msg-action-btn" onClick={() => void send()}>
                  <RotateCcw aria-hidden="true" />
                  <span>重试发送</span>
                </button>
                <button type="button" className="collab-msg-action-btn" onClick={abandonPending}>
                  <span>放弃重试并编辑</span>
                </button>
              </div>
            )}
          </div>
        )}
        {!canWrite && (
          <p className="collab-banner-info" role="status">此工作区仅可查看，当前身份不能发送消息。</p>
        )}

        <form className="chat-composer collaboration-composer" onSubmit={event => { event.preventDefault(); void send(); }}>
          <Button
            type="button"
            className="composer-add collab-mention-trigger"
            variant="ghost"
            title={roomKind === "direct" ? "私聊直达" : "提及成员 (@)"}
            aria-label={roomKind === "direct" ? "私聊直达" : "提及成员"}
            disabled={!canWrite || sending || !!pending || roomKind === "direct"}
            onClick={triggerMention}
          >
            <AtSign aria-hidden="true" />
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
            placeholder={roomKind === "direct" ? `发消息给 ${agents[0]?.name ?? "私聊成员"}…` : "输入消息，@成员名 可精准派发…"}
            onChange={event => {
              setDraft(event.target.value);
              setMentionIndex(0);
              setDismissedQuery(null);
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
                  setDismissedQuery(matchSignature);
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
          <div className="collab-composer-status-left">
            {!projectId && <span className="collab-capability-note">未关联项目，可讨论和派发任务。绑定项目后才能写入文件、运行命令或打开预览。</span>}
            {projectId && onOpenConfig && (
              <button type="button" className="collab-status-chip" onClick={onOpenConfig}>
                <Zap aria-hidden="true" />
                <span>工作区设置</span>
              </button>
            )}
            <span className={`collab-audience-indicator${hasWakeTarget ? " is-active" : ""}`}>
              <span className="collab-audience-dot" aria-hidden="true" />
              <span>{audience}</span>
            </span>
          </div>
          <span className="collab-composer-shortcut">Enter 发送 · Shift+Enter 换行</span>
        </div>
      </div>
    </div>
  );
});
