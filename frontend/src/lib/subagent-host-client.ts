import { request } from "../api";
import { parseSubagentSendReceipt, type SubagentSendReceipt } from "./subagent-contracts";

export interface HostSubagentFollowupBody { request_key: string; text: string }

/** An explicit host task, independent of the previous scoped execution handle. */
export async function sendHostSubagentFollowup(
  apiKey: string, workspaceId: string, sessionId: string, agentId: string,
  body: HostSubagentFollowupBody,
): Promise<SubagentSendReceipt> {
  if (![workspaceId, sessionId, agentId].every(value => typeof value === "string" && value.length > 0 && value.length <= 64 && !/[\u0000-\u001f]/.test(value))
    || !body || typeof body.text !== "string" || !body.text.trim() || body.text.length > 262144
    || typeof body.request_key !== "string" || !/^[A-Za-z0-9_.:-]{1,128}$/.test(body.request_key)) throw new Error("后续任务请求无效");
  const base = `/v2/workspaces/${encodeURIComponent(workspaceId)}/sessions/${encodeURIComponent(sessionId)}/subagents/${encodeURIComponent(agentId)}`;
  return parseSubagentSendReceipt(await request(base + "/messages", apiKey, {
    request_key: body.request_key, text: body.text, new_task: true, wake: "auto",
  }), agentId);
}
