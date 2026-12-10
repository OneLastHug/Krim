import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ToolCallCard } from "../src/components/ToolCallCard";
import type { ToolPresentation } from "../src/lib/session-presentation";

let root: Root;
let host: HTMLDivElement;
const decision = vi.fn();
const base: ToolPresentation = { type: "tool", key: "call-1", callId: "call-1", stepIndex: 0, name: "lookup_note", state: "approval", resultAvailable: false };

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(1_000_000);
  decision.mockReset();
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
});
async function render(tool: ToolPresentation) {
  await act(async () => root.render(<ToolCallCard tool={tool} canApprove busy={false} pending={false} onDecision={decision} onInspect={() => {}} />));
}

test("审批倒计时使用expires_at但不自动作决定或改变授权", async () => {
  await render({ ...base, approval: { request_id: "request-1", run_id: "run-1", call_id: "call-1", name: "lookup_note", arguments: { key: "context" }, arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), expires_at: 1300 } });
  expect(host.querySelector('[role="timer"]')?.textContent).toBe("审批剩余 05:00");
  await act(async () => { vi.advanceTimersByTime(1200); });
  expect(host.querySelector('[role="timer"]')?.textContent).toBe("审批剩余 04:59");
  await act(async () => { vi.advanceTimersByTime(300_000); });
  expect(host.querySelector('[role="timer"]')?.textContent).toBe("等待更新审批状态");
  expect(decision).not.toHaveBeenCalled();
  const allow = host.querySelector<HTMLButtonElement>('[aria-label="允许 lookup_note 本次调用"]');
  expect(allow?.disabled).toBe(false);
  await act(async () => allow!.click());
  expect(decision).toHaveBeenCalledExactlyOnceWith(true);
  await render({ ...base, state: "denied", executorStarted: false, code: "approval_expired" });
  expect(host.querySelector('[role="timer"]')).toBeNull();
  expect(host.querySelector("summary")?.textContent).toContain("审批已过期");
  expect(vi.getTimerCount()).toBe(0);
});

test("已知工具失败不显示读取失败或泛化的结果未确认", async () => {
  await render({ ...base, state: "failed", executorStarted: null, code: "tool_error" });
  expect(host.textContent).toContain("工具调用失败，未取得结果");
  expect(host.querySelector(".chat-tool-error")?.textContent).toContain("工具执行失败");
  expect(host.textContent).not.toContain("读取失败");
  expect(host.textContent).not.toContain("结果未确认");
});

test("未知工具状态仍保留不确定结果", async () => {
  await render({ ...base, state: "unknown", executorStarted: null });
  expect(host.textContent).toContain("结果未确认");
});

test("模型评估结果与人工审批分别显示，并保留独立用量", async () => {
  await render({ ...base, state: "ok", automaticReview: { state: "allow", reason: "routine", model: "review-model", tokens: 110 } });
  expect(host.textContent).toContain("模型评估允许自动执行");
  expect(host.textContent).toContain("评估用量 110 tokens");
  expect(decision).not.toHaveBeenCalled();
  await render({ ...base, state: "approval", automaticReview: { state: "ask", reason: "review_timeout" }, approval: { request_id: "request-1", run_id: "run-1", call_id: "call-1", name: "shell", arguments: {}, arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), expires_at: null } });
  expect(host.textContent).toContain("模型评估转人工确认");
  expect(host.textContent).toContain("评估超时");
  expect(host.querySelector(".approval-actions")).not.toBeNull();
});

test("规则允许与权限拒绝不冒充模型审批，完成后不残留等待确认", async () => {
  await render({ ...base, state: "ok", executionPolicy: { source: "project_rule", decision: "allow" } });
  expect(host.textContent).toContain("按项目修改规则执行");
  expect(host.textContent).not.toContain("模型评估允许");
  await render({ ...base, state: "denied", executionPolicy: { source: "permission", decision: "deny" } });
  expect(host.textContent).toContain("执行策略拒绝此操作");
  await render({ ...base, state: "ok", executionPolicy: { source: "manual_confirmation", decision: "ask" } });
  expect(host.textContent).not.toContain("需要人工确认");
});

test("旧 dev_shell 显示新名 shell，回调与调用标识保持原名", async () => {
  await render({ ...base, name: "dev_shell", approval: { request_id: "request-9", run_id: "run-1", call_id: "call-1", name: "dev_shell", arguments: { command: "ls" }, arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), expires_at: 1300 } });
  const section = host.querySelector("section.approval");
  expect(section?.getAttribute("data-request-id")).toBe("request-9");
  expect(section?.textContent).toContain("shell");
  expect(section?.textContent).not.toContain("dev_shell");
  const allow = host.querySelector<HTMLButtonElement>('[aria-label="允许 shell 本次调用"]');
  expect(allow).toBeTruthy();
  await act(async () => allow!.click());
  expect(decision).toHaveBeenCalledExactlyOnceWith(true);
  await render({ ...base, name: "dev_shell", state: "ok" });
  expect(host.querySelector(".chat-tool")?.getAttribute("data-call-id")).toBe("call-1");
  expect(host.querySelector(".chat-tool-name")?.getAttribute("title")).toBe("shell");
  expect(host.querySelector("summary")?.textContent).toContain("运行命令");
  expect(host.querySelector("summary")?.textContent).not.toContain("dev_shell");
});
