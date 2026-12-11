import { Circle, CircleAlert, CircleCheck, CircleMinus, LoaderCircle } from "lucide-react";
import type { PlanSnapshot, PlanStatus } from "../lib/planning-contracts";
import { Button } from "./ui/button";
import "./task-plan.css";

const STATUS_LABELS: Record<PlanStatus, string> = {
  pending: "待开始",
  in_progress: "进行中",
  completed: "已完成",
  blocked: "受阻",
};
const STATUS_ORDER: PlanStatus[] = ["pending", "in_progress", "completed", "blocked"];

export interface TaskPlanProps {
  snapshot: PlanSnapshot;
  settled?: boolean;
  abandoned?: boolean;
  onLoadMore?: () => Promise<void>;
  loading?: boolean;
  error?: string;
  onRetry?: () => void;
}

function StepIcon({ status, abandoned }: { status: PlanStatus; abandoned: boolean }) {
  if (status === "completed") return <CircleCheck aria-hidden="true" />;
  if (abandoned) return <CircleMinus aria-hidden="true" />;
  if (status === "in_progress") return <LoaderCircle aria-hidden="true" />;
  if (status === "blocked") return <CircleAlert aria-hidden="true" />;
  return <Circle aria-hidden="true" />;
}

export function TaskPlan({
  snapshot,
  settled = false,
  abandoned = false,
  onLoadMore,
  loading = false,
  error = "",
  onRetry,
}: TaskPlanProps) {
  if (snapshot.total === 0) return null;
  const loaded = snapshot.steps.length;
  const filtered = snapshot.matched_total !== snapshot.total;
  const remaining = Math.max(0, snapshot.matched_total - loaded);
  const more = snapshot.next_offset !== null;
  const retry = onRetry ?? (more ? onLoadMore : undefined);
  const effectiveSettled = settled || abandoned || (
    snapshot.counts.pending === 0 && snapshot.counts.in_progress === 0 && snapshot.counts.blocked === 0
  );

  function loadMore() {
    if (onLoadMore && !loading) void onLoadMore().catch(() => undefined);
  }

  function retryRead() {
    if (!loading && retry) void Promise.resolve(retry()).catch(() => undefined);
  }

  return (
    <section
      className={`task-plan task-plan-box${effectiveSettled ? " is-settled" : ""}`}
      aria-label="会话计划"
      data-plan-revision={snapshot.revision}
    >
      <div className="sr-only">
        <p className="task-plan-total">计划共 {snapshot.total} 步，已完成 {snapshot.counts.completed} / {snapshot.total}</p>
        <ul className="task-plan-counts" aria-label="计划状态统计">
          {STATUS_ORDER.map(status => (
            <li key={status} data-status={status}>
              <span>{STATUS_LABELS[status]}</span>
              <strong>{snapshot.counts[status]}</strong>
            </li>
          ))}
        </ul>
        <p className="task-plan-loaded">
          已加载 {loaded} / {snapshot.matched_total} 步{filtered ? `（筛选匹配，计划共 ${snapshot.total} 步）` : ""}
        </p>
      </div>
      {snapshot.steps.length > 0 && (
        <ol className="task-plan-steps">
          {snapshot.steps.map(step => {
            const stepAbandoned = abandoned && step.status !== "completed";
            const stateKey = stepAbandoned ? "abandoned" : step.status;
            const stateLabel = stepAbandoned ? "已中断" : STATUS_LABELS[step.status];
            return (
              <li className="task-plan-step" key={step.id} data-status={stateKey}>
                <span className="task-plan-step-state" title={stateLabel}>
                  <StepIcon status={step.status} abandoned={stepAbandoned} />
                  <span className="sr-only">{stateLabel}</span>
                </span>
                <p className="task-plan-step-text">{step.text}</p>
              </li>
            );
          })}
        </ol>
      )}
      {error && (
        <div className="task-plan-feedback">
          <p className="task-plan-error" role="alert">{error}</p>
          {retry && (
            <Button type="button" variant="outline" size="sm" disabled={loading} onClick={retryRead}>
              重试读取计划
            </Button>
          )}
        </div>
      )}
      {loading && <p className="sr-only" role="status">正在读取计划</p>}
      {!error && more && onLoadMore && (
        <div className="task-plan-more">
          <span className="sr-only">{remaining > 0 ? `还有 ${remaining} 步未加载` : "还有计划步骤未加载"}</span>
          <Button type="button" variant="ghost" size="sm" disabled={loading} aria-busy={loading} onClick={loadMore}>
            加载更多
          </Button>
        </div>
      )}
    </section>
  );
}
