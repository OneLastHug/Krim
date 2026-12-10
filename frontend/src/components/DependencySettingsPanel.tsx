import { useEffect, useRef, useState, type ReactNode } from "react";
import { Download, RefreshCw, ShieldCheck } from "lucide-react";
import { object, request, RequestError } from "../api";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { KrimSelect } from "./ui/krim-select";
import "./dependency-settings.css";

type Settings = {
  project_id: string; revision: number; mode: string; status: string;
  hosts: string[]; standard_hosts: string[]; expires_at: number | null;
  actor_id: string; actor_generation: number; can_manage: boolean; can_write: boolean;
};
type Task = { id: string; state: string; code?: string | null; process_id?: string | null; cwd: string };
type PreparationRequest = { workspace_id: string; session_id: string; turn_id: string; state: string };
type Pending = { kind: "settings" | "prepare"; body: Record<string, unknown> };
const labels: Record<string, string> = {
  unconfigured: "尚未配置", offline: "离线开发", ready: "已就绪", expired: "授权已过期",
  revoked: "授权已撤销", changed: "下载策略已变更，请重新确认", preparing: "正在准备",
  installing: "正在安装", verifying: "正在验证", failed: "准备失败", cancelled: "已取消",
  unknown: "结果待核实", queued: "等待执行", running: "正在执行", completed: "执行已结束",
  interrupted: "已中断", awaiting_approval: "等待确认",
};
const errors: Record<string, string> = {
  dependency_manifest_missing: "项目中没有受支持的依赖清单，请先让 Agent 创建项目。",
  dependency_manifest_changed: "依赖清单已变化，请重新准备。",
  dependency_manager_unsupported: "当前仅支持 npm 和 pip，请选择匹配的工具链。",
  dependency_install_failed: "安装未完成，请查看原执行输出中的包源、版本或编译错误。",
  permission_denied: "当前身份无权进行此操作。", revision_conflict: "配置已更新，请刷新后重试。",
  environment_not_ready: "请先准备完整开发环境。", provider_not_configured: "请先配置可用的开发模型。",
};
function parseSettings(raw: unknown): Settings {
  const value = object(raw);
  if (typeof value.project_id !== "string" || !Number.isInteger(value.revision)
    || typeof value.mode !== "string" || typeof value.status !== "string"
    || !Array.isArray(value.hosts) || !value.hosts.every(item => typeof item === "string")
    || !Array.isArray(value.standard_hosts) || !value.standard_hosts.every(item => typeof item === "string")
    || typeof value.actor_id !== "string" || !Number.isInteger(value.actor_generation)
    || typeof value.can_manage !== "boolean") throw new Error("依赖配置响应无效");
  return value as unknown as Settings;
}
function message(error: unknown): string {
  return error instanceof RequestError ? errors[error.code] ?? `操作未完成：${error.code}` : "读取或保存未完成，请重试核实。";
}
function Row({ children }: { children: ReactNode }) {
  return <div className="dependency-row">{children}</div>;
}

export function DependencySettingsPanel(props: { projectId: string; apiKey: string; canWrite: boolean; runtimeReady?: boolean; sourceSessionId?: string }) {
  return <DependencyPanel key={props.projectId + ":" + props.apiKey} {...props} />;
}

function DependencyPanel({ projectId, apiKey, canWrite, runtimeReady = false, sourceSessionId }: {
  projectId: string; apiKey: string; canWrite: boolean; runtimeReady?: boolean; sourceSessionId?: string;
}) {
  const base = `/v2/me/development/projects/${encodeURIComponent(projectId)}`;
  const [settings, setSettings] = useState<Settings | null>(null);
  const [mode, setMode] = useState("standard"), [hosts, setHosts] = useState("");
  const [days, setDays] = useState("7"), [tasks, setTasks] = useState<Task[]>([]);
  const [notice, setNotice] = useState(""), [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [preparation, setPreparation] = useState<PreparationRequest | null>(null);
  const [approvals, setApprovals] = useState<Record<string, unknown>[]>([]);
  const [output, setOutput] = useState<{ taskId: string; text: string; cursor: number; eof: boolean } | null>(null);
  const alive = useRef(true), writeFlight = useRef(false), revision = useRef(-1);
  const storageKey = settings ? `krim:dependencies:${settings.actor_id}:${settings.actor_generation}:${projectId}` : null;
  const taskBase = preparation ? `/v2/workspaces/${encodeURIComponent(preparation.workspace_id)}/sessions/${encodeURIComponent(preparation.session_id)}/turns/${encodeURIComponent(preparation.turn_id)}` : null;

  async function load(signal?: AbortSignal) {
    const value = parseSettings(await request(base + "/dependency-settings", apiKey, undefined, signal));
    if (!alive.current || signal?.aborted) return;
    if (value.project_id !== projectId) throw new Error("项目配置不匹配");
    setSettings(value);
    if (revision.current !== value.revision) {
      revision.current = value.revision;
      setMode(value.mode === "unconfigured" ? "standard" : value.mode);
      setHosts(value.hosts.filter(host => !value.standard_hosts.includes(host)).join("\n"));
    }
    const raw = await request(base + "/dependency-preparations", apiKey, undefined, signal);
    if (!alive.current || signal?.aborted) return;
    if (!Array.isArray(raw)) throw new Error("依赖准备响应无效");
    setTasks(raw.filter(item => typeof item === "object" && item !== null && typeof item.id === "string" && typeof item.state === "string") as Task[]);
  }
  useEffect(() => {
    alive.current = true;
    const controller = new AbortController();
    void load(controller.signal).catch(error => { if (alive.current && !controller.signal.aborted) setNotice(message(error)); });
    return () => { alive.current = false; controller.abort(); };
  }, []);
  useEffect(() => {
    if (!storageKey) return;
    try {
      const saved = localStorage.getItem(storageKey);
      if (saved) {
        const value = JSON.parse(saved);
        if (["settings", "prepare"].includes(value.kind) && typeof value.body?.request_key === "string") {
          setPending(value); setNotice("有一项操作尚未确认，请核实原请求。其他项目不受影响。");
        }
      }
      const active = localStorage.getItem(storageKey + ":active");
      if (active) {
        const value = JSON.parse(active);
        if ([value.workspace_id, value.session_id, value.turn_id].every(item => typeof item === "string")) setPreparation(value);
      }
    } catch { setNotice("无法读取本地恢复记录，请检查浏览器存储。"); }
  }, [storageKey]);
  useEffect(() => {
    if (!taskBase) return;
    let flight = false;
    const controller = new AbortController();
    const poll = async () => {
      if (flight) return;
      flight = true;
      try {
        const turn = object(await request(taskBase, apiKey, undefined, controller.signal));
        const pendingApprovals = await request(taskBase + "/approvals", apiKey, undefined, controller.signal);
        if (!alive.current || controller.signal.aborted) return;
        setPreparation(previous => previous ? { ...previous, state: String(turn.status) } : null);
        setApprovals(Array.isArray(pendingApprovals) ? pendingApprovals.map(object) : []);
        await load(controller.signal);
        if (["completed", "failed", "cancelled", "interrupted"].includes(String(turn.status))) {
          clearInterval(timer);
          if (storageKey) localStorage.removeItem(storageKey + ":active");
          if (turn.code) setNotice(errors[String(turn.code)] ?? `执行结果：${String(turn.code)}`);
        }
      } catch (error) { if (alive.current && !controller.signal.aborted) setNotice(message(error)); }
      finally { flight = false; }
    };
    const timer = setInterval(() => { void poll(); }, 3000);
    void poll();
    return () => { controller.abort(); clearInterval(timer); };
  }, [taskBase, storageKey]);

  async function mutate(kind: Pending["kind"]) {
    if (!settings || !storageKey || writeFlight.current) return;
    writeFlight.current = true; setBusy(true); setNotice("");
    const intent = pending ?? { kind, body: kind === "settings" ? {
      request_key: crypto.randomUUID(), expected_revision: settings.revision, mode,
      hosts: mode === "custom" ? hosts.split(/[\s,，]+/).filter(Boolean) : [], duration_days: Number(days),
    } : { request_key: crypto.randomUUID(), manager: "auto", cwd: ".", ...(sourceSessionId ? { source_session_id: sourceSessionId } : {}) } };
    let sent = false;
    try {
      localStorage.setItem(storageKey, JSON.stringify(intent));
      setPending(intent); sent = true;
      const value = await request(base + (intent.kind === "settings" ? "/dependency-settings" : "/dependency-preparations"), apiKey, intent.body, undefined, intent.kind === "settings" ? "PUT" : "POST");
      if (!alive.current) return;
      if (intent.kind === "prepare") {
        const result = object(value);
        if (![result.workspace_id, result.session_id, result.turn_id].every(item => typeof item === "string")) throw new Error("准备请求响应无效");
        localStorage.setItem(storageKey + ":active", JSON.stringify(result));
        setPreparation(result as unknown as PreparationRequest);
      }
      localStorage.removeItem(storageKey); setPending(null);
      sent = false;
      setNotice(intent.kind === "settings" ? "下载配置已保存，后续命令使用新配置。" : "已提交依赖准备任务，可在这里查看状态和确认请求。");
      await load();
    } catch (error) {
      if (!alive.current) return;
      const rejected = error instanceof RequestError && [401, 403, 404, 409, 422].includes(error.status)
        && ["unauthorized", "permission_denied", "project_readonly", "revision_conflict", "invalid_input", "key_conflict"].includes(error.code);
      if (rejected) { localStorage.removeItem(storageKey); setPending(null); }
      setNotice(message(error) + (sent && !rejected ? " 请核实原请求，避免重复提交。" : ""));
    } finally { if (alive.current) setBusy(false); writeFlight.current = false; }
  }
  async function approve(approval: Record<string, unknown>, allow: boolean) {
    if (!taskBase || busy) return;
    setBusy(true);
    try {
      await request(taskBase + "/approvals/" + encodeURIComponent(String(approval.request_id)), apiKey, {
        request_key: crypto.randomUUID(), allow, call_id: approval.call_id,
        arguments_hash: approval.arguments_hash, tool_hash: approval.tool_hash, scope: "once",
      });
      if (alive.current) setApprovals(previous => previous.filter(item => item.request_id !== approval.request_id));
    } catch (error) { if (alive.current) setNotice(message(error)); }
    finally { if (alive.current) setBusy(false); }
  }

  return <section className="dependency-settings" aria-label="依赖与下载">
    <div className="dependency-heading"><h3><Download aria-hidden="true" />依赖与下载</h3>
      <Button variant="ghost" size="sm" disabled={busy} onClick={() => void load().catch(error => setNotice(message(error)))} aria-label="刷新依赖状态"><RefreshCw aria-hidden="true" /></Button></div>
    <p className="krim-dialog-hint">运行时、依赖下载和测试结果分别核实。Code 与 Agent 共用此项目配置。</p>
    {notice && <p className="krim-dialog-alert" role="status">{notice}</p>}
    {!settings ? <p className="krim-dialog-hint">正在读取依赖配置…</p> : <>
      <div className="krim-stat-grid"><Row><span className="dependency-label">下载授权</span><span>{labels[settings.status] ?? settings.status}</span></Row>
        <Row><span className="dependency-label">有效期</span><span>{settings.expires_at ? new Date(settings.expires_at * 1000).toLocaleString() : "未启用"}</span></Row></div>
      <div className="dependency-fields">
        <KrimSelect label="下载配置" value={mode} onChange={setMode} disabled={busy || !!pending || !settings.can_manage} options={[["standard", "标准开发（推荐）"], ["offline", "离线开发"], ["custom", "自定义下载来源"]]} />
        {mode !== "offline" && <KrimSelect label="授权期限" value={days} onChange={setDays} disabled={busy || !!pending || !settings.can_manage} options={[["7", "7 天"], ["1", "1 天"]]} />}
      </div>
      {mode !== "offline" && <p className="dependency-hosts">标准来源：{settings.standard_hosts.join("、")}</p>}
      {mode === "custom" && <label className="krim-dialog-field"><span>额外来源域名</span><Input aria-label="额外来源域名" placeholder="例如 cdn.example.com，多个域名用空格分隔" value={hosts} onChange={event => setHosts(event.target.value)} disabled={busy || !!pending || !settings.can_manage} /></label>}
      <p className="dependency-boundary"><ShieldCheck aria-hidden="true" />仅授权来源的 HTTPS 下载；安装脚本在项目隔离环境内执行。</p>
      <div className="g-inline-actions">
        {settings.can_manage && <Button variant="outline" size="sm" disabled={busy || !!pending} onClick={() => void mutate("settings")}>{mode === "offline" ? "使用离线配置" : "保存下载配置"}</Button>}
        <Button size="sm" disabled={!canWrite || !settings.can_write || !runtimeReady || busy || !!pending || !!preparation && ["queued", "running"].includes(preparation.state)} onClick={() => void mutate("prepare")}>准备依赖</Button>
        {pending && <Button variant="outline" size="sm" disabled={busy || !canWrite} onClick={() => void mutate(pending.kind)}>核实原请求</Button>}
      </div>
      {!runtimeReady && <p className="krim-dialog-hint">准备完整开发环境后，即可安装项目依赖。</p>}
      {preparation && <p className="krim-dialog-hint" role="status">准备任务：{labels[preparation.state] ?? preparation.state}</p>}
      {preparation && ["queued", "running"].includes(preparation.state) && <Button variant="outline" size="sm" disabled={busy || !canWrite} onClick={async () => {
        if (!taskBase) return;
        setBusy(true);
        try {
          const session = object(await request(taskBase.split("/turns/")[0]!, apiKey));
          await request(taskBase + "/cancel", apiKey, { request_key: crypto.randomUUID(), expected_revision: session.revision });
          if (alive.current) setNotice("已请求取消，将核实进程停止结果。");
        } catch (error) { if (alive.current) setNotice(message(error)); }
        finally { if (alive.current) setBusy(false); }
      }}>取消准备任务</Button>}
      {approvals.map(approval => <div className="krim-dialog-alert" key={String(approval.request_id)}><p>依赖准备需要确认：{String(approval.tool_name ?? approval.name ?? "项目操作")}</p><pre className="dependency-output">{JSON.stringify(approval.arguments ?? approval, null, 2)}</pre><div className="g-inline-actions"><Button variant="outline" size="sm" disabled={busy || !settings.can_manage} onClick={() => void approve(approval, false)}>拒绝</Button><Button size="sm" disabled={busy || !settings.can_manage} onClick={() => void approve(approval, true)}>允许此操作</Button></div></div>)}
      {tasks.slice(0, 5).map(task => <div className="dependency-task" key={task.id}><div><strong>{labels[task.state] ?? task.state}</strong><span>{task.cwd} · {task.id}</span>{task.code && <p>{errors[task.code] ?? task.code}</p>}</div>
        {task.process_id && <Button variant="ghost" size="sm" onClick={async () => {
          try {
            const page = object(await request(base + "/dependency-preparations/" + encodeURIComponent(task.id) + "/output?cursor=" + (output?.taskId === task.id ? output.cursor : 0), apiKey));
            if (alive.current && typeof page.text === "string" && typeof page.next_cursor === "number") setOutput({ taskId: task.id, text: ((output?.taskId === task.id ? output.text : "") + page.text).slice(-65536), cursor: page.next_cursor, eof: page.eof === true });
          } catch (error) { if (alive.current) setNotice(message(error)); }
        }}>{output?.taskId === task.id && !output.eof ? "继续读取输出" : "安装输出"}</Button>}
        {task.process_id && <Button variant="ghost" size="sm" onClick={async () => {
          try {
            const value = object(await request(base + "/dependency-preparations/" + encodeURIComponent(task.id), apiKey));
            if (alive.current) { setTasks(previous => previous.map(item => item.id === task.id ? value as unknown as Task : item)); setNotice(String(value.next_action ?? "状态已刷新")); }
          } catch (error) { if (alive.current) setNotice(message(error)); }
        }}>核实状态</Button>}
        {canWrite && !["ready", "failed", "cancelled"].includes(task.state) && <Button variant="outline" size="sm" disabled={busy} onClick={async () => {
          setBusy(true);
          try { await request(base + "/dependency-preparations/" + encodeURIComponent(task.id) + "/cancel", apiKey, {}); await load(); }
          catch (error) { if (alive.current) setNotice(message(error)); }
          finally { if (alive.current) setBusy(false); }
        }}>取消准备</Button>}</div>)}
      {output && <pre className="dependency-output" aria-label="依赖安装输出">{output.text || "暂无输出"}</pre>}
      <p className="krim-dialog-hint">依赖验证通过后仍需运行项目构建与测试；历史准备结果不代表当前文件一定可用。</p>
    </>}
  </section>;
}
