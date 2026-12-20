import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, Folder, RefreshCw, Terminal } from "lucide-react";
import type { DisplayTheme } from "../lib/use-display-theme";
import type { Actor, Session } from "../lib/session-contracts";
import type { Intent } from "../lib/session-requests";
import type { SandboxProject } from "../lib/development-contracts";
import type { SessionState } from "../hooks/use-session";
import { useSession } from "../hooks/use-session";
import { useSessionFeatures } from "../hooks/use-session-features";
import { useSessionCompaction } from "../hooks/use-session-compaction";
import { useSkills } from "../hooks/use-skills";
import { useSubagents } from "../hooks/use-subagents";
import { SubagentApprovals, SubagentSummary } from "./SubagentPanel";
import { memberTitle, subagentState } from "../lib/subagent-contracts";
import { useSessionContext } from "../hooks/use-session-context";
import { useModelGateways } from "../hooks/use-model-gateways";
import { fetchProjectsPage, TRANSITIONAL, useDevelopment } from "../hooks/use-development";
import { openDevelopmentPanel } from "../lib/workbench-events";
import { ChatHistory } from "./ChatHistory";
import { SessionFeatures } from "./SessionFeatures";
import { DevelopmentPanel, ProjectDialogBody } from "./DevelopmentPanel";
import { SessionExecutionControl } from "./SessionExecutionControl";
import { ChatComposer } from "./ChatComposer";
import { ComposerApprovalMenu, type PendingToolApproval } from "./ComposerApprovalMenu";
import { CommandPalette } from "./CommandPalette";
import { Button } from "./ui/button";
import { chatCopy as c, chatReason } from "../lib/copy";
const WorkspacePanel = lazy(() => import("./WorkspacePanel").then(module => ({ default: module.WorkspacePanel })));
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog";
import { PopoverMenu } from "./popover-menu";
import { contextCount } from "./ContextSummary";
import { defaultFormalTarget } from "../lib/run-requests";
import { ModelGatewayControls } from "./ModelGatewayControls";
import { toWireSelection, type GatewaySelection } from "../lib/model-gateways";
import { buildCommandCatalog, type CommandEntry, type ComposerMode } from "../lib/commands";
import { setInteractionMode } from "../lib/interaction-client";
import type { ApprovalScope, ExecutionMode } from "../lib/execution-policy";
import { turnPath } from "../lib/session-contracts";
import { request } from "../api";
import "../styles/chat-workbench.css";

const EMPTY_SESSION_LIST: SessionState["list"] = [];
const chatPath = (workspace: string, sessionId: string) => "/v2/workspaces/" + encodeURIComponent(workspace) + "/sessions/" + encodeURIComponent(sessionId) + "/model-selection";

export function ChatWorkbench({ theme, apiKey, active, fence, onLegacy, onConnect, onIdentity, onChatState, onTrace, onSelection }: { theme?: DisplayTheme; apiKey: string; active: boolean; fence: { current: number }; onLegacy: (value: boolean) => void; onConnect: () => void; onIdentity?: (actor: Actor | null, error: string, sourceKey: string) => void; onChatState?: (chat: SessionState, sourceKey: string) => void; onTrace?: (workspace: string, sessionId: string, turnId: string, page?: "runs" | "context") => void; onSelection?: (sessionId: string) => void }) {
  const chat = useSession(apiKey, active, fence, onLegacy);
  const context = useSessionContext(chat, apiKey, active);
  const [projects, setProjects] = useState<SandboxProject[]>([]), [newProject, setNewProject] = useState("");
  const development = useDevelopment(chat, apiKey, active, fence, newProject || null);
  const subagents = useSubagents({ chat, apiKey, active, fence });
  const navigationSessions = chat.ready ? chat.list : EMPTY_SESSION_LIST;
  const navigationControls = chat.pendingControls.map(value => `${value.body.request_key}:${value.rejected}`).join("|");
  useEffect(() => { if (active) onIdentity?.(chat.actor, chat.actor ? "" : chat.notice ?? "", apiKey); }, [active, apiKey, chat.actor, chat.notice, onIdentity]);
  useEffect(() => { if (active) onSelection?.(chat.session?.id ?? ""); }, [active, chat.session?.id, onSelection]);
  useEffect(() => {
    if (active) onChatState?.(chat, apiKey);
  }, [active, apiKey, chat.actor, chat.workspace, chat.id, navigationSessions, navigationControls, chat.controlling, chat.session?.title, chat.session?.revision, chat.session?.status, chat.session?.dispatch_paused, chat.currentTurn?.status, chat.approvals.length, chat.ready, chat.canWrite, chat.canApprove, chat.creating, chat.newPending, chat.notice, onChatState]);
  const modelRef = useRef<HTMLButtonElement>(null), extraRef = useRef<HTMLButtonElement>(null);
  const [projectPickerOpen, setProjectPickerOpen] = useState(false);
  const [workMaximized, setWorkMaximized] = useState(false);
  const [discarding, setDiscarding] = useState<Intent | null>(null);
  const [info, setInfo] = useState<"model" | "extra" | null>(null);
  const gateways = useModelGateways();
  // 新会话模型覆盖：null 表示跟随账号默认；显式 GatewaySelection 随 create 冻结。
  const [newSelection, setNewSelection] = useState<GatewaySelection | null>(null);
  const [newReasoningEffort, setNewReasoningEffort] = useState<string | null>(null);
  const [group, setGroup] = useState<string>();
  const [startNotice, setStartNotice] = useState("");
  const [newMode, setNewMode] = useState<ComposerMode>("default");
  const [goalModeActive, setGoalModeActive] = useState(false);
  const [modeChanging, setModeChanging] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [approvalHiddenKey, setApprovalHiddenKey] = useState("");
  const canDevelop = chat.actor?.target_keys?.includes("target-development") === true;
  const accountScope = JSON.stringify([apiKey, chat.actor?.principal_id, chat.actor?.generation, chat.workspace]);
  const compaction = useSessionCompaction(chat, apiKey, active, fence);
  const skills = useSkills(apiKey, active && chat.ready && !!chat.actor, accountScope);
  const commandCatalog = useMemo(() => buildCommandCatalog(skills), [skills]);

  const featureRefreshKey = useMemo(() => {
    const stateResult = [...(chat.events ?? [])].reverse().find(event => {
      const data = event.data as Record<string, unknown> | undefined;
      return event.kind === "tool_end" && data && ["plan_update", "ask_user", "enter_plan_mode", "exit_plan_mode"].includes(String(data.name));
    });
    return JSON.stringify([chat.currentTurn?.id, chat.currentTurn?.status, stateResult?.run_id, stateResult?.seq]);
  }, [chat.events, chat.currentTurn?.id, chat.currentTurn?.status]);

  const backgroundSubagentRunning = subagents.members.some(member => ["running", "approval"].includes(subagentState(member)));
  const features = useSessionFeatures({
    apiKey,
    principalId: chat.actor?.principal_id ?? "",
    generation: chat.actor?.generation ?? 0,
    workspaceId: chat.workspace,
    sessionId: chat.id,
    enabled: active && chat.ready && !!chat.session && !chat.session.deleted_at,
    running: backgroundSubagentRunning || chat.history.some(turn => turn.status === "running" || turn.status === "queued"),
    refreshKey: featureRefreshKey,
    fence,
  }, chat.refresh);

  useEffect(() => { setDiscarding(null); }, [accountScope, active]);
  useEffect(() => { setNewSelection(null); setNewReasoningEffort(null); setNewMode("default"); setGoalModeActive(false); setPaletteOpen(false); setApprovalHiddenKey(""); }, [accountScope]);
  useEffect(() => { setGoalModeActive(false); setApprovalHiddenKey(""); }, [chat.id]);
  const liveScope = useRef(accountScope); liveScope.current = accountScope;
  const [starting, setStarting] = useState<{ id: string; project: string; text: string; scope: string; stage: "bind" | "prepare" | "wait" | "failed" } | null>(null);
  const autoFlight = useRef("");
  useEffect(() => { setInfo(null); setProjectPickerOpen(false); setGroup(undefined); setProjects([]); setNewProject(""); setStarting(null); setStartNotice(""); autoFlight.current = ""; }, [accountScope]);
  useEffect(() => {
    if (!active || !chat.ready || chat.id || !canDevelop) return;
    const controller = new AbortController();
    void fetchProjectsPage(apiKey, controller.signal).then(value => { if (!controller.signal.aborted) setProjects(value.items.filter(project => project.workspace_id === chat.workspace)); }).catch(error => { if (!controller.signal.aborted) setStartNotice(chatReason(error)); });
    return () => controller.abort();
  }, [apiKey, accountScope, active, chat.ready, chat.id, canDevelop]);
  useEffect(() => {
    const onNew = (event: Event) => {
      const detail = (event as CustomEvent).detail;
      if (detail?.principal === chat.actor?.principal_id && detail?.generation === chat.actor?.generation && detail?.workspace === chat.workspace) {
        const nextGroup = typeof detail.group === "string" ? detail.group : undefined;
        setGroup(nextGroup);
        // 从某个项目分组新建时，项目选择同步为该组（项目）。
        setNewProject(nextGroup ?? ""); setStarting(null); setStartNotice("");
      }
    };
    window.addEventListener("krim:new-session", onNew);
    return () => window.removeEventListener("krim:new-session", onNew);
  }, [chat.actor?.principal_id, chat.actor?.generation, chat.workspace]);
  function chooseProject(projectId: string) {
    setNewProject(projectId); setGroup(undefined);
    openDevelopmentPanel(chat, "show-info");
    void fetchProjectsPage(apiKey).then(value => {
      if (liveScope.current === accountScope) setProjects(value.items.filter(project => project.workspace_id === chat.workspace));
    }).catch(error => { if (liveScope.current === accountScope) setStartNotice(chatReason(error)); });
  }
  function leavePendingTask() {
    if (!chat.ready || !chat.actor) return;
    const identity = chat.actor;
    chat.select(chat.workspace, "");
    window.dispatchEvent(new CustomEvent("krim:new-session", { detail: {
      principal: identity.principal_id, generation: identity.generation, workspace: chat.workspace,
    } }));
  }
  function confirmDiscard() {
    if (!discarding) return;
    const wasCurrent = chat.pending.some(intent => intent.id === discarding.id);
    if (!chat.discardPending(discarding)) return;
    setDiscarding(null);
    if (wasCurrent) leavePendingTask();
  }
  async function start(overrideText?: string, overrideMode?: ComposerMode) {
    const target = defaultFormalTarget(chat.actor?.target_keys);
    if (!target) { setStartNotice("当前账号未配置正式运行目标，无法创建新对话。"); return; }
    const text = overrideText ?? chat.draft;
    const effectiveMode = overrideMode ?? newMode;
    // 项目即分组：从组内新建始终携带组（项目）；组外新建仅开发目标沿用已选项目。
    const projectId = group ?? (target === "target-development" ? newProject || undefined : undefined);
    // 显式覆盖随创建冻结；无覆盖表示沿用账号默认，body 不携带 model_selection。
    const modelSelection = newSelection ? toWireSelection(newSelection, gateways?.models ?? []) ?? undefined : undefined;
    const reasoningEffort = !modelSelection && newReasoningEffort ? newReasoningEffort : undefined;
    if (!projectId || target !== "target-development") {
      if (effectiveMode === "plan") {
        const created = await chat.create(text.trim().split("\n")[0]!.slice(0, 128), target, projectId, text, modelSelection, reasoningEffort);
        if (!created || liveScope.current !== accountScope) return;
        try {
          await setInteractionMode(chat.workspace, created.id, { request_key: crypto.randomUUID(), mode: "plan" }, apiKey);
        } catch { /* fallback if older server lacks mode endpoint */ }
        await chat.submit(text, created);
        return;
      }
      // 非开发目标无需容器准备：带项目创建后直接提交一次。
      await chat.createAndSubmit(text, target, projectId, modelSelection, reasoningEffort);
      return;
    }
    const created = await chat.create(text.trim().split("\n")[0]!.slice(0, 128), target, projectId, text, modelSelection, reasoningEffort);
    if (!created || liveScope.current !== accountScope || new URL(location.href).searchParams.get("session") !== created.id) return;
    if (effectiveMode === "plan") {
      try {
        await setInteractionMode(chat.workspace, created.id, { request_key: crypto.randomUUID(), mode: "plan" }, apiKey);
      } catch { /* fallback if older server lacks mode endpoint */ }
    }
    chat.edit(text);
    setNewProject(projectId);
    setStarting({ id: created.id, project: projectId, text, scope: accountScope, stage: "bind" });
  }
  // 已有会话发送下一条：项目未就绪同样先走同一 prepare 入口，就绪后由同一 starting 流程提交。
  function sendWithPreparation(text?: string, recipient?: Session | null) {
    const projectId = development.binding?.project_id;
    if (!projectId || development.environment?.state === "ready"
      || (recipient !== undefined && recipient !== null && recipient.id !== chat.id)) return chat.submit(text, recipient);
    const transitional = development.environment !== null && TRANSITIONAL.includes(development.environment.state);
    setStarting({ id: chat.id, project: projectId, text: text ?? chat.draft, scope: accountScope, stage: transitional ? "wait" : "prepare" });
    return Promise.resolve();
  }
  useEffect(() => {
    if (!starting || !active || starting.scope !== accountScope || chat.id !== starting.id || chat.session?.id !== starting.id || chat.reading) return;
    if (starting.stage === "bind") {
      const marker = accountScope + starting.id;
      if (autoFlight.current === marker) return;
      autoFlight.current = marker;
      void development.bindProject(starting.project).then(() => {
        if (autoFlight.current === marker) autoFlight.current = "";
        setStarting(previous => previous?.id === starting.id && previous.scope === starting.scope && previous.stage === "bind" ? { ...previous, stage: "prepare" } : previous);
      });
    } else if (starting.stage === "prepare") {
      // 绑定状态先行：未读到匹配绑定时等待（bind 阶段回执/已有绑定都会推进），绑定明确失败才保留草稿退出。
      if (development.binding?.project_id !== starting.project) {
        if (development.notice && !development.busy) { setStarting(null); setStartNotice("首条消息已保留。请确认项目绑定后重新发送。"); }
        return;
      }
      const marker = accountScope + starting.id + ":prepare";
      if (autoFlight.current === marker) return;
      autoFlight.current = marker;
      void development.prepareEnvironment().then(prepared => {
        if (autoFlight.current === marker) autoFlight.current = "";
        setStarting(previous => previous?.id === starting.id && previous.scope === starting.scope && previous.stage === "prepare" ? { ...previous, stage: prepared ? "wait" : "failed" } : previous);
      });
    } else if (starting.stage === "wait") {
      const environment = development.environment;
      if (development.binding?.project_id === starting.project && environment?.project_id === starting.project && environment.state === "ready" && chat.session.revision >= development.binding.session_revision && !development.busy) {
        setStarting(null); void chat.submit(starting.text);
      } else if (environment?.project_id === starting.project && environment.state !== "ready" && !TRANSITIONAL.includes(environment.state)) {
        setStarting(null); setStartNotice("首条消息已保留。请确认项目环境就绪后重新发送。");
      } else if (development.notice && development.binding?.project_id !== starting.project && !development.busy) {
        setStarting(null); setStartNotice("首条消息已保留。请确认项目绑定后重新发送。");
      }
    } else {
      setStarting(null); setStartNotice("首条消息已保留。请确认项目环境就绪后重新发送。");
    }
  }, [starting, accountScope, active, chat.id, chat.session?.id, chat.session?.revision, chat.reading, development.binding?.project_id, development.environment?.project_id, development.environment?.state, development.busy, development.notice]);
  useEffect(() => { if (active) window.dispatchEvent(new Event("krim:focus-turn")); }, [active]);
  const workspaceMode = chat.session?.target_key === "target-workspace";
  const canRespondInteractions = chat.canWrite && chat.session?.owner_id === chat.actor?.principal_id
    && chat.session?.status === "open" && !chat.session.archived_at && !chat.session.deleted_at;

  const activeMode: ComposerMode = chat.session
    ? (features.interactions?.mode === "plan" ? "plan" : goalModeActive ? "goal" : "default")
    : newMode;

  const handleModeChange = useCallback(async (next: ComposerMode) => {
    setStartNotice("");
    if (!chat.session) {
      setNewMode(next);
      return;
    }
    if (!canRespondInteractions) return;
    const targetInteractionMode = next === "plan" ? "plan" : "execute";
    setGoalModeActive(next === "goal");
    if (features.interactions?.mode !== targetInteractionMode) {
      setModeChanging(true);
      try {
        await features.setMode(targetInteractionMode);
      } catch (error) {
        setStartNotice(chatReason(error));
      } finally {
        setModeChanging(false);
      }
    }
  }, [chat.session, canRespondInteractions, features]);

  // Ctrl/Cmd+Shift+K 全局命令面板快捷键（保留原生 Ctrl+K 给会话搜索）
  useEffect(() => {
    if (!active) return;
    function onKeyDown(event: KeyboardEvent) {
      if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === "k") {
        if (document.querySelector('[role="dialog"]')) return;
        event.preventDefault();
        setPaletteOpen(prev => !prev);
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [active]);

  // 计算会话内纯只读任务方框的锚定轮次与归档状态
  const planAnchor = useMemo(() => {
    const plan = features.plan;
    if (!plan || plan.total === 0 || chat.history.length === 0) {
      return { turnId: null as string | null, settled: false, abandoned: false };
    }
    let lastPlanTurnIndex = -1;
    for (let idx = chat.history.length - 1; idx >= 0; idx--) {
      const turn = chat.history[idx]!;
      const events = chat.turnEvents?.[turn.id] ?? (turn.id === chat.currentTurn?.id ? chat.events : []) ?? [];
      const detailEvents = chat.details[turn.id]?.events ?? [];
      const factsTools = (chat.turnFacts?.[turn.id]?.tools ?? chat.details[turn.id]?.facts?.tools) as Array<{ name?: string }> | undefined;
      const hitEvent = [...events, ...detailEvents].some(ev => {
        const data = ev.data as Record<string, unknown> | undefined;
        return (ev.kind === "tool_start" || ev.kind === "tool_end") && data && ["plan_update", "exit_plan_mode"].includes(String(data.name));
      });
      const hitFact = Array.isArray(factsTools) && factsTools.some(t => t.name === "plan_update" || t.name === "exit_plan_mode");
      if (hitEvent || hitFact) {
        lastPlanTurnIndex = idx;
        break;
      }
    }
    const hasOpenSteps = plan.counts.pending > 0 || plan.counts.in_progress > 0 || plan.counts.blocked > 0;
    const latestTurn = chat.history[chat.history.length - 1]!;
    const latestRunning = latestTurn.status === "running" || latestTurn.status === "queued";
    let anchorIndex = lastPlanTurnIndex;
    if (anchorIndex < 0) {
      // 刷新恢复后历史事件未加载时，仅当计划未完结才挂在最后一轮底部
      if (!hasOpenSteps) return { turnId: latestTurn.id, settled: true, abandoned: false };
      anchorIndex = chat.history.length - 1;
    } else if (hasOpenSteps && latestRunning && anchorIndex < chat.history.length - 1) {
      // 紧接着推进同一活跃计划时，保持跟在正在输出的最新回复底部
      anchorIndex = chat.history.length - 1;
    }
    const anchorTurn = chat.history[anchorIndex]!;
    const abandoned = hasOpenSteps && (anchorTurn.status === "cancelled" || anchorTurn.status === "failed");
    const supersededByNewTurn = anchorIndex < chat.history.length - 1 && !latestRunning;
    const settled = !hasOpenSteps || abandoned || supersededByNewTurn;
    return { turnId: anchorTurn.id, settled, abandoned };
  }, [features.plan, chat.history, chat.currentTurn?.id, chat.events, chat.turnEvents, chat.details, chat.turnFacts]);

  // 汇聚当前会话待处理的工具审批、Plan 确认与 AskUser 提问至统一上浮卡片
  const pendingToolApproval = useMemo<PendingToolApproval | null>(() => {
    if (workspaceMode || !chat.session || !chat.approvals.length) return null;
    const runningTurn = chat.history.find(t => t.status === "running" && t.run_id && chat.approvals.some(a => a.run_id === t.run_id));
    if (!runningTurn) return null;
    const record = chat.approvals.find(a => a.run_id === runningTurn.run_id);
    if (!record) return null;
    const target = turnPath(chat.workspace, chat.id, runningTurn.id) + "/approvals/" + encodeURIComponent(String(record.request_id ?? ""));
    return {
      turnId: runningTurn.id,
      record,
      name: String(record.name ?? "tool"),
      arguments: record.arguments,
      canAllowSession: !!chat.execution?.policy?.project_id && chat.execution.policy.project_access === "write",
      busy: chat.controlling,
      pending: chat.pendingControls.some(saved => saved.target === target),
    };
  }, [workspaceMode, chat.session, chat.approvals, chat.history, chat.workspace, chat.id, chat.execution?.policy?.project_id, chat.execution?.policy?.project_access, chat.controlling, chat.pendingControls]);

  const pendingPlanConfirmation = useMemo(() => {
    if (workspaceMode) return null;
    return features.interactions?.pending.find(item => item.kind === "plan_confirmation") ?? null;
  }, [workspaceMode, features.interactions]);

  const pendingUserQuestion = useMemo(() => {
    if (workspaceMode) return null;
    return features.interactions?.pending.find(item => item.kind === "user_input") ?? null;
  }, [workspaceMode, features.interactions]);

  const [approvalQueueIndex, setApprovalQueueIndex] = useState(0);
  const codeApprovalQueue = useMemo(() => {
    const queue: Array<{
      key: string;
      sourceLabel: string | null;
      toolApproval: PendingToolApproval | null;
      planConfirmation: typeof pendingPlanConfirmation;
      userQuestion: typeof pendingUserQuestion;
      subagentId: string | null;
      subagentApproval: (typeof subagents.approvalItems)[number]["approval"] | null;
    }> = [];
    if (pendingToolApproval) {
      queue.push({
        key: `tool:${String(pendingToolApproval.record.request_id ?? "")}`,
        sourceLabel: null,
        toolApproval: pendingToolApproval,
        planConfirmation: null,
        userQuestion: null,
        subagentId: null,
        subagentApproval: null,
      });
    }
    if (pendingPlanConfirmation) {
      queue.push({
        key: `plan:${pendingPlanConfirmation.id}:${pendingPlanConfirmation.revision}`,
        sourceLabel: null,
        toolApproval: null,
        planConfirmation: pendingPlanConfirmation,
        userQuestion: null,
        subagentId: null,
        subagentApproval: null,
      });
    }
    if (pendingUserQuestion) {
      queue.push({
        key: `question:${pendingUserQuestion.id}:${pendingUserQuestion.revision}`,
        sourceLabel: null,
        toolApproval: null,
        planConfirmation: null,
        userQuestion: pendingUserQuestion,
        subagentId: null,
        subagentApproval: null,
      });
    }
    if (!workspaceMode) {
      const canAllowSess = !!chat.execution?.policy?.project_id && chat.execution.policy.project_access === "write";
      for (const { agent, approval } of subagents.approvalItems) {
        queue.push({
          key: `subagent:${agent.agent_id}:${approval.request_id}`,
          sourceLabel: memberTitle(agent),
          toolApproval: {
            turnId: "",
            record: approval as unknown as Record<string, unknown>,
            name: approval.name,
            arguments: approval.arguments,
            canAllowSession: canAllowSess,
            busy: subagents.busy,
            pending: false,
          },
          planConfirmation: null,
          userQuestion: null,
          subagentId: agent.agent_id,
          subagentApproval: approval,
        });
      }
    }
    return queue;
  }, [
    pendingToolApproval,
    pendingPlanConfirmation,
    pendingUserQuestion,
    workspaceMode,
    subagents.approvalItems,
    subagents.busy,
    chat.execution?.policy?.project_id,
    chat.execution?.policy?.project_access,
  ]);
  const safeQueueIndex = codeApprovalQueue.length ? Math.min(approvalQueueIndex, codeApprovalQueue.length - 1) : 0;
  const activeQueueItem = codeApprovalQueue[safeQueueIndex] ?? null;
  const currentApprovalKey = activeQueueItem?.key ?? "";
  const approvalOverlayVisible = !!currentApprovalKey && approvalHiddenKey !== currentApprovalKey;

  async function handleRunCommand(entry: CommandEntry, args: string): Promise<boolean> {
    setStartNotice("");
    if (entry.id === "mode:plan") {
      await handleModeChange("plan");
      if (args) {
        if (!chat.session) await start(args, "plan");
        else await sendWithPreparation(args);
      }
      return true;
    }
    if (entry.id === "mode:goal") {
      await handleModeChange("goal");
      if (args) {
        if (chat.session) {
          try {
            await request(
              `/v2/workspaces/${encodeURIComponent(chat.workspace)}/sessions/${encodeURIComponent(chat.id)}/goal`,
              apiKey,
              { request_key: crypto.randomUUID(), objective: args },
            );
          } catch { /* fallback: submit prompt directly */ }
          await sendWithPreparation(args);
        } else {
          await start(args, "goal");
        }
      }
      return true;
    }
    if (entry.id === "mode:default") {
      await handleModeChange("default");
      return true;
    }
    if (entry.id === "session:compact") {
      if (!compaction.disabled) void compaction.compact();
      else setStartNotice("当前会话暂无法执行上下文整理。");
      return true;
    }
    if (entry.id === "session:model") {
      const btn = document.querySelector<HTMLButtonElement>(".chat-controls-right .control-chip.is-strong");
      btn?.click();
      return true;
    }
    if (entry.id === "session:permission") {
      const target = args.trim().toLowerCase();
      if (chat.session && (target === "manual" || target === "auto" || target === "bypass")) {
        await chat.execution.changeMode(target as ExecutionMode);
      } else {
        const trigger = document.querySelector<HTMLButtonElement>(".chat-controls-right .control-chip[aria-label^='执行模式']");
        trigger?.click();
      }
      return true;
    }
    if (entry.id === "session:new") {
      leavePendingTask();
      return true;
    }
    if (entry.id === "panel:files") {
      openDevelopmentPanel(chat, "files");
      return true;
    }
    if (entry.id === "panel:preview") {
      openDevelopmentPanel(chat, "browser");
      return true;
    }
    if (entry.id === "panel:subagents") {
      openDevelopmentPanel(chat, "subagents");
      return true;
    }
    if (entry.skill) {
      const prompt = args
        ? `请使用技能「${entry.skill.name}」处理以下任务：\n${args}`
        : `请使用技能「${entry.skill.name}」处理当前任务。`;
      if (!chat.session) await start(prompt);
      else await sendWithPreparation(prompt);
      return true;
    }
    return false;
  }

  const ratio = context.used !== null && context.limit ? Math.max(0, Math.min(1, context.used / context.limit)) : 0;
  const model = context.data?.configuration?.model ?? "模型信息";
  useEffect(() => {
    const project = development.project;
    if (!chat.session || !project || development.binding?.session_id !== chat.id || development.binding.project_id !== project.project_id) return;
    setNewProject(project.project_id);
    setProjects(previous => [project, ...previous.filter(item => item.project_id !== project.project_id)]);
  }, [accountScope, chat.id, chat.session?.id, development.project?.project_id, development.project?.title, development.binding?.session_id, development.binding?.project_id]);
  const selectedProject = projects.find(project => project.project_id === newProject);
  const emptyGuide = !chat.session && chat.ready && !chat.id ? <div className="chat-empty-guide">
    <div><h2>{selectedProject ? `在 ${selectedProject.title} 中开始新任务` : "开始一个新任务"}</h2><p>{canDevelop ? "确认绑定项目与容器状态后直接输入任务，发送首条消息自动创建会话。" : "直接输入任务开始对话；当前接入未开放开发项目。"}</p></div>
    <div className="empty-setup-grid">
      <button type="button" className="empty-setup-card" data-kind="project" disabled={!chat.canWrite || !canDevelop} onClick={() => setProjectPickerOpen(true)}><span className="empty-setup-icon"><Folder aria-hidden="true"/></span><span className="empty-setup-body"><span>绑定项目（点击切换或新建）</span><strong>{selectedProject?.title ?? "选择或新建项目"}</strong><small>{selectedProject ? "发送首条任务后绑定此项目" : "选择当前任务使用的开发项目"}</small></span></button>
      <button type="button" className="empty-setup-card" data-kind="environment" disabled={!chat.ready || !canDevelop} onClick={() => openDevelopmentPanel(chat, "environment")}><span className="empty-setup-icon"><Terminal aria-hidden="true"/></span><span className="empty-setup-body"><span>沙箱与工具就绪状态</span><strong>Linux 容器{development.environment ? ` · ${development.environment.state === "ready" ? "运行中" : "未就绪"}` : ""}</strong><small>会话创建后载入项目环境与可用工具</small></span></button>
    </div>
    <div className="empty-quick-prompts">{[["排查深色主题对比度", "检查 frontend/src 下深色主题对比度不足的状态徽标并给出修复补丁"], ["运行前端契约测试", "运行前端契约测试并汇总失败用例原因"], ["梳理 Trace 返回路由", "梳理 Observability 模块深链返回对话的路由参数"]].map(([label, text]) => <button type="button" className="empty-prompt-pill" key={label} disabled={!chat.canWrite} onClick={() => { chat.edit(text!); document.getElementById("chat-prompt")?.focus(); }}>{label}</button>)}</div>
  </div> : chat.ready && chat.id && !chat.session && !chat.reading ? <div className="chat-empty-guide"><h2>无法打开这条对话</h2><p>请确认当前身份，或返回会话列表选择其他对话。</p><Button variant="outline" onClick={() => chat.select(chat.workspace, "")}>返回新任务</Button><Button variant="outline" onClick={chat.refresh}>重新读取</Button></div> : undefined;
  return <section hidden={!active} className="chat-workbench chat-subagents" aria-label="对话工作台">
    <section className={`chat-main${workMaximized ? " is-hidden-by-max" : ""}`} aria-label="对话">
      {(chat.notice || startNotice || chat.pending.length > 0 || (chat.otherPending?.length ?? 0) > 0 || chat.pendingControls.length > 0) && <div className="chat-feedback-region">
        {(chat.notice || startNotice) && <div className="chat-notice" data-tone={!apiKey && chat.notice === "请连接 Krim 服务，输入访问密钥开始使用" ? "info" : undefined}><p role="status">{chat.notice || startNotice}</p>{!chat.session && <Button variant="outline" aria-label="刷新对话" onClick={chat.refresh}><RefreshCw aria-hidden="true" />刷新</Button>}{chat.notice?.includes("连接") && <Button variant="outline" onClick={onConnect}>连接</Button>}</div>}
        {chat.pending.length > 0 && <div className="chat-pending chat-pending-compact" role="status"><strong>{chat.pending.every(chat.posting) ? "提交中" : c.unknown}</strong>{chat.pending.map(intent => <div key={intent.id}><span data-ui-data>{intent.kind === "session" ? intent.body.title : chat.list.find(value => value.id === intent.session_id)?.title ?? (intent.session_id ?? "").slice(0, 8)}</span><Button variant="outline" disabled={chat.posting(intent)} onClick={() => void chat.recover(intent)}>{c.find}</Button><Button variant="ghost" disabled={chat.posting(intent)} onClick={() => setDiscarding(intent)}>移除本机记录</Button></div>)}<p>服务端可能已经接收这条任务。可以继续开始新任务，查找原请求不会自动重放。</p><Button variant="outline" disabled={!chat.ready} onClick={leavePendingTask}>移出并开始新任务</Button></div>}
        {(chat.otherPending?.length ?? 0) > 0 && <details className="chat-pending chat-pending-secondary"><summary><strong>{chat.otherPending.length === 1 ? "之前有一条任务还没确认" : `之前有 ${chat.otherPending.length} 条任务还没确认`}</strong><span>当前对话不受影响</span></summary><div className="chat-pending-secondary-body"><p>这是一条之前提交的任务。展开后可以查看结果，或者清理这条本机记录。操作不会自动重复发送任务。</p>{chat.otherPending.map(intent => <div key={intent.id}><span>{intent.body.title ?? "之前的任务"}</span><Button variant="outline" disabled={chat.posting(intent)} onClick={() => void chat.recover(intent)}>查看任务结果</Button><Button variant="ghost" disabled={chat.posting(intent)} onClick={() => setDiscarding(intent)}>清理记录</Button></div>)}</div></details>}
        {chat.pendingControls.map(value => <div className="chat-pending" key={String(value.body.request_key)}><span>操作结果未确认</span><Button variant="outline" disabled={value.rejected && (value.target.includes("/approvals/") ? !chat.canApprove : !chat.canWrite)} onClick={() => void chat.recoverControl(value)}>{value.rejected ? "重试原操作" : "查找操作结果"}</Button></div>)}
      </div>}
      <ChatHistory
        chat={chat}
        onOpenSubagent={agentId => openDevelopmentPanel(chat, "subagents", agentId)}
        onOpenFile={path => openDevelopmentPanel(chat, "open-file", undefined, path)}
        onTrace={turnId => { if (active && chat.session?.id) onTrace?.(chat.workspace, chat.session.id, turnId); }}
        plan={!workspaceMode ? features.plan : null}
        planTurnId={!workspaceMode ? planAnchor.turnId : null}
        planSettled={planAnchor.settled}
        planAbandoned={planAnchor.abandoned}
        planLoading={features.paging}
        planError={features.planError}
        onLoadMorePlan={features.loadMore}
        onRetryPlan={features.reload}
        approvalHandledExternally={!workspaceMode}
        empty={emptyGuide}
      >
        {workspaceMode && <SubagentApprovals state={subagents} chat={chat}/>}
        {workspaceMode && <SessionFeatures key={JSON.stringify([apiKey, chat.actor?.principal_id, chat.actor?.generation, chat.workspace, chat.id])} chat={chat} apiKey={apiKey} active={active} fence={fence} backgroundRunning={backgroundSubagentRunning} />}
      </ChatHistory>
      <SubagentSummary state={subagents} chat={chat}/>
      {workspaceMode ? <details className="workspace-task-area"><summary><strong>工作区任务</strong><span>输入文件、工作请求与完成条件</span></summary><Suspense fallback={null}><WorkspacePanel key={JSON.stringify([chat.actor?.principal_id, chat.actor?.generation, chat.workspace, chat.id])} chat={chat} apiKey={apiKey} active={active} fence={fence} /></Suspense></details> : (
        <ChatComposer
          chat={{ ...chat, submit: sendWithPreparation }}
          busy={!!starting}
          onStart={starting ? undefined : () => { void start(); }}
          mode={activeMode}
          modeChanging={modeChanging}
          onModeChange={next => { void handleModeChange(next); }}
          commands={commandCatalog}
          onRunCommand={handleRunCommand}
          suppressSlashMenu={approvalOverlayVisible}
          overlay={
            <ComposerApprovalMenu
              toolApproval={activeQueueItem?.toolApproval ?? null}
              planConfirmation={activeQueueItem?.planConfirmation ?? null}
              userQuestion={activeQueueItem?.userQuestion ?? null}
              sourceLabel={activeQueueItem?.sourceLabel ?? null}
              queueIndex={safeQueueIndex}
              queueTotal={codeApprovalQueue.length}
              onQueueNavigate={delta => setApprovalQueueIndex(prev => (prev + delta + codeApprovalQueue.length) % codeApprovalQueue.length)}
              canApprove={chat.canApprove && (!activeQueueItem?.subagentId || chat.session?.status === "open")}
              canRespond={canRespondInteractions}
              canSwitchExecutionMode={!!chat.execution?.policy?.project_id && chat.execution.policy.project_access === "write" && canRespondInteractions}
              hidden={!!currentApprovalKey && approvalHiddenKey === currentApprovalKey}
              onToggleHidden={hide => setApprovalHiddenKey(hide ? currentApprovalKey : "")}
              onToolDecision={async (item, allow, scope: ApprovalScope, feedback) => {
                if (activeQueueItem?.subagentId && activeQueueItem.subagentApproval) {
                  await subagents.approve(activeQueueItem.subagentId, activeQueueItem.subagentApproval, allow, scope);
                  return;
                }
                const turn = chat.history.find(t => t.id === item.turnId) ?? null;
                await chat.control(turn, "approval", item.record, allow, undefined, undefined, scope, feedback);
              }}
              onPlanConfirm={async (req, body, switchToAuto) => {
                if (switchToAuto && chat.execution?.policy?.mode === "manual") {
                  await chat.execution.changeMode("auto");
                }
                await features.answer(req, body);
              }}
              onPlanReject={async (req, body) => {
                await features.answer(req, body);
              }}
              onQuestionAnswer={async (req, body) => {
                await features.answer(req, body);
              }}
              onCancelInteraction={async (req, body) => {
                await features.cancel(req, body);
              }}
            />
          }
        />
      )}
      <footer className="chat-controls" aria-label="会话控制栏">
        <div className="chat-controls-left"><button type="button" className="control-chip" disabled={!chat.ready} onClick={() => openDevelopmentPanel(chat, "environment")}><Terminal aria-hidden="true"/>Linux 环境</button><button type="button" className="control-chip" disabled={!chat.ready} onClick={() => chat.session ? openDevelopmentPanel(chat, "project") : setProjectPickerOpen(true)}><Folder aria-hidden="true"/>{development.project?.title ?? projects.find(project => project.project_id === newProject)?.title ?? "选择项目"}</button></div>
        <div className="chat-controls-right">
          {gateways ? <ModelGatewayControls apiKey={apiKey} chat={{ id: chat.id, workspace: chat.workspace, session: chat.session ? { revision: chat.session.revision, owner_id: chat.session.owner_id } : null, actor: chat.actor ? { principal_id: chat.actor.principal_id, generation: chat.actor.generation } : null, canWrite: chat.canWrite && (!chat.session || chat.session.status === "open" && !chat.session.archived_at && !chat.session.deleted_at), running: chat.history.some(value => value.status === "queued" || value.status === "running"), refresh: chat.refresh }} sessionPath={chat.workspace && chat.id ? chatPath(chat.workspace, chat.id) : ""} frozen={{ model: context.data?.configuration?.model ?? null, effort: context.data?.configuration?.reasoning_effort ?? null, thinking: context.data?.configuration?.thinking ?? null }} onNewSelection={setNewSelection} newSelection={newSelection} newReasoningEffort={newReasoningEffort} onNewReasoningEffort={setNewReasoningEffort}/> : <>
          <button type="button" ref={modelRef} className="control-chip is-strong" aria-haspopup="menu" aria-expanded={info === "model"} onClick={() => setInfo(info === "model" ? null : "model")}><span className="control-model-name" title={model}>{model}</span><ChevronDown aria-hidden="true"/></button>
          <button type="button" ref={extraRef} className="control-chip" aria-haspopup="menu" aria-expanded={info === "extra"} onClick={() => setInfo(info === "extra" ? null : "extra")}>Extra<ChevronDown aria-hidden="true"/></button>
          </>}
          {!chat.session && <button type="button" className="control-chip" title="创建会话后可切换权限模式" disabled>权限模式</button>}
          {chat.session && <SessionExecutionControl execution={chat.execution} canChange={chat.canWrite && chat.session.status === "open" && !chat.session.archived_at && !chat.session.deleted_at} />}
          <button type="button" className="context-meter" disabled={!chat.ready} aria-label={`上下文用量预估 ${contextCount(context.used)} / ${contextCount(context.limit)}`} title={`上次请求输入预估 ${contextCount(context.used)} / ${contextCount(context.limit)} tokens${context.manifest ? ` · ${context.manifest.counter_version}` : ""}`} onClick={() => openDevelopmentPanel(chat, "context")}><svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" strokeWidth="2" opacity=".22"/><circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" strokeWidth="2" strokeDasharray={`${ratio * 37.7} 37.7`} transform="rotate(-90 8 8)"/></svg><span>{context.used !== null && context.limit ? `${Math.round(context.used / context.limit * 100)}%` : "—"}</span></button>
        </div>
      </footer>
      <PopoverMenu open={info !== null} anchor={info === "model" ? modelRef.current : extraRef.current} placement="above" onClose={() => setInfo(null)} label={info === "model" ? "模型信息" : "运行配置"}>
        <p className="control-info-content">{info === "model" ? context.data?.configuration?.model ? `当前运行模型：${model}` : context.turnId ? "本轮未提供模型名称。模型接入在账号配置中管理。" : "完成首轮运行后显示实际模型配置。模型接入在账号配置中管理。" : `推理强度：${context.data?.configuration?.reasoning_effort ?? "未提供"}；思考配置：${context.data?.configuration?.thinking ?? "未提供"}`}</p>
      </PopoverMenu>
      <Dialog open={discarding !== null} onOpenChange={open => { if (!open) setDiscarding(null); }}><DialogContent aria-label="移除本机未确认记录">
        <DialogHeader><DialogTitle>移除这条待确认记录？</DialogTitle><DialogDescription>只删除本机的待确认记录，不会取消服务端可能已经接收的任务。移除后，这条记录将不再提供原请求找回入口。</DialogDescription></DialogHeader>
        <DialogFooter><Button variant="outline" onClick={() => setDiscarding(null)}>保留记录</Button><Button variant="destructive" disabled={!chat.ready || !!discarding && chat.posting(discarding)} onClick={confirmDiscard}>确认移除</Button></DialogFooter>
      </DialogContent></Dialog>
      <Dialog open={projectPickerOpen} onOpenChange={setProjectPickerOpen}><DialogContent className="new-session-project-dialog" aria-label="选择新会话项目" aria-describedby={undefined}><ProjectDialogBody key={accountScope} dev={development} apiKey={apiKey} projectId={newProject || null} workspace={chat.workspace} canCreate={chat.canWrite} onClose={() => setProjectPickerOpen(false)} onChoose={chooseProject}/></DialogContent></Dialog>
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        commands={commandCatalog}
        sessions={navigationSessions}
        onRunCommand={entry => { void handleRunCommand(entry, ""); }}
        onSelectSession={item => chat.select(item.workspace_id, item.id)}
      />
    </section>
    <DevelopmentPanel key={JSON.stringify([chat.actor?.principal_id, chat.actor?.generation, chat.workspace, chat.id])} chat={chat} apiKey={apiKey} active={active} fence={fence} development={development} onChooseProject={!chat.id && canDevelop ? chooseProject : undefined} subagents={subagents} onMaximizedChange={setWorkMaximized} dark={theme === "dark"} context={context} onContextTrace={() => { if (context.turnId && chat.id) onTrace?.(chat.workspace, chat.id, context.turnId, "context"); }}/>
  </section>;
}
