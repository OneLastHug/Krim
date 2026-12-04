import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { CornerDownLeft, Plus, Users } from "lucide-react";
import { RequestError, request } from "../../api";
import { chatReason } from "../../lib/copy";
import { Button } from "../../components/ui/button";
import { Textarea } from "../../components/ui/textarea";
import { MessageMarkdown } from "../../components/messages/MessageMarkdown";
import ExecutionDetails from "./ExecutionDetails";
import { allAgents, deliveryLabels, latestDeliveries, messageIntent, roomPath, type Destination, type Mention } from "./contracts";
import { useRoom } from "./use-collaboration";
import "./collaboration.css";

type Props = { apiKey: string; workspace: string; roomId: string; canWrite: boolean; canApprove: boolean; refresh: number; onInvite: () => void; onTrace: (sessionId: string, turnId: string) => void };

export default function CollaborationThread({ apiKey, workspace, roomId, canWrite, canApprove, refresh, onInvite, onTrace }: Props) {
  const [updates, setUpdates] = useState(0);
  const { thread, error } = useRoom(apiKey, workspace, roomId, refresh + updates);
  const [memberId, setMemberId] = useState("");
  const [draft, setDraft] = useState("");
  const [mentions, setMentions] = useState<Mention[]>([]);
  const [pending, setPending] = useState<ReturnType<typeof messageIntent> | null>(null);
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState("");
  const mounted = useRef(false), inFlight = useRef(false), composing = useRef(false);
  const input = useRef<HTMLTextAreaElement>(null), scroll = useRef<HTMLDivElement>(null);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useLayoutEffect(() => {
    const el = input.current;
    if (!el) return;
    const resize = () => {
      const limit = Math.max(20, Math.min(220, window.innerHeight * .34));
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
    return () => { observer?.disconnect(); window.removeEventListener("resize", resize); document.fonts?.removeEventListener("loadingdone", resize); };
  }, [draft, !!thread]);
  const follow = useRef(true);
  useLayoutEffect(() => {
    if (scroll.current && follow.current) scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [thread?.messages]);
  if (!thread) return <div className="capability-page" role="status">{error || "正在读取协作会话…"}</div>;

  const { room, members, messages, roles, deliveries } = thread;
  const roleName = (id: string) => roles.find(role => role.configuration.agent.agent_id === id)?.configuration.name ?? id;
  const agents: Destination[] = members.filter(member => member.participant.kind === "agent" && member.status !== "left").map(member => ({ id: member.participant.id, name: roleName(member.participant.id) }));
  const choices: Mention[] = [allAgents, ...agents.map(agent => ({ ...agent, token: `@${agent.name}${agent.name === "全体成员" || agents.filter(other => other.name === agent.name).length > 1 ? `（${agent.id}）` : ""}` }))];
  const matches = !canWrite || sending || pending || room.kind === "direct" ? null : /(^|\s)@([^\s@]*)$/.exec(draft.slice(0, input.current?.selectionStart ?? draft.length));
  const candidates = matches ? choices.filter(item => item.token.toLocaleLowerCase().startsWith(`@${matches[2]!.toLocaleLowerCase()}`)) : [];
  const activity = latestDeliveries(messages, deliveries);
  const currentMember = agents.find(agent => agent.id === memberId);
  const intent = messageIntent(draft, room.kind, mentions, agents, "preview");
  const audience = room.kind === "direct" ? `仅发给 ${agents[0]?.name ?? "私聊成员"}`
    : intent.audience.kind === "all_agents" ? "将唤醒：全体成员"
      : intent.audience.agent_ids?.length ? `将唤醒：${intent.audience.agent_ids.map(roleName).join("、")}` : "未提及成员时，仅记录消息";
  function pick(item: Mention) {
    if (!matches) return;
    const end = input.current?.selectionStart ?? draft.length;
    const start = matches.index + matches[1]!.length;
    setDraft(`${draft.slice(0, start)}${item.token} ${draft.slice(end)}`);
    setMentions(previous => [...previous.filter(old => old.id !== item.id), item]);
    requestAnimationFrame(() => { input.current?.focus(); input.current?.setSelectionRange(start + item.token.length + 1, start + item.token.length + 1); });
  }
  async function send() {
    if (inFlight.current || !canWrite || !draft.trim() || composing.current) return;
    const body = pending ?? messageIntent(draft.trim(), room.kind, mentions, agents, crypto.randomUUID());
    inFlight.current = true;
    setPending(body); setSending(true); setSendError("");
    try {
      await request(`${roomPath(workspace, roomId)}/messages`, apiKey, body);
      if (!mounted.current) return;
      setPending(null); setDraft(""); setMentions([]); follow.current = true;
      setUpdates(value => value + 1);
      requestAnimationFrame(() => input.current?.focus());
    } catch (error) {
      if (!mounted.current) return;
      if (error instanceof RequestError && [401, 403, 404, 422, 429].includes(error.status)) {
        setPending(null); setSendError(chatReason(error));
      } else setSendError("提交结果未确认。重试会使用原请求，不会重复发送。");
    } finally { inFlight.current = false; if (mounted.current) setSending(false); }
  }
  const rejected = new Map<string, string>([["not_member", "已不在会话"], ["agent_unavailable", "成员不可用"], ["permission_denied", "无权唤醒"]]);
  return <section className="chat-workbench collaboration-thread" aria-label="协作会话">
    <div className="chat-main">
      <nav className="collaboration-members" aria-label="成员执行状态">
        {agents.map(agent => {
          const delivery = activity.get(agent.id);
          const state = members.find(member => member.participant.kind === "agent" && member.participant.id === agent.id)?.status;
          return <Button key={agent.id} variant="ghost" onClick={() => setMemberId(agent.id)} title={`查看 ${agent.name} 的执行详情`}><strong>{agent.name}</strong><span>{state === "paused" ? "已暂停" : delivery ? deliveryLabels[delivery.status] ?? delivery.status : "暂无执行"}</span></Button>;
        })}
        {canWrite && room.kind === "group" && <Button variant="ghost" className="icon-button" aria-label="邀请成员" title="邀请成员" onClick={onInvite}><Users aria-hidden="true"/></Button>}
      </nav>
      <div className="chat-history-shell"><div className="chat-transcript" ref={scroll} aria-label="协作消息" onScroll={event => {
        const el = event.currentTarget; follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 90;
      }}><div className="chat-thread">
        {!messages.length && <div className="chat-empty"><h2>开始会话</h2><p>{room.kind === "direct" ? audience : "未提及成员时，仅记录消息。"}</p></div>}
        {messages.map(message => <article key={message.id} className="collaboration-message chat-turn">
          <div className="collaboration-message-heading">
            {message.sender.kind === "agent" ? <Button variant="ghost" size="sm" disabled={!agents.some(agent => agent.id === message.sender.id)} onClick={() => setMemberId(message.sender.id)}>{roleName(message.sender.id)}</Button> : <strong>{message.sender.id === room.owner_id ? "会话创建者" : message.sender.id}</strong>}
            {message.audience.agent_ids.length > 0 && <small>发给 {message.audience.agent_ids.map(roleName).join("、")}</small>}
          </div>
          <div className={message.sender.kind === "human" ? "chat-user-message" : "chat-answer"}>{message.content.map((block, index) => {
            if (block.kind === "text" && block.text) return message.sender.kind === "agent" ? <MessageMarkdown key={index} text={block.text} onCopy={async text => { try { await navigator.clipboard.writeText(text); return true; } catch { return false; } }}/> : <p key={index} className="chat-user-text">{block.text}</p>;
            if (block.kind === "quote" && block.text) return <blockquote key={index}>{block.text}</blockquote>;
            if (block.kind === "mention" && block.target) return <span key={index}>@{block.target === "all_agents" ? "全体成员" : roleName(block.target.id)}</span>;
            if (block.kind === "artifact_ref" && block.artifact) return <p key={index}>{block.artifact.name}</p>;
            return null;
          })}</div>
          {!!message.audience.rejected.length && <p className="chat-partial-note">未唤醒：{message.audience.rejected.map(item => `${roleName(item.agent_id)}（${rejected.get(item.code) ?? item.code}）`).join("、")}</p>}
        </article>)}
      </div></div></div>
      {(error || sendError) && <p className="chat-future-notice" role="alert">{sendError || error}</p>}
      {!canWrite && <p className="chat-future-notice" role="status">此工作区仅可查看。</p>}
      <form className="chat-composer collaboration-composer" onSubmit={event => { event.preventDefault(); void send(); }}>
        <Button type="button" className="composer-add" variant="ghost" title="添加" aria-label="添加" disabled><Plus aria-hidden="true"/></Button>
        {candidates.length > 0 && <div className="collaboration-mentions" aria-label="选择提及成员">{candidates.map(item => <Button key={item.id} type="button" size="sm" variant="ghost" onClick={() => pick(item)}>{item.token}</Button>)}</div>}
        <Textarea id="agent-chat-prompt" aria-label="协作消息" ref={input} rows={1} value={draft} disabled={!canWrite || sending || !!pending} placeholder={room.kind === "direct" ? `发消息给 ${agents[0]?.name ?? "私聊成员"}…` : "输入消息，@ 提及成员…"} onChange={event => setDraft(event.target.value)} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDown={event => {
          if (event.key === "Enter" && !event.shiftKey && !composing.current && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
            event.preventDefault(); if (candidates.length) pick(candidates[0]!); else void send();
          }
        }}/>
        <div className="chat-compose-actions"><Button className="chat-send" type="submit" variant="ghost" aria-label={pending && !sending ? "重试发送" : "发送"} title={pending && !sending ? "重试发送" : "发送"} disabled={!canWrite || sending || !draft.trim()}><CornerDownLeft aria-hidden="true"/></Button></div>
      </form>
      <div className="chat-controls collaboration-audience">{audience}</div>
    </div>
    {currentMember && <ExecutionDetails key={`${room.visibility_revision}:${currentMember.id}`} apiKey={apiKey} workspace={workspace} roomId={roomId} memberId={currentMember.id} memberName={currentMember.name} canWrite={canWrite} canApprove={canApprove} refresh={room.event_seq + updates} onClose={() => setMemberId("")} onChanged={() => setUpdates(value => value + 1)} onTrace={onTrace}/>}
  </section>;
}
