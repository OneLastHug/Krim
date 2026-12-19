import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import Thread from "./Thread";
import type { Delivery, Message } from "./contracts";

const state = vi.hoisted(() => ({ thread: null as unknown }));
vi.mock("./use-collaboration", () => ({ useRoom: () => ({ thread: state.thread, error: "" }) }));
vi.mock("./ExecutionDetails", () => ({ default: (props: { deliveryId?: string }) => <div data-testid="selected-delivery">{props.deliveryId}</div> }));
let root: Root, host: HTMLDivElement;
const names = ["架构师", "分析", "审阅", "执行"];
function message(index: number, targets: string[]): Message {
  return { id: "message-" + index, conversation_id: "room", seq: index + 1, revision: 1,
    sender: { kind: "agent", id: "agent-0" }, created_at: 1000 + index,
    content: [{ kind: "text", text: "任务 " + index }],
    audience: { kind: targets.length ? "agents" : "none", agent_ids: targets, membership_revision: 1, rejected: [] },
  } as Message;
}
async function mount(messages: Message[], deliveries: Delivery[] = []) {
  state.thread = {
    room: { id: "room", kind: "group", title: "项目群", message_seq: messages.length },
    members: names.map((_, index) => ({ participant: { kind: "agent", id: "agent-" + index }, status: "active", role: "member" })),
    roles: names.map((name, index) => ({ status: "active", configuration: { name, agent: { agent_id: "agent-" + index, version: 1 } } })),
    messages, deliveries, profiles: new Map(),
  };
  await act(async () => root.render(<Thread apiKey="" workspace="workspace" roomId="room" canWrite canApprove refresh={0} onInvite={() => {}} onTrace={() => {}}/>));
}
beforeEach(() => { Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true }); host = document.createElement("div"); document.body.append(host); root = createRoot(host); });
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals(); });

test("连续派发三位成员时每条都显示发送者和自己的结构化 @", async () => {
  await mount([message(0, ["agent-1"]), message(1, ["agent-2"]), message(2, ["agent-3"])]);
  const messages = [...host.querySelectorAll(".collab-msg")];
  expect(messages).toHaveLength(3);
  messages.forEach((row, index) => {
    expect(row.querySelector(".collab-msg-meta")?.textContent).toContain("架构师");
    expect(row.querySelector(".collab-mention-chip")?.textContent).toBe("@" + names[index + 1]);
    expect(row.classList.contains("is-grouped")).toBe(false);
  });
});

test("多人接收的 @ 来自投递记录，普通文字 @ 不伪造接收者", async () => {
  const ordinary = message(1, []); ordinary.content = [{ kind: "text", text: "这里只写 @分析，不唤醒" }];
  await mount([message(0, ["agent-1", "agent-2", "agent-3"]), ordinary]);
  const messages = [...host.querySelectorAll(".collab-msg")];
  expect([...messages[0]!.querySelectorAll(".collab-mention-chip")].map(item => item.textContent)).toEqual(["@分析", "@审阅", "@执行"]);
  expect(messages[1]!.querySelectorAll(".collab-mention-chip")).toHaveLength(0);
});

test("失败提示的详情按钮携带所点投递，不只携带成员", async () => {
  await mount([message(0, ["agent-1"])], [{ id: "failed-before-launch", message_id: "message-0", target: { agent_id: "agent-1" }, status: "failed", reply_message_id: null, code: "execution_unknown" }]);
  const inspect = [...host.querySelectorAll<HTMLButtonElement>("button")].find(item => item.textContent === "查看执行详情")!;
  await act(async () => inspect.click());
  expect(host.querySelector('[data-testid="selected-delivery"]')?.textContent).toBe("failed-before-launch");
});

test("最终回复定位实际产生该回复的执行，后续回报不覆盖预览来源", async () => {
  await mount([message(0, [])], [
    { id: "original-task", message_id: "source", target: { agent_id: "agent-0" }, status: "completed", reply_message_id: "message-0", code: null },
    { id: "later-report", message_id: "report", target: { agent_id: "agent-0" }, status: "running", reply_message_id: null, code: null },
  ]);
  const inspect = [...host.querySelectorAll<HTMLButtonElement>("button")].find(item => item.textContent === "执行详情")!;
  await act(async () => inspect.click());
  expect(host.querySelector('[data-testid="selected-delivery"]')?.textContent).toBe("original-task");
});

test("常驻服务冲突明确显示资源占用原因", async () => {
  await mount([message(0, ["agent-1"])], [{ id: "service-blocked", message_id: "message-0", target: { agent_id: "agent-1" }, status: "failed", reply_message_id: null, code: "project_service_running", failure_stage: "resource_conflict" }]);
  expect(host.textContent).toContain("项目资源占用阶段");
  expect(host.textContent).toContain("项目常驻服务占用工作区，请先停止对应服务");
});

test("群聊可以一次停止当前所有运行中的投递", async () => {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string | URL) => {
    calls.push(String(path));
    return new Response(JSON.stringify({ cancelled: true }), { status: 200 });
  }));
  await mount([message(0, ["agent-1"])], [
    { id: "running-1", message_id: "message-0", target: { agent_id: "agent-1" }, status: "running", reply_message_id: null, code: null },
    { id: "queued-2", message_id: "message-0", target: { agent_id: "agent-2" }, status: "queued", reply_message_id: null, code: null },
    { id: "finished-3", message_id: "message-0", target: { agent_id: "agent-3" }, status: "completed", reply_message_id: null, code: null },
  ]);
  const stop = [...host.querySelectorAll<HTMLButtonElement>("button")].find(item => item.textContent?.includes("停止运行中"));
  expect(stop).toBeTruthy();
  await act(async () => stop!.click());
  expect(calls.filter(path => path.endsWith("/cancel"))).toEqual([
    "/v2/workspaces/workspace/collaboration/conversations/room/deliveries/running-1/cancel",
    "/v2/workspaces/workspace/collaboration/conversations/room/deliveries/queued-2/cancel",
  ]);
});

test("失败任务显示阶段且仅显式重试目标成员，未知回执沿用原请求", async () => {
  const bodies: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_path, options: RequestInit) => {
    const body = JSON.parse(String(options.body)); bodies.push(body);
    if (bodies.length === 1) throw new TypeError("response lost");
    return new Response(JSON.stringify({ message: { conversation_id: "room", reply_to: "message-0" }, deliveries: [{ target: { agent_id: "agent-1" } }] }), { status: 200 });
  }));
  await mount([message(0, ["agent-1"])], [{ id: "failed", message_id: "message-0", target: { agent_id: "agent-1" }, status: "failed", reply_message_id: null, code: "permission_denied", failure_stage: "execution_admission" }]);
  expect(host.textContent).toContain("执行准入阶段");
  expect(bodies).toHaveLength(0);
  const retry = () => [...host.querySelectorAll<HTMLButtonElement>("button")].find(item => item.textContent === "重试此任务")!;
  await act(async () => retry().click());
  expect(host.textContent).toContain("重试结果未确认");
  await act(async () => retry().click());
  expect(bodies).toHaveLength(2);
  expect(bodies[1]).toEqual(bodies[0]);
  expect(bodies[0]!.audience).toEqual({ kind: "agents", agent_ids: ["agent-1"] });
  expect(bodies[0]!.reply_to).toBe("message-0");
  expect(host.textContent).toContain("已提交重试");
});
