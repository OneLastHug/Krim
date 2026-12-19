import { useEffect, useMemo, useRef, useState } from "react";
import { HelpCircle, ListChecks, Terminal } from "lucide-react";
import { RequestError } from "../api";
import type { ApprovalScope } from "../lib/execution-policy";
import type {
  InteractionAnswer,
  InteractionAnswerBody,
  InteractionCancelBody,
  InteractionQuestion,
  PlanConfirmationRequest,
  UserInputRequest,
} from "../lib/interaction-contracts";
import { displayToolName } from "../lib/tool-names";
import "./composer-approval-menu.css";

export interface PendingToolApproval {
  turnId: string;
  record: Record<string, unknown>;
  name: string;
  arguments: unknown;
  canAllowSession: boolean;
  busy: boolean;
  pending: boolean;
}

export interface ComposerApprovalMenuProps {
  toolApproval: PendingToolApproval | null;
  planConfirmation: PlanConfirmationRequest | null;
  userQuestion: UserInputRequest | null;
  canApprove: boolean;
  canRespond: boolean;
  canSwitchExecutionMode: boolean;
  onToolDecision: (
    item: PendingToolApproval,
    allow: boolean,
    scope: ApprovalScope,
    feedback?: string,
  ) => Promise<void> | void;
  onPlanConfirm: (
    request: PlanConfirmationRequest,
    body: InteractionAnswerBody,
    switchToAuto: boolean,
  ) => Promise<unknown>;
  onPlanReject: (
    request: PlanConfirmationRequest,
    body: InteractionAnswerBody,
  ) => Promise<unknown>;
  onQuestionAnswer: (
    request: UserInputRequest,
    body: InteractionAnswerBody,
  ) => Promise<unknown>;
  onCancelInteraction: (
    request: PlanConfirmationRequest | UserInputRequest,
    body: InteractionCancelBody,
  ) => Promise<unknown>;
  hidden?: boolean;
  onToggleHidden?: (hidden: boolean) => void;
  sourceLabel?: string | null;
  queueIndex?: number;
  queueTotal?: number;
  onQueueNavigate?: (delta: -1 | 1) => void;
}

function commandPreview(name: string, args: unknown): string {
  if (args && typeof args === "object" && !Array.isArray(args)) {
    const obj = args as Record<string, unknown>;
    if (typeof obj.command === "string" && obj.command.trim()) return obj.command.trim();
    if (typeof obj.path === "string" && obj.path.trim()) return `${displayToolName(name)} ${obj.path.trim()}`;
    if (typeof obj.url === "string" && obj.url.trim()) return `${displayToolName(name)} ${obj.url.trim()}`;
  }
  try {
    const text = JSON.stringify(args);
    if (!text || text === "{}") return displayToolName(name);
    return text.length > 180 ? text.slice(0, 180) + "…" : text;
  } catch {
    return displayToolName(name);
  }
}

function shortQuote(text: string): string {
  const clean = text.replace(/\s+/g, " ").trim();
  return clean.length > 56 ? clean.slice(0, 56) + "…" : clean;
}

function renderCodeTokens(raw: string) {
  const match = raw.match(/^(\S+)(\s+[\s\S]+)?$/);
  if (!match) return raw;
  const [, head, rest = ""] = match;
  const parts = rest.split(/("[^"]*"|'[^']*')/g);
  return (
    <>
      <span className="cam-tok-cmd">{head}</span>
      {parts.map((part, idx) =>
        (part.startsWith('"') && part.endsWith('"')) || (part.startsWith("'") && part.endsWith("'"))
          ? <span key={idx} className="cam-tok-str">{part}</span>
          : <span key={idx}>{part}</span>,
      )}
    </>
  );
}

function formatError(error: unknown): string {
  if (error instanceof RequestError) {
    if (error.code === "input_revision_conflict" || error.code === "revision_conflict") return "状态已更新，请重试";
    if (error.code === "session_closed") return "对话已关闭";
    if (error.code === "not_found") return "该请求已结束";
  }
  return "操作未完成，请重试";
}

export function ComposerApprovalMenu({
  toolApproval,
  planConfirmation,
  userQuestion,
  canApprove,
  canRespond,
  canSwitchExecutionMode,
  onToolDecision,
  onPlanConfirm,
  onPlanReject,
  onQuestionAnswer,
  onCancelInteraction,
  hidden = false,
  onToggleHidden,
  sourceLabel,
  queueIndex = 0,
  queueTotal = 1,
  onQueueNavigate,
}: ComposerApprovalMenuProps) {
  // 优先级：工具审批 > Plan 确认 > AskUser 提问
  const activeKind = toolApproval ? "tool" : planConfirmation ? "plan" : userQuestion ? "question" : null;
  const activeKey = activeKind === "tool"
    ? `tool:${String(toolApproval!.record.request_id ?? "")}:${String(toolApproval!.record.call_id ?? "")}`
    : activeKind === "plan"
      ? `plan:${planConfirmation!.id}:${planConfirmation!.revision}`
      : activeKind === "question"
        ? `question:${userQuestion!.id}:${userQuestion!.revision}`
        : "";

  const [focused, setFocused] = useState(0);
  const [otherText, setOtherText] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [questionIndex, setQuestionIndex] = useState(0);
  const [collectedAnswers, setCollectedAnswers] = useState<Record<string, InteractionAnswer>>({});
  const [multiSelected, setMultiSelected] = useState<string[]>([]);
  const otherInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setFocused(0);
    setOtherText("");
    setError("");
    setSubmitting(false);
    setQuestionIndex(0);
    setCollectedAnswers({});
    setMultiSelected([]);
  }, [activeKey]);

  const currentQuestion: InteractionQuestion | null = useMemo(() => {
    if (activeKind !== "question" || !userQuestion) return null;
    return userQuestion.payload.questions[questionIndex] ?? userQuestion.payload.questions[0] ?? null;
  }, [activeKind, userQuestion, questionIndex]);

  useEffect(() => {
    if (!currentQuestion) return;
    setFocused(0);
    setOtherText("");
    setMultiSelected([]);
  }, [currentQuestion?.id]);

  const options = useMemo(() => {
    if (activeKind === "tool" && toolApproval) {
      const preview = commandPreview(toolApproval.name, toolApproval.arguments);
      const list: Array<{ id: string; label: React.ReactNode }> = [
        { id: "once", label: "是，仅允许这一次" },
      ];
      if (toolApproval.canAllowSession) {
        list.push({
          id: "session",
          label: (
            <>
              是，本会话总是允许 <strong>&apos;{shortQuote(preview)}&apos;</strong>
            </>
          ),
        });
      }
      return list;
    }
    if (activeKind === "plan" && planConfirmation) {
      const list: Array<{ id: string; label: React.ReactNode }> = [];
      if (canSwitchExecutionMode) {
        list.push({ id: "auto", label: "是，按计划执行并自动允许修改" });
      }
      list.push({
        id: "manual",
        label: canSwitchExecutionMode ? "是，按计划执行（保留手动确认）" : "是，按计划执行",
      });
      return list;
    }
    if (activeKind === "question" && currentQuestion) {
      return currentQuestion.options.map(opt => ({
        id: opt.id,
        label: opt.label,
      }));
    }
    return [];
  }, [activeKind, toolApproval, planConfirmation, currentQuestion, canSwitchExecutionMode]);

  const hasOtherRow = activeKind !== "question" || !currentQuestion || currentQuestion.mode === "text" || currentQuestion.allow_text;
  const totalSlots = options.length + (hasOtherRow ? 1 : 0);
  const otherIndex = options.length;

  const disabled = submitting
    || (activeKind === "tool" && (!canApprove || !!toolApproval?.busy || !!toolApproval?.pending))
    || ((activeKind === "plan" || activeKind === "question") && !canRespond);

  async function submitChoice(slotIndex: number) {
    if (!activeKind || disabled) return;
    setError("");

    if (activeKind === "tool" && toolApproval) {
      setSubmitting(true);
      try {
        if (slotIndex < options.length) {
          const chosen = options[slotIndex]!;
          await onToolDecision(toolApproval, true, chosen.id === "session" ? "session" : "once");
        } else {
          const fb = otherText.trim();
          await onToolDecision(toolApproval, false, "once", fb || undefined);
        }
      } catch (err) {
        setError(formatError(err));
      } finally {
        setSubmitting(false);
      }
      return;
    }

    if (activeKind === "plan" && planConfirmation) {
      setSubmitting(true);
      try {
        if (slotIndex < options.length) {
          const chosen = options[slotIndex]!;
          const body: InteractionAnswerBody = {
            request_key: crypto.randomUUID(),
            expected_revision: planConfirmation.revision,
            answers: [],
            confirmed: true,
          };
          await onPlanConfirm(planConfirmation, body, chosen.id === "auto");
        } else {
          const fb = otherText.trim();
          const body: InteractionAnswerBody = {
            request_key: crypto.randomUUID(),
            expected_revision: planConfirmation.revision,
            answers: [],
            confirmed: false,
            ...(fb ? { feedback: fb } : {}),
          };
          await onPlanReject(planConfirmation, body);
        }
      } catch (err) {
        setError(formatError(err));
      } finally {
        setSubmitting(false);
      }
      return;
    }

    if (activeKind === "question" && userQuestion && currentQuestion) {
      let answer: InteractionAnswer;
      if (currentQuestion.mode === "multiple") {
        const text = otherText.trim();
        if (multiSelected.length === 0 && !text) {
          setError("请至少选择一项或输入内容");
          return;
        }
        answer = { question_id: currentQuestion.id, option_ids: multiSelected, text: text || null };
      } else if (currentQuestion.mode === "text" || slotIndex === otherIndex) {
        const text = otherText.trim();
        if (!text) {
          otherInputRef.current?.focus();
          return;
        }
        answer = { question_id: currentQuestion.id, option_ids: [], text };
      } else {
        const chosen = options[slotIndex];
        if (!chosen) return;
        answer = { question_id: currentQuestion.id, option_ids: [chosen.id], text: null };
      }

      const nextCollected = { ...collectedAnswers, [currentQuestion.id]: answer };
      const questions = userQuestion.payload.questions;
      if (questionIndex + 1 < questions.length) {
        setCollectedAnswers(nextCollected);
        setQuestionIndex(questionIndex + 1);
        return;
      }

      setSubmitting(true);
      try {
        await onQuestionAnswer(userQuestion, {
          request_key: crypto.randomUUID(),
          expected_revision: userQuestion.revision,
          answers: questions.map(q => nextCollected[q.id]!),
          confirmed: null,
        });
      } catch (err) {
        setError(formatError(err));
      } finally {
        setSubmitting(false);
      }
    }
  }

  async function handleSkip() {
    if (!activeKind || disabled) return;
    if (activeKind === "tool") {
      onToggleHidden?.(true);
      return;
    }
    const target = activeKind === "plan" ? planConfirmation : userQuestion;
    if (!target) return;
    setSubmitting(true);
    setError("");
    try {
      await onCancelInteraction(target, {
        request_key: crypto.randomUUID(),
        expected_revision: target.revision,
        reason: "user_cancelled",
      });
    } catch (err) {
      setError(formatError(err));
    } finally {
      setSubmitting(false);
    }
  }

  useEffect(() => {
    if (!activeKind || hidden) return;
    function onKeyDown(event: KeyboardEvent) {
      if (document.querySelector('[role="dialog"].krim-command-palette')) return;
      const target = event.target as HTMLElement | null;
      const inInput = target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA");
      if (inInput && target !== otherInputRef.current) return;

      if (event.key === "Escape") {
        event.preventDefault();
        onToggleHidden?.(true);
        return;
      }
      if (inInput && target === otherInputRef.current) {
        if (event.key === "ArrowUp" && options.length > 0) {
          event.preventDefault();
          otherInputRef.current?.blur();
          setFocused(options.length - 1);
        }
        return;
      }
      if (totalSlots <= 0) return;
      if (event.key === "ArrowDown") {
        event.preventDefault();
        const next = (focused + 1) % totalSlots;
        setFocused(next);
        if (hasOtherRow && next === otherIndex) otherInputRef.current?.focus();
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        const next = (focused - 1 + totalSlots) % totalSlots;
        setFocused(next);
        if (hasOtherRow && next === otherIndex) otherInputRef.current?.focus();
      } else if (event.key === "Enter") {
        event.preventDefault();
        void submitChoice(focused);
      } else {
        const num = Number.parseInt(event.key, 10);
        if (num >= 1 && num <= totalSlots) {
          event.preventDefault();
          const idx = num - 1;
          setFocused(idx);
          if (hasOtherRow && idx === otherIndex) {
            otherInputRef.current?.focus();
          } else if (activeKind === "question" && currentQuestion?.mode === "multiple") {
            const opt = options[idx];
            if (opt) setMultiSelected(prev => prev.includes(opt.id) ? prev.filter(v => v !== opt.id) : [...prev, opt.id]);
          } else {
            void submitChoice(idx);
          }
        }
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeKind, hidden, focused, totalSlots, hasOtherRow, otherIndex, options, currentQuestion, otherText, multiSelected, disabled]);

  if (!activeKind) return null;

  if (hidden) {
    const label = activeKind === "tool"
      ? `待审批：${displayToolName(toolApproval!.name)}`
      : activeKind === "plan"
        ? "等待计划确认"
        : "等待回答问题";
    return (
      <div className="cam-minimized">
        <button type="button" className="cam-reopen-btn" onClick={() => onToggleHidden?.(false)}>
          <span className="cam-dot" aria-hidden="true" />
          <span>{sourceLabel ? `${sourceLabel} · ${label}` : label}{queueTotal > 1 ? ` (${queueTotal})` : ""}</span>
        </button>
      </div>
    );
  }

  const title = activeKind === "tool"
    ? `允许运行 ${displayToolName(toolApproval!.name)}？`
    : activeKind === "plan"
      ? "允许按计划开始执行？"
      : `${userQuestion!.payload.questions.length > 1 ? `(${questionIndex + 1}/${userQuestion!.payload.questions.length}) ` : ""}${currentQuestion?.prompt ?? "请确认"}`;

  const codePreview = activeKind === "tool" && toolApproval
    ? commandPreview(toolApproval.name, toolApproval.arguments)
    : "";

  const otherPlaceholder = activeKind === "tool"
    ? "否（告诉 Krim 应该怎么做）"
    : activeKind === "plan"
      ? "否（告诉 Krim 需要如何调整计划）"
      : "其他（输入自定义回答）";

  const Icon = activeKind === "tool" ? Terminal : activeKind === "plan" ? ListChecks : HelpCircle;

  return (
    <section
      className="composer-approval-menu"
      role="region"
      aria-label="等待确认"
      data-pending-interaction="true"
      data-approval-kind={activeKind}
    >
      <div className="cam-head">
        <span className="cam-head-icon" aria-hidden="true">
          <Icon />
        </span>
        <div className="cam-head-title">{title}</div>
        {sourceLabel && (
          <span className="cam-source-badge" data-approval-source={sourceLabel}>
            <span className="cam-source-dot" aria-hidden="true" />
            <span>{sourceLabel}</span>
          </span>
        )}
        {queueTotal > 1 && onQueueNavigate && (
          <span className="cam-pager" aria-label="审批队列切换">
            <button type="button" aria-label="上一条待确认" onClick={() => onQueueNavigate(-1)}>‹</button>
            <span>{queueIndex + 1} / {queueTotal}</span>
            <button type="button" aria-label="下一条待确认" onClick={() => onQueueNavigate(1)}>›</button>
          </span>
        )}
      </div>

      {codePreview && (
        <div className="cam-code-bar">
          <pre data-ui-data>{renderCodeTokens(codePreview)}</pre>
        </div>
      )}

      {activeKind === "plan" && planConfirmation && (
        <div className="cam-plan-bar" data-plan-preview>
          <span className="cam-plan-label">执行计划</span>
          <pre>{planConfirmation.payload.plan}</pre>
        </div>
      )}

      <div className="cam-options" role="radiogroup" aria-label={title}>
        {options.map((opt, idx) => {
          const isMultiple = activeKind === "question" && currentQuestion?.mode === "multiple";
          const checked = isMultiple ? multiSelected.includes(opt.id) : focused === idx;
          return (
            <button
              key={opt.id}
              type="button"
              className={`cam-opt${focused === idx ? " is-focused" : ""}${checked && isMultiple ? " is-checked" : ""}`}
              disabled={disabled}
              onClick={() => {
                setFocused(idx);
                if (isMultiple) {
                  setMultiSelected(prev => prev.includes(opt.id) ? prev.filter(v => v !== opt.id) : [...prev, opt.id]);
                }
              }}
              onDoubleClick={() => {
                if (!isMultiple) void submitChoice(idx);
              }}
            >
              <span className="cam-opt-num">{idx + 1}</span>
              <span className="cam-opt-label">{opt.label}</span>
            </button>
          );
        })}

        <div
          className={`cam-bottom-row${hasOtherRow && focused === otherIndex ? " is-focused" : ""}`}
          onClick={() => {
            if (hasOtherRow) {
              setFocused(otherIndex);
              otherInputRef.current?.focus();
            }
          }}
        >
          {hasOtherRow ? (
            <>
              <span className="cam-opt-num">{otherIndex + 1}</span>
              <input
                ref={otherInputRef}
                type="text"
                className="cam-other-input"
                value={otherText}
                disabled={disabled}
                placeholder={otherPlaceholder}
                autoComplete="off"
                onFocus={() => setFocused(otherIndex)}
                onChange={event => setOtherText(event.target.value)}
                onKeyDown={event => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    void submitChoice(otherIndex);
                  }
                }}
              />
            </>
          ) : (
            <span className="cam-spacer" />
          )}
          <div className="cam-row-actions" onClick={event => event.stopPropagation()}>
            <button type="button" className="cam-skip-btn" disabled={disabled} onClick={() => void handleSkip()}>
              跳过
            </button>
            <button
              type="button"
              className="cam-submit-btn"
              disabled={disabled}
              onClick={() => void submitChoice(focused)}
            >
              {submitting ? "提交中…" : <>提交 <span className="cam-ret" aria-hidden="true">↵</span></>}
            </button>
          </div>
        </div>
      </div>

      {error && <p className="cam-error" role="alert">{error}</p>}
    </section>
  );
}
