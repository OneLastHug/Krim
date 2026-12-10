import { afterEach, expect, test, vi } from "vitest";
import { sendHostSubagentFollowup } from "../src/lib/subagent-host-client";

const receipt = { agent_id: "child", message_id: "message", seq: 1, accepted: true, started: true, delivery: "started" };
const respond = (value: unknown) => new Response(JSON.stringify(value), { status: 200, headers: { "Content-Type": "application/json" } });
afterEach(() => vi.unstubAllGlobals());

test("host followup posts only the explicit new-task body and validates its receipt", async () => {
  const fetch = vi.fn().mockResolvedValue(respond(receipt)); vi.stubGlobal("fetch", fetch);
  const value = await sendHostSubagentFollowup("key", "workspace", "session", "child", { request_key: "followup-key", text: "明确后续任务" });
  const [url, options] = fetch.mock.calls[0]!;
  expect(url).toBe("/v2/workspaces/workspace/sessions/session/subagents/child/messages");
  expect(options.method).toBe("POST");
  expect(JSON.parse(options.body)).toEqual({ request_key: "followup-key", text: "明确后续任务", new_task: true, wake: "auto" });
  expect(value).toEqual(receipt);
});

test("cross-agent and unaccepted host receipts fail closed", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...receipt, agent_id: "other" })).mockResolvedValueOnce(respond({ ...receipt, accepted: false })); vi.stubGlobal("fetch", fetch);
  const send = () => sendHostSubagentFollowup("key", "workspace", "session", "child", { request_key: "followup-key", text: "后续任务" });
  await expect(send()).rejects.toThrow(); await expect(send()).rejects.toThrow();
});

test("invalid host followup input does not send a request", async () => {
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  await expect(sendHostSubagentFollowup("key", "workspace", "session", "child", { request_key: "bad key", text: "后续任务" })).rejects.toThrow();
  await expect(sendHostSubagentFollowup("key", "workspace", "session", "child", { request_key: "valid", text: " " })).rejects.toThrow();
  expect(fetch).not.toHaveBeenCalled();
});
