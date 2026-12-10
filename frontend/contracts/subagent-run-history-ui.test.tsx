import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import type { ReactNode } from "react";
import { SubagentRunHistory } from "../src/components/SubagentRunHistory";
import type { ApprovalRecord } from "../src/lib/session-presentation";
import type { SubagentEvent, SubagentRun } from "../src/lib/subagent-contracts";

let root: Root, host: HTMLDivElement;
beforeEach(() => {
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); });

const run = (overrides: Partial<SubagentRun> = {}): SubagentRun => ({ id: "run-old", request_key: "key-run-old", status: "completed",
  trace_id: "trace-run-old", root_span_id: "span-run-old", created_at: 1, finished_at: 4, code: null, stop_requested: false, ...overrides });
const event = (seq: number, kind: string, data: Record<string, unknown>, runId = "run-old"): SubagentEvent =>
  ({ run_id: runId, seq, event_id: `${runId}-${seq}`, kind, data, at: seq });
const approval = (runId = "run-old"): ApprovalRecord => ({ request_id: `approval-${runId}`, run_id: runId, call_id: "call-shell", name: "shell",
  arguments: { command: "pytest -q" }, arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), expires_at: null });
const textData = { step_index: 0, text: "第一轮核对已结束：取消路径与已有结果已记录，后续检查在第二轮继续。" };
const toolStart = event(2, "tool_start", { step_index: 0, call_id: "call-read", name: "read", arguments: { path: "README.md" } });
const toolEnd = event(3, "tool_end", { step_index: 0, call_id: "call-read", name: "read", arguments: { path: "README.md" },
  status: "ok", result_available: true, value: { path: "README.md", content: "# 工作区\n\n只读历史保留完整输出。", lines: 3 }, executor_started: true });

async function render(ui: ReactNode) { await act(async () => root.render(ui)); }
const controlButtons = () => [...host.querySelectorAll("button")].filter(button => /允许|拒绝|发送|中断|关闭|批准/.test(button.textContent ?? ""));

test("completed history renders output, tool results and read-only status", async () => {
  await render(<SubagentRunHistory run={run()} events={[event(1, "text", textData), toolStart, toolEnd]}/>);
  expect(host.querySelector("[data-history-run]")?.getAttribute("data-history-run")).toBe("run-old");
  expect(host.textContent).toContain("第一轮核对已结束");
  expect(host.textContent).toContain("已完成 · 只读");
  const card = host.querySelector(".chat-tool");
  expect(card?.getAttribute("data-state")).toBe("ok");
  expect(card?.querySelector(".chat-tool-output")?.textContent).toContain("# 工作区");
  expect(host.querySelector("textarea, form, input, select")).toBe(null);
  expect(controlButtons()).toEqual([]);
});

test("task and activation metadata render only when provided", async () => {
  await render(<SubagentRunHistory run={run()} events={[event(1, "text", textData)]}/>);
  expect([...host.querySelectorAll("dt")].map(item => item.textContent)).toEqual(["状态"]);
  await render(<SubagentRunHistory run={run()} events={[event(1, "text", textData)]} taskId="task-old" activationId="activation-old"/>);
  expect([...host.querySelectorAll("dt")].map(item => item.textContent)).toEqual(["任务", "激活", "状态"]);
  expect(host.textContent).toContain("task-old");
  expect(host.textContent).toContain("activation-old");
});

test("historical approval replays as waiting card without decision actions", async () => {
  await render(<SubagentRunHistory run={run()} events={[toolStart]} approvals={[approval()]}/>);
  const card = host.querySelector<HTMLElement>(".chat-tool[data-state=\"approval\"]");
  expect(card).not.toBe(null);
  expect(card?.textContent).toContain("等待审批");
  expect(host.textContent).not.toContain("当前身份没有审批权限");
  expect(controlButtons()).toEqual([]);
  expect(host.querySelector("select, input")).toBe(null);
  await render(<SubagentRunHistory run={run()} events={[]} approvals={[approval()]}/>);
  const approvalOnly = host.querySelector<HTMLElement>(".chat-tool[data-state=\"approval\"]");
  expect(approvalOnly?.textContent).toContain("pytest -q");
  expect(controlButtons()).toEqual([]);
});

test("trace entry is opt-in and passes the exact run object without guessing ids", async () => {
  const openTrace = vi.fn(); const historyRun = run();
  await render(<SubagentRunHistory run={historyRun} events={[event(1, "text", textData)]}/>);
  expect([...host.querySelectorAll("button")].some(button => button.textContent?.includes("Trace"))).toBe(false);
  await render(<SubagentRunHistory run={historyRun} events={[event(1, "text", textData)]} onOpenTrace={openTrace}/>);
  await act(async () => host.querySelector<HTMLButtonElement>(".sa-history-trace button")!.click());
  expect(openTrace).toHaveBeenCalledTimes(1);
  expect(openTrace.mock.calls[0]![0]).toBe(historyRun);
});

test("records from other runs are ignored and empty history shows its notice", async () => {
  await render(<SubagentRunHistory run={run()} events={[event(1, "text", { step_index: 0, text: "属于其他运行的事件。" }, "run-other")]}
    approvals={[approval("run-other")]}/>);
  expect(host.textContent).not.toContain("属于其他运行的事件。");
  expect(host.querySelector(".chat-tool")).toBe(null);
  expect(host.textContent).toContain("此运行没有已保存的执行输出。");
});

test("stop reason and truncation notice reuse existing copy", async () => {
  await render(<SubagentRunHistory run={run({ status: "interrupted", finished_at: null, code: "cancelled" })} events={[event(1, "text", textData)]}/>);
  expect(host.textContent).toContain("已中断 · 只读");
  expect(host.textContent).toContain("已停止");
  expect(host.querySelector("code")?.textContent).toBe("cancelled");
  await render(<SubagentRunHistory run={run({ status: "failed", code: "tool_error" })} events={[event(1, "text", textData)]}/>);
  expect(host.textContent).toContain("失败 · 只读");
  expect(host.textContent).toContain("工具执行失败");
  await render(<SubagentRunHistory run={run()} events={[event(1, "text", textData)]} eventsTruncated/>);
  expect(host.textContent).toContain("服务端版本较旧，执行记录未完整返回。");
});
