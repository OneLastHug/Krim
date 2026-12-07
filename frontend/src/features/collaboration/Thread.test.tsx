import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import Thread from "./Thread";
import type { Delivery, Message } from "./contracts";

const state = vi.hoisted(() => ({ thread: null as unknown }));
vi.mock("./use-collaboration", () => ({ useRoom: () => ({ thread: state.thread, error: "" }) }));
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
