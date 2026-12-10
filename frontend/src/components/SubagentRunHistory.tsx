import { useCopyFeedback } from "../hooks/use-copy-feedback";
import { runReason } from "../lib/copy";
import { groupFileTools } from "../lib/file-tool-groups";
import { projectTurn, type ApprovalRecord, type ExecutionPresentationSource, type ToolPresentation } from "../lib/session-presentation";
import type { SubagentEvent, SubagentRun } from "../lib/subagent-contracts";
import { obsStatusNames } from "../observability/obs-contracts";
import { Button } from "./ui/button";
import { FileToolGroupCard } from "./FileToolGroupCard";
import { ToolCallCard } from "./ToolCallCard";
import { CopyFeedback } from "./messages/CopyFeedback";
import { MessageMarkdown } from "./messages/MessageMarkdown";
import "./subagent-panel.css";

/** 历史运行的只读渲染：没有发送、中断、关闭或审批入口，历史审批记录只回放状态。 */
export interface SubagentRunHistoryProps {
  /** 历史子代理 run；run.id 是事件与审批归属的唯一判定来源，组件不推断其他 id。 */
  run: SubagentRun;
  /** 该 run 的事件；属于其他 run 的记录由 projectTurn 过滤，不渲染。 */
  events: SubagentEvent[];
  /** 详情携带的审批记录：只读回放为“等待审批”卡片，不提供允许/拒绝。 */
  approvals?: ApprovalRecord[];
  /** G4 历史接口就绪前的可选元数据；缺省时不渲染对应条目，也不从 run 推断。 */
  taskId?: string | null;
  activationId?: string | null;
  eventsTruncated?: boolean;
  /** Trace 入口回调：组件只原样透传收到的 run 对象，由调用方精确绑定 id。 */
  onOpenTrace?: (run: SubagentRun) => void;
}

/** 与 SubagentPanel 相同的 run→turn 状态映射，保证历史面板与当前面板投影一致。 */
const executionStatus = (status: SubagentRun["status"]): ExecutionPresentationSource["status"] =>
  status === "completed" ? "completed" : status === "running" ? "running" : status === "queued" ? "queued" : status === "interrupted" ? "interrupted" : "failed";

export function SubagentRunHistory({ run, events, approvals = [], taskId = null, activationId = null, eventsTruncated = false, onOpenTrace }: SubagentRunHistoryProps) {
  const feedback = useCopyFeedback();
  const execution: ExecutionPresentationSource = { run_id: run.id, status: executionStatus(run.status), transcript: null };
  const items = projectTurn(execution, events, approvals);
  // 历史审批不携带决定能力：剥掉审批记录后按普通工具卡展示，状态仍标注“等待审批”。
  const renderTool = (tool: ToolPresentation) =>
    <ToolCallCard key={tool.key} tool={tool.approval ? { ...tool, approval: undefined } : tool} canApprove={false} busy={false} pending={false} onInspect={() => undefined} onDecision={() => undefined}/>;
  return <section className="sa-panel r4-history" aria-label="子代理历史运行" data-history-run={run.id}>
    <dl className="sa-metadata">
      {taskId && <><dt>任务</dt><dd>{taskId}</dd></>}
      {activationId && <><dt>激活</dt><dd>{activationId}</dd></>}
      <dt>状态</dt><dd>{obsStatusNames[run.status]} · 只读</dd>
    </dl>
    <div className="sa-agent-transcript">
      {groupFileTools(items).map(item => item.type === "assistant"
        ? <div className="sa-agent-output" key={item.key}><MessageMarkdown text={item.text} onCopy={feedback.copy}/></div>
        : item.type === "file-group" ? <FileToolGroupCard key={item.key} group={item} renderTool={renderTool}/> : renderTool(item))}
      {!items.length && <p className="sa-empty">此运行没有已保存的执行输出。</p>}
      {eventsTruncated && <p className="sa-empty">服务端版本较旧，执行记录未完整返回。</p>}
      {run.code && <p className="sa-action-receipt">{run.code === "cancelled" ? "已停止" : runReason(run.code)} <code>{run.code}</code></p>}
    </div>
    {onOpenTrace && <div className="sa-history-trace"><Button variant="outline" size="sm" onClick={() => onOpenTrace(run)}>查看 Trace</Button></div>}
    <CopyFeedback {...feedback}/>
  </section>;
}
