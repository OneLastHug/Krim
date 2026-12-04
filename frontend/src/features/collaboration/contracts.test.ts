import { expect, test } from "vitest";
import { allAgents, messageIntent, readSurface, selectedRoom, upsertMessages, type Message } from "./contracts";
import { pages } from "./use-collaboration";

const alpha = { id: "alpha", name: "审阅员" };
const beta = { id: "beta", name: "实现者" };
const tagged = { ...alpha, token: "@审阅员" };

test("only a selected mention can wake a member; deleted mentions and pasted text do not", () => {
  expect(messageIntent("@审阅员 看下", "group", [], [alpha], "1").audience).toEqual({ kind: "none" });
  expect(messageIntent("已删除", "group", [tagged], [alpha], "2").audience).toEqual({ kind: "none" });
  expect(messageIntent("@审阅员助理", "group", [tagged], [alpha], "3").audience).toEqual({ kind: "none" });
  expect(messageIntent("@审阅员 看下", "group", [tagged], [beta], "4").audience).toEqual({ kind: "none" });
  expect(messageIntent("@审阅员 看下", "group", [tagged], [alpha], "5").audience).toEqual({ kind: "agents", agent_ids: ["alpha"] });
});

test("multi-member, internal all-members, and direct routing stay distinct", () => {
  const mentions = [tagged, { ...beta, token: "@实现者" }];
  expect(messageIntent("@审阅员 @实现者", "group", mentions, [alpha, beta], "1").audience).toEqual({ kind: "agents", agent_ids: ["alpha", "beta"] });
  expect(messageIntent("@全体成员", "group", [allAgents], [alpha, beta], "2").audience).toEqual({ kind: "all_agents" });
  expect(messageIntent("@全体成员", "direct", [allAgents], [alpha], "3").audience).toEqual({ kind: "none" });
});

test("separate Agent room deep links leave Code routing parameters intact", () => {
  const url = new URL("https://example.test/ui/?surface=agent&agent_workspace=a&agent_room=b&view=chat&session=c");
  expect(readSurface(url)).toBe("agent");
  expect(selectedRoom(url, "a")).toBe("b");
  expect(selectedRoom(url, "wrong")).toBe("");
  url.searchParams.delete("surface");
  expect(readSurface(url)).toBe("code");
  expect(url.searchParams.get("session")).toBe("c");
});

test("transcript merges by message ID and sequence rather than response time", () => {
  const message = (id: string, seq: number): Message => ({ id, seq, sender: { kind: "human", id: "x" }, content: [], audience: { agent_ids: [], rejected: [] } });
  const first = message("first", 1), latest = message("last", 3);
  expect(upsertMessages([latest, first], [message("last", 4), message("middle", 2)]).map(m => [m.id, m.seq])).toEqual([["first", 1], ["middle", 2], ["last", 4]]);
});

test("fetches all pages with the server cursor and stops at cancellation", async () => {
  const seen: string[] = [];
  const result = await pages<number>(async after => {
    seen.push(after);
    return after === "0" ? Array.from({ length: 100 }, (_, i) => i + 1) : [101];
  }, String, undefined, "0");
  expect(seen).toEqual(["0", "100"]);
  expect(result).toHaveLength(101);
  const cancelled = new AbortController(); cancelled.abort();
  await expect(pages<number>(async () => { throw new Error("must not read"); }, String, cancelled.signal)).rejects.toMatchObject({ name: "AbortError" });
});
