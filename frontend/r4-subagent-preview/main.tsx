import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { ArrowUpRight } from "lucide-react";
import { SubagentPanel, SubagentStatus, SubagentApprovals, type SubagentsState } from "../src/components/SubagentPanel";
import { Button } from "../src/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "../src/components/ui/dialog";
import { memberTitle, subagentState, type WakeMode } from "../src/lib/subagent-contracts";
import type { ApprovalRecord } from "../src/lib/session-presentation";
import type { SessionState } from "../src/hooks/use-session";
import { approvalFor, detailFor, members, scenarios, type Scenario } from "./fixtures";
import "../src/styles/fonts.css";
import "../src/index.css";
import "../src/styles/chat-workbench.css";
import "../src/styles/workbench-refinements.css";
import "../src/styles/approved-workbench.css";
import "../src/styles/approved-workbench-adapters.css";
import "./preview.css";

const labels = { running: "运行中", approval: "等待批准", completed: "已完成", error: "失败", idle: "空闲", closed: "已关闭" };
const initialScenario = new URL(location.href).searchParams.get("scenario") as Scenario;
function App() {
  const [scenario, setScenario] = useState<Scenario>(scenarios.some(s => s.id === initialScenario) ? initialScenario : "normal");
  const [agents, setAgents] = useState(() => members(initialScenario === "long"));
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [open, setOpen] = useState(false), [approvalOpen, setApprovalOpen] = useState(false);
  const [file, setFile] = useState<string | null>(null), [traceOpen, setTraceOpen] = useState(false);
  const [receipt, setReceipt] = useState(""), [approvalReceipt, setApprovalReceipt] = useState("");
  const [messages, setMessages] = useState<Record<string, { text: string; wake: WakeMode }[]>>({});
  const [theme, setTheme] = useState("bright");
  const [fixtureEpoch, setFixtureEpoch] = useState(0);
  const selected = agents.find(a => a.agent_id === selectedId) ?? null;
  const unavailable = scenario === "revoked" || scenario === "empty";
  const canWrite = !["readonly", "revoked", "offline"].includes(scenario);
  const canApprove = canWrite && scenario !== "noapprove";
  useEffect(() => { document.documentElement.dataset.theme = theme; }, [theme]);
  function reset(next: Scenario) {
    setScenario(next); setAgents(members(next === "long")); setSelectedId(null); setOpen(false);
    setApprovalOpen(false); setReceipt(""); setApprovalReceipt(""); setMessages({}); setFixtureEpoch(value => value + 1);
    const url = new URL(location.href); url.searchParams.set("scenario", next); history.replaceState(null, "", url);
  }
  const detail = selected ? detailFor(selected, scenario === "long") : null;
  if (detail && selected) for (const [index, message] of (messages[selected.agent_id] ?? []).entries()) {
    detail.messages.push({ seq: index + 2, id: `followup-${index}`, kind: "message", wake: message.wake,
      body: { text: message.text }, sender_id: "fixture-owner", task_id: selected.current_task_id, accepted_at: index + 5 });
  }
  const chat = { canWrite, canApprove, ready: true, actor: { principal_id: "fixture-owner", generation: 1 },
    workspace: "workspace-demo", id: "peer-alpha-session", session: { status: "open", archived_at: null, deleted_at: null },
    execution: { policy: { project_id: "project-demo", project_access: "write" } } } as unknown as SessionState;
  const state: SubagentsState = {
    members: unavailable ? [] : agents, selectedId, detail, available: !unavailable, loading: false, detailLoading: false,
    error: scenario === "offline" ? "子代理列表暂时无法读取" : "", detailError: "", approvalError: "",
    busy: false, hasMore: false, receipt, approvalReceipt,
    approvalItems: agents.filter(a => a.task?.status === "awaiting_approval").map(agent => ({ agent, approval: approvalFor(agent) })),
    select: (id: string) => { setSelectedId(id); setReceipt(""); },
    reload: () => { if (scenario === "offline") setScenario("normal"); setReceipt("已重新读取子代理状态"); },
    loadMore: async () => undefined,
    send: async (text: string, wake: WakeMode) => {
      if (!selected || !canWrite) return false;
      setMessages(previous => ({ ...previous, [selected.agent_id]: [...(previous[selected.agent_id] ?? []), { text, wake }] }));
      setReceipt(wake === "queue_only" ? "已发送，等待当前任务结束后处理" : "已发送，将在下一次输入边界送达");
      return true;
    },
    control: async (action: "interrupt" | "close", expected?: { agentId: string; activationId: string | null; taskId: string | null }) => {
      if (!canWrite || !selected) return false;
      if (scenario === "conflict") { setReceipt("任务已更新，请重新读取后操作"); return false; }
      const id = expected?.agentId ?? selected.agent_id;
      setAgents(previous => previous.map(a => a.agent_id === id ? { ...a, status: action === "close" ? "closed" : a.status,
        task: a.task ? { ...a.task, status: "interrupted" } : null } : a));
      setReceipt(action === "close" ? "已关闭子代理及其后代" : "已请求中断，子代理将在安全边界停止");
      return true;
    },
    approve: async (id: string, _approval: ApprovalRecord, allow: boolean) => {
      if (!canApprove) return false;
      setAgents(previous => previous.map(a => a.agent_id === id ? { ...a, task: a.task ? { ...a.task, status: allow ? "running" : "interrupted" } : null } : a));
      setApprovalReceipt(allow ? "已批准该工具调用" : "已拒绝该工具调用");
      return true;
    },
  };
  return <>
    <aside className="r4-fixture-controls" aria-label="样板场景">
      <label>场景<select id="scenario" value={scenario} onChange={e => reset(e.target.value as Scenario)}>{scenarios.map(s => <option key={s.id} value={s.id}>{s.label}</option>)}</select></label>
      <label>外观<select id="theme" value={theme} onChange={e => setTheme(e.target.value)}><option value="bright">浅色</option><option value="dark">深色</option></select></label>
    </aside>
    <main className="workbench-shell r4-preview">
      <article className="r4-member-detail">
        <header><h1>alpha · 执行环境与能力</h1><p className="text-muted-foreground text-sm">显示该成员在此会话中的执行配置记录。</p></header>
        <dl className="r4-scope"><dt>会话</dt><dd>peer-alpha-session</dd><dt>运行</dt><dd>peer-alpha-run</dd></dl>
        <section aria-labelledby="children-title"><h2 id="children-title">子代理</h2>
          {scenario === "revoked" ? <p role="alert" className="text-destructive text-sm">当前身份无权读取此执行记录。</p>
            : scenario === "empty" ? <p role="status" className="text-muted-foreground text-sm">这次执行没有后台子代理。</p>
            : <><ul className="divide-y text-sm r4-members">{agents.map(member => <li key={member.agent_id} className="flex items-center gap-2 py-1.5">
              <SubagentStatus member={member}/><span className="r4-member-title">{memberTitle(member)}<code className="text-muted-foreground">{member.path}</code></span>
              <span className="text-muted-foreground ml-auto">{labels[subagentState(member)]}</span>
              <Button variant="ghost" size="sm" data-open-agent={member.agent_id} onClick={() => { setSelectedId(member.agent_id); setApprovalOpen(false); setOpen(true); setReceipt(""); }}>查看<ArrowUpRight aria-hidden="true"/></Button>
            </li>)}</ul>{scenario === "offline" && <p role="status" className="text-destructive text-sm">子代理列表暂时无法读取，操作已暂停。<Button variant="outline" size="sm" onClick={() => setScenario("normal")}>重试读取</Button></p>}</>}
        </section>
      </article>
    </main>
    <Dialog key={fixtureEpoch} open={open && !unavailable} onOpenChange={setOpen}>
      <DialogContent className={`dev-dialog r4-child-dialog${approvalOpen ? " r4-show-approvals" : ""}`} aria-describedby="child-dialog-description">
        <DialogHeader><DialogTitle>{approvalOpen ? "alpha · 子代理工具审批" : "alpha · 后台子代理"}</DialogTitle><p id="child-dialog-description" className="text-muted-foreground text-sm">{approvalOpen ? "每项操作显示实际发起的子代理。" : "查看当前成员的子代理执行，消息只发给所选子代理。"}</p></DialogHeader>
        <div className="r4-panel-host workbench-shell" hidden={approvalOpen}><SubagentPanel state={state} chat={chat} onOpenFile={setFile} onShowApproval={() => setApprovalOpen(true)}/></div>
        {approvalOpen && <div className="r4-approval-body workbench-shell"><SubagentApprovals state={state} chat={chat}/>{!state.approvalItems.length && <p role="status">没有等待审批的子代理工具调用。</p>}</div>}
        <div className="r4-footer">{approvalOpen ? <Button variant="outline" onClick={() => setApprovalOpen(false)}>返回子代理</Button> : <><Button variant="outline" disabled={!selected?.task?.run_id} onClick={() => setTraceOpen(true)}>查看 Trace</Button><Button variant="outline" onClick={() => { setOpen(false); setApprovalOpen(false); }}>返回成员详情</Button></>}</div>
      </DialogContent>
    </Dialog>
    <Dialog open={traceOpen && open} onOpenChange={setTraceOpen}><DialogContent className="dev-dialog" aria-describedby="trace-description"><DialogHeader><DialogTitle>子代理运行定位</DialogTitle><p id="trace-description">{selected ? memberTitle(selected) : ""}</p></DialogHeader><dl className="r4-scope"><dt>会话</dt><dd>peer-alpha-session</dd><dt>子运行</dt><dd>{selected?.task?.run_id}</dd></dl><p className="text-muted-foreground text-sm">正式接线将打开该子运行的 Trace。</p><Button variant="outline" onClick={() => setTraceOpen(false)}>返回</Button></DialogContent></Dialog>
    <Dialog open={!!file} onOpenChange={value => { if (!value) setFile(null); }}><DialogContent className="dev-dialog"><DialogHeader><DialogTitle>{file}</DialogTitle></DialogHeader><p>任务产物会在获权项目的现有文件查看器中打开。</p></DialogContent></Dialog>
  </>;
}
createRoot(document.getElementById("root")!).render(<App/>);
