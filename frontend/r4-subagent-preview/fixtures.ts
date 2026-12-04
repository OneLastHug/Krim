import type { SubagentDetail, SubagentMember, SubagentEvent } from "../src/lib/subagent-contracts";
import type { ApprovalRecord } from "../src/lib/session-presentation";

export type Scenario = "normal" | "readonly" | "noapprove" | "offline" | "revoked" | "empty" | "long" | "conflict";
export const scenarios: { id: Scenario; label: string }[] = [
  { id: "normal", label: "可查看、指导和审批" },
  { id: "readonly", label: "只有查看权限" },
  { id: "noapprove", label: "可指导，无审批权限" },
  { id: "offline", label: "读取中断，可重试" },
  { id: "revoked", label: "当前身份已失去访问权限" },
  { id: "empty", label: "暂无子代理" },
  { id: "long", label: "长标题与长输出" },
  { id: "conflict", label: "确认期间任务发生变化" },
];

const titles = ["核对取消与恢复", "验证项目写入边界", "检查迁移清单", "汇总测试记录"];
const statuses = ["running", "awaiting_approval", "completed", "error"] as const;
export function members(long = false): SubagentMember[] {
  return titles.map((title, index) => ({
    agent_id: `child-${index + 1}`, tree_id: "peer-alpha-tree", path: `lead/${index + 1}`,
    role: "agent", status: "active", depth: 1, profile: "worker", provider: "sdk_session",
    workdir: null, revision: 1, current_task_id: `task-${index + 1}`, parent_path: "lead", tree_status: "open",
    route_key: "subagent:http:worker", title: long && index === 0 ? title + "：检查运行中断后结果保留、重连和后续消息投递在长路径下的表现" : title,
    activation: { activation_id: `activation-${index + 1}`, instance: 1, status: "resident" },
    task: { task_id: `task-${index + 1}`, status: statuses[index]!, run_id: `child-run-${index + 1}`, ordinal: 1,
      input: { text: "只检查当前获权项目，保留已有输出。" } },
  }));
}
export function approvalFor(member: SubagentMember): ApprovalRecord {
  return { request_id: `approval-${member.agent_id}`, run_id: member.task!.run_id!, call_id: `call-${member.agent_id}`,
    name: "shell", arguments: { command: "python -m pytest -q tests/test_workspace.py", cwd: "." },
    arguments_hash: "a".repeat(64), tool_hash: "b".repeat(64), expires_at: null };
}
export function detailFor(member: SubagentMember, long = false): SubagentDetail {
  const runId = member.task!.run_id!;
  const events: SubagentEvent[] = [
    { run_id: runId, seq: 1, event_id: `${runId}-1`, kind: "text", data: { step_index: 0, text: "正在核对本次执行的取消与恢复路径。\n\n先读取当前项目说明，再检查已保存结果与消息队列。" }, at: 1 },
    { run_id: runId, seq: 2, event_id: `${runId}-2`, kind: "tool_start", data: { step_index: 0, call_id: `read-${member.agent_id}`, name: "read", arguments: { path: "README.md" } }, at: 2 },
    { run_id: runId, seq: 3, event_id: `${runId}-3`, kind: "tool_end", data: { step_index: 0, call_id: `read-${member.agent_id}`, name: "read", arguments: { path: "README.md" }, status: "ok", result: { path: "README.md", content: "# 工作区\n\n停止后保留执行历史，后续消息只投递给选定子代理。", lines: 3 }, executor_started: true }, at: 3 },
    { run_id: runId, seq: 4, event_id: `${runId}-4`, kind: "text", data: { step_index: 1, text: long ? "已读取说明。\n\n" + "停止当前子任务会保留已有输出；重新发送消息可继续工作。\n\n".repeat(30) + "长输出结尾：历史已完整保留。" : "已读取说明。停止当前子任务会保留已有输出；后续消息可继续投递。" }, at: 4 },
  ];
  const state = member.task!.status;
  const runStatus = state === "completed" ? "completed" : state === "error" ? "failed" : state === "interrupted" ? "interrupted" : "running";
  return { agent: member,
    messages: [{ seq: 1, id: `assignment-${member.agent_id}`, kind: "task", wake: "auto", body: { text: "核对当前执行的取消、恢复和消息投递，给出可以复现的步骤。" }, sender_id: null, task_id: member.current_task_id, accepted_at: 1 }],
    results: [], events, approvals: state === "awaiting_approval" ? [approvalFor(member)] : [],
    run: { id: runId, request_key: `key-${runId}`, status: runStatus, trace_id: `trace-${runId}`, root_span_id: `span-${runId}`, created_at: 1, finished_at: state === "completed" || state === "error" ? 4 : null,
      code: state === "error" ? "tool_failed" : state === "interrupted" ? "cancelled" : null, stop_requested: false },
    run_id: runId, events_truncated: false };
}
