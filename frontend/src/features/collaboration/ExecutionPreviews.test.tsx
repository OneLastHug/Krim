import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ExecutionPreviews from "./ExecutionPreviews";

const previewId = "preview-" + "a".repeat(64);
const action = "https://preview-" + "b".repeat(40) + ".example.test/.krim-preview/session";
const bootstrap = () => ({ action, ticket: "c".repeat(43), expires_at: Date.now() / 1000 + 25 });
const response = (value: unknown, status = 200) => ({ ok: status === 200, status, json: async () => value });
let root: Root, host: HTMLDivElement;
const popup = { opener: {}, close: vi.fn() };
const submitted: { action: string; method: string; target: string; ticket: string }[] = [];
let entries: unknown[], requestRun: string;
const calls: { url: string; init?: RequestInit }[] = [];
let opening: (init?: RequestInit) => Promise<unknown>;

async function settle() {
  for (let count = 0; count < 50; count++) await act(async () => { await Promise.resolve(); });
}
async function render(apiKey = "test-key", runId = "run-1") {
  await act(async () => root.render(<ExecutionPreviews apiKey={apiKey} workspace="workspace" roomId="room" memberId="agent" deliveryId="delivery" runId={runId} refresh={0}/>));
  await settle();
}
function openButton() {
  return [...host.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "打开项目预览");
}

beforeEach(() => {
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  entries = [{ preview_id: previewId, port: 8000, state: "pending" }]; requestRun = "run-1";
  calls.length = 0; submitted.length = 0; popup.close.mockReset(); popup.opener = {};
  opening = async () => response(bootstrap());
  vi.spyOn(window, "open").mockReturnValue(popup as unknown as Window);
  vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(function (this: HTMLFormElement) {
    submitted.push({ action: this.action, method: this.method, target: this.target, ticket: (this.elements.namedItem("ticket") as HTMLInputElement).value });
  });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    calls.push({ url, init });
    if (url.endsWith("/open")) return opening(init);
    return response({ run_id: requestRun, previews: entries });
  }));
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove(); vi.unstubAllGlobals(); vi.restoreAllMocks();
});

test("仅从已授权运行读取预览，并通过一次性 POST 票据打开新窗口", async () => {
  await render();
  expect(calls[0]?.url).toContain("/agents/agent/previews?delivery_id=delivery&run_id=run-1");
  expect(host.textContent).toContain("端口 8000 · 准备中");
  await act(async () => openButton()!.click()); await settle();
  expect(calls[1]?.url).toBe(`/api/development/previews/${previewId}/open`);
  expect(calls[1]?.init?.method).toBe("POST");
  expect(popup.opener).toBe(null);
  expect(submitted).toEqual([{ action, method: "post", target: expect.any(String), ticket: "c".repeat(43) }]);
  expect(submitted[0]!.action).not.toContain("c".repeat(43));
  expect(document.querySelector('input[name="ticket"]')).toBe(null);
});

test.each(["stopped", "revoked", "unknown"])("%s 状态不能开启预览", async state => {
  entries = [{ preview_id: previewId, port: 8000, state }];
  await render(); expect(openButton()?.disabled).toBe(true);
  expect(calls).toHaveLength(1);
});

test("其他运行或不可信记录不会生成打开按钮", async () => {
  requestRun = "other-run";
  await render();
  expect(host.textContent).toContain("预览读取失败"); expect(openButton()).toBeUndefined();
  requestRun = "run-1"; entries = [{ preview_id: "https://unsafe.example", port: 8000, state: "ready" }];
  await act(async () => [...host.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "刷新预览")!.click());
  await settle(); expect(openButton()).toBeUndefined();
});

test("打开被拒绝或返回不可信地址时关闭临时窗口", async () => {
  opening = async () => response({ ...bootstrap(), action: "http://unsafe.example/" });
  await render(); await act(async () => openButton()!.click()); await settle();
  expect(submitted).toHaveLength(0); expect(popup.close).toHaveBeenCalledOnce();
  expect(host.textContent).toContain("预览打开未完成");
});

test("身份切换后忽略迟到的旧票据，不再提交", async () => {
  let release!: (value: unknown) => void;
  const gate = new Promise<unknown>(resolve => { release = resolve; });
  opening = async () => gate;
  await render(); await act(async () => openButton()!.click());
  await render("new-key"); expect(openButton()?.disabled).toBe(false);
  await act(async () => { release(response(bootstrap())); await gate; }); await settle();
  expect(submitted).toHaveLength(0); expect(popup.close).toHaveBeenCalledOnce();
  expect(calls.filter(call => call.url.endsWith("/open"))).toHaveLength(1);
});
