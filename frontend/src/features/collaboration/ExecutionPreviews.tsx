import { useEffect, useRef, useState } from "react";
import { object, request } from "../../api";
import { parsePreviewBootstrap, previewTargetName } from "../../lib/development-previews";
import { Button } from "../../components/ui/button";

interface Preview { preview_id: string; port: number; state: string }
interface Props {
  apiKey: string; workspace: string; roomId: string; memberId: string;
  deliveryId: string; runId: string; refresh: number;
}
const states: Record<string, string> = { pending: "准备中", ready: "已就绪", stopped: "已停止", revoked: "已撤销", unknown: "状态未知" };

export default function ExecutionPreviews({ apiKey, workspace, roomId, memberId, deliveryId, runId, refresh }: Props) {
  const [previews, setPreviews] = useState<Preview[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);
  const opening = useRef<AbortController | null>(null);
  useEffect(() => { setBusy(false); return () => opening.current?.abort(); }, [apiKey, workspace, roomId, memberId, deliveryId, runId]);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError("");
    const path = `/v2/workspaces/${encodeURIComponent(workspace)}/collaboration/conversations/${encodeURIComponent(roomId)}/agents/${encodeURIComponent(memberId)}/previews?delivery_id=${encodeURIComponent(deliveryId)}&run_id=${encodeURIComponent(runId)}`;
    void request(path, apiKey, undefined, controller.signal).then(raw => {
      const value = object(raw);
      if (value.run_id !== runId || !Array.isArray(value.previews) || value.previews.length > 100) throw new Error("记录格式无效");
      const entries = value.previews.map(item => {
        const entry = object(item);
        if (typeof entry.preview_id !== "string" || !/^preview-[a-f0-9]{64}$/.test(entry.preview_id)
          || typeof entry.port !== "number" || !Number.isInteger(entry.port) || entry.port < 1 || entry.port > 65535
          || typeof entry.state !== "string" || !Object.hasOwn(states, entry.state)) throw new Error("记录格式无效");
        return { preview_id: entry.preview_id, port: entry.port, state: entry.state };
      });
      if (!controller.signal.aborted) setPreviews(entries);
    }).catch(() => {
      if (!controller.signal.aborted) { setPreviews([]); setError("预览读取失败，请重试"); }
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [apiKey, workspace, roomId, memberId, deliveryId, runId, refresh, reload]);

  async function open(previewId: string) {
    if (busy) return;
    const target = previewTargetName();
    const tab = window.open("about:blank", target);
    if (!tab) { setError("请允许打开项目预览窗口"); return; }
    tab.opener = null;
    const controller = new AbortController();
    opening.current = controller;
    setBusy(true); setError("");
    try {
      const bootstrap = parsePreviewBootstrap(await request(`/api/development/previews/${encodeURIComponent(previewId)}/open`, apiKey, {}, controller.signal));
      if (controller.signal.aborted) { tab.close(); return; }
      const form = document.createElement("form"), ticket = document.createElement("input");
      form.method = "POST"; form.action = bootstrap.action; form.target = target; form.hidden = true;
      ticket.type = "hidden"; ticket.name = "ticket"; ticket.value = bootstrap.ticket; form.append(ticket);
      document.body.append(form);
      try { form.submit(); } finally { ticket.value = ""; form.remove(); }
    } catch {
      tab.close();
      if (!controller.signal.aborted) setError("预览打开未完成，请检查服务状态后重试");
    } finally { if (!controller.signal.aborted) setBusy(false); }
  }

  return <div className="collab-field">
    {loading ? <p className="collab-hint" role="status">正在读取项目预览…</p> : previews.length === 0 && !error ? <p className="collab-hint">当前执行尚未登记预览。</p> : null}
    {previews.map(preview => <div className="collab-field" key={preview.preview_id}>
      <span>端口 {preview.port} · {states[preview.state]}</span>
      <Button variant="outline" size="sm" disabled={busy || loading || !["pending", "ready"].includes(preview.state)} onClick={() => void open(preview.preview_id)}>打开项目预览</Button>
    </div>)}
    {error && <p className="collab-hint" role="status">{error}</p>}
    <Button variant="ghost" size="sm" disabled={loading || busy} onClick={() => setReload(value => value + 1)}>刷新预览</Button>
  </div>;
}
