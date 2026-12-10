import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { Dialog, DialogContent, DialogTitle } from "../src/components/ui/dialog";
import { ScopedSubagentDialog } from "../src/components/ScopedSubagentDialog";
import type { ScopedSubagentState } from "../src/hooks/use-scoped-subagent";

let current: ScopedSubagentState;
vi.mock("../src/hooks/use-scoped-subagent", () => ({ useScopedSubagent: () => current }));
let host: HTMLDivElement, root: Root;
const run = { id: "run-a", request_key: "key", status: "running" as const, trace_id: "trace-a", root_span_id: "span-a", created_at: 1, finished_at: null, code: null, stop_requested: false };
const handle = { fence: "a".repeat(64), activation_id: "activation-a", task_id: "task-a", runId: "run-a" };
function fixture(): ScopedSubagentState {
  return {
    identity: "identity-a", scope: { principal_id: "owner", generation: 1, workspace_id: "ws", session_id: "session-a", peer_session_id: null, peer: null, range: "root_turn", root_turn_id: "root-turn", tree_id: "tree-a", agent_id: "child-a", task_id: "task-a", activation_id: "activation-a", run_id: "run-a", binding_revision: null, project_id: null, project_access_revision: null, capabilities: { read: true, write: true, approve: true }, fence: handle.fence, selected: { task_id: "task-a", activation_id: "activation-a", owner_turn_id: "root-turn", source_version: 1 } },
    runs: [{ run_id: "run-a", task_id: "task-a", activation_id: "activation-a", agent_id: "child-a", tree_id: "tree-a", owner_session_id: "session-a", owner_turn_id: "root-turn", source_version: 1, created_at: 1, status: "running", code: null, trace_id: "trace-a", root_span_id: "span-a" }],
    run, events: [{ run_id: "run-a", event_id: "event-1", seq: 0, kind: "text", data: { step_index: 0, text: "子代理输出" }, at: 1 }], approvals: [], interactions: { mode: "execute", revision: 0, pending: [] }, trace: null, traceError: "", nextCursor: null, eventCursor: null, loading: false, error: "", busy: false, receipt: "", canWrite: true, canApprove: true,
    canFollowup: false, followup: vi.fn(async () => false), operationTarget: vi.fn(() => handle), reload: vi.fn(), send: vi.fn(async () => false), control: vi.fn(async () => true), approve: vi.fn(async () => true), interaction: vi.fn(async () => undefined), loadTrace: vi.fn(async () => undefined), moreEvents: vi.fn(async () => undefined), moreRuns: vi.fn(), selectRun: vi.fn(),
  };
}
const target = { workspace: "ws", sessionId: "session-a", agentId: "child-a", rootTurnId: "root-turn", identityKey: "parent-1" };
async function render() { await act(async () => root.render(<ScopedSubagentDialog apiKey="test" target={target} canWrite canApprove onClose={vi.fn()}/>)); }
function button(label: string): HTMLButtonElement { const found = [...document.querySelectorAll<HTMLButtonElement>("button")].find(item => item.textContent?.trim() === label); expect(found, label).toBeTruthy(); return found!; }
async function fill(text: string) { const input = document.querySelector("#scoped-child-message")!; await act(async () => { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input, text); input.dispatchEvent(new Event("input", { bubbles: true })); }); }
beforeEach(() => { current = fixture(); host = document.createElement("div"); document.body.append(host); root = createRoot(host); (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true; });
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); });

test("guidance preserves failed draft and clears only the accepted original", async () => {
  await render(); await fill("核对授权链");
  await act(async () => button("发送").click());
  expect(current.send).toHaveBeenLastCalledWith("核对授权链", "auto", handle);
  expect(document.querySelector<HTMLTextAreaElement>("textarea")!.value).toBe("核对授权链");
  vi.mocked(current.send).mockResolvedValue(true);
  await act(async () => button("发送").click());
  expect(document.querySelector<HTMLTextAreaElement>("textarea")!.value).toBe("");
});

test("confirmation retains the exact captured child handle", async () => {
  await render(); await act(async () => button("中断").click());
  expect(current.control).not.toHaveBeenCalled();
  current = { ...current, operationTarget: vi.fn(() => ({ ...handle, task_id: "new-task", fence: "b".repeat(64) })) };
  await render(); await act(async () => button("确认中断").click());
  expect(current.control).toHaveBeenCalledWith("interrupt", handle);
});

test("historical run shows output and Trace with no mutation controls", async () => {
  current = { ...current, run: { ...run, status: "completed" }, runs: current.runs.map(value => ({ ...value, status: "completed" })), scope: { ...current.scope!, task_id: "task-new", activation_id: "activation-new", capabilities: { read: true, write: false, approve: false } }, canWrite: false, canApprove: false, operationTarget: () => null };
  await render();
  expect(document.querySelector('[aria-label="子代理历史运行"]')).toBeTruthy();
  expect(document.body.textContent).toContain("子代理输出");
  expect(document.querySelector("textarea")).toBeNull();
  expect([...document.querySelectorAll("button")].some(value => ["发送", "中断", "关闭子代理", "允许本次调用", "拒绝"].includes(value.textContent?.trim() ?? ""))).toBe(false);
  await act(async () => button("查看 Trace").click());
  expect(current.loadTrace).toHaveBeenCalledOnce();
  expect(document.querySelector("[data-trace-run]")?.textContent).toBe("run-a");
});

test("Trace failure displays inside its dialog and approval does not grant guidance", async () => {
  current = { ...current, canWrite: false, canApprove: true, traceError: "Trace 暂时无法读取" };
  await render();
  expect(document.querySelector<HTMLTextAreaElement>("textarea")!.disabled).toBe(true);
  await act(async () => button("查看 Trace").click());
  expect(document.querySelector(".scoped-trace-dialog")?.textContent).toContain("Trace 暂时无法读取");
});


test("completed current task keeps host-granted send and close but disables interrupt", async () => {
  current = { ...current, run: { ...run, status: "completed" }, runs: current.runs.map(value => ({ ...value, status: "completed" })) };
  await render();
  expect(document.querySelector('[aria-label="子代理历史运行"]')).toBeNull();
  expect(document.querySelector<HTMLTextAreaElement>("textarea")!.disabled).toBe(false);
  expect(button("中断").disabled).toBe(true);
  expect(button("关闭子代理").disabled).toBe(false);
  await fill("继续核对"); await act(async () => button("发送").click());
  expect(current.send).toHaveBeenCalledWith("继续核对", "auto", handle);
});

test("Trace and confirmation reuse one nested popup and Escape returns one view", async () => {
  const parentClosed = vi.fn(), childClosed = vi.fn();
  await act(async () => root.render(<Dialog open onOpenChange={open => { if (!open) parentClosed(); }}><DialogContent><DialogTitle>成员详情</DialogTitle><ScopedSubagentDialog apiKey="test" target={target} canWrite canApprove onClose={childClosed}/></DialogContent></Dialog>));
  expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(2);
  expect(document.querySelectorAll('.scoped-child-backdrop')).toHaveLength(1);
  await act(async () => button("查看 Trace").click());
  expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(2);
  expect(document.querySelector('#scoped-child-message')).toBeNull();
  expect(document.activeElement?.textContent).toBe("子代理 Trace");
  await act(async () => document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true })));
  expect(document.querySelector('#scoped-child-message')).toBeTruthy();
  expect(parentClosed).not.toHaveBeenCalled(); expect(childClosed).not.toHaveBeenCalled();
  expect(document.activeElement).toBe(button("查看 Trace"));
  await act(async () => button("中断").click());
  expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(2);
  await act(async () => button("取消").click());
  expect(document.activeElement).toBe(button("中断"));
});


test("completed current task submits an explicit host followup only after send and preserves a rejected draft", async () => {
  current = { ...current, run: { ...run, status: "completed" }, runs: current.runs.map(row => ({ ...row, status: "completed" })), canWrite: false, canFollowup: true, scope: { ...current.scope!, capabilities: { read: true, write: false, approve: false } } };
  await render();
  expect(current.followup).not.toHaveBeenCalled();
  const input = document.querySelector<HTMLTextAreaElement>("textarea")!;
  expect(input.disabled).toBe(false);
  expect(document.querySelector<HTMLSelectElement>('[aria-label="子代理消息投递方式"]')!.disabled).toBe(true);
  await fill("明确继续核对"); await act(async () => button("发送").click());
  expect(current.followup).toHaveBeenCalledWith("明确继续核对"); expect(current.send).not.toHaveBeenCalled();
  expect(input.value).toBe("明确继续核对");
  vi.mocked(current.followup).mockResolvedValue(true);
  await act(async () => button("发送").click()); expect(input.value).toBe("");
  current = { ...current, scope: { ...current.scope!, task_id: "new-task" } };
  await render(); expect(document.querySelector("textarea")).toBeNull();
});
