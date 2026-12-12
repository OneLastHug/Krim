import "./styles/account-identity.css";
import { useScrollbars } from "./hooks/use-scrollbars";
import { AppearanceSettings } from "./components/AppearanceSettings";
import { useCallback, useEffect, useRef, useState, type ReactNode, lazy, Suspense } from "react";
import { object, request, RequestError } from "./api";
import { readLoginState, saveLoginState } from "./lib/login-state";
import type { AccountTab } from "./components/AccountSettings";
import { ModelGatewaysProvider } from "./hooks/use-model-gateways";
import { useAccountIdentity } from "./hooks/use-account-identity";
import { ChatWorkbench } from "./components/ChatWorkbench";
import { RunAccess } from "./components/RunAccess";
import { useRun } from "./hooks/use-run";
import { Button } from "./components/ui/button";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { KrimSelect } from "./components/ui/krim-select";
import { WorkbenchLayout } from "./components/WorkbenchLayout";
import { WorkbenchInspector } from "./components/WorkbenchInspector";
import { parseActor, type Actor } from "./lib/session-contracts";
import { readWorkbenchView, type WorkbenchView } from "./lib/workbench-route";
import { defaultFormalTarget } from "./lib/run-requests";
import { useDisplayTheme } from "./lib/use-display-theme";
import { useReadingSize } from "./hooks/use-reading-size";
import { chatReason } from "./lib/copy";
import type { SessionState } from "./hooks/use-session";
import type { ObsPage } from "./observability/obs-route";
import { readObsState, writeObsState } from "./observability/obs-route";
import { Folder, Globe, SquarePlus } from "lucide-react";
import { readSurface, selectedRoom } from "./features/collaboration/contracts";
import { useRooms } from "./features/collaboration/use-collaboration";

const ObservabilityModule = lazy(() => import("./observability").then(module => ({ default: module.ObservabilityModule })));
const AccountSettings = lazy(() => import("./components/AccountSettings").then(module => ({ default: module.AccountSettings })));
const ModelGatewaySettings = lazy(() => import("./components/ModelGatewaySettings").then(module => ({ default: module.ModelGatewaySettings })));
const RunComposer = lazy(() => import("./components/RunComposer").then(module => ({ default: module.RunComposer })));
const RunWorkspace = lazy(() => import("./components/RunWorkspace").then(module => ({ default: module.RunWorkspace })));
const EvaluationWorkbench = lazy(() => import("./components/EvaluationWorkbench").then(module => ({ default: module.EvaluationWorkbench })));
const EvaluationProductWorkbench = lazy(() => import("./components/EvaluationProductWorkbench").then(module => ({ default: module.EvaluationProductWorkbench })));
const EvaluationAutomationPanel = lazy(() => import("./components/EvaluationAutomationPanel").then(module => ({ default: module.EvaluationAutomationPanel })));
const CollaborationRooms = lazy(() => import("./features/collaboration/Rooms").then(module => ({ default: module.Rooms })));
const CollaborationRoomSearch = lazy(() => import("./features/collaboration/Rooms").then(module => ({ default: module.RoomSearch })));
const CollaborationThread = lazy(() => import("./features/collaboration/Thread"));
const CollaborationConfiguration = lazy(() => import("./features/collaboration/Configuration"));

function UnavailablePage({ title, children }: { title: string; children: ReactNode }) {
  return <section className="capability-page" aria-labelledby="capability-heading">
    <span className="page-section-label">Krim Agent</span>
    <h2 id="capability-heading">{title}</h2>
    <p>{children}</p>
  </section>;
}

export function App() {
  useScrollbars();
  const [{ key, loggedOut }, setLogin] = useState(readLoginState);
  const [keyOpen, setKeyOpen] = useState(false), [taskOpen, setTaskOpen] = useState(false);
  const [accountTab, setAccountTab] = useState<AccountTab>("profile");
  const preparedKey = useRef<string | null>(null);
  const [keyPrepared, setKeyPrepared] = useState(false);
  const chatFence = useRef(0);
  const [mode, setMode] = useState<WorkbenchView>(() => readWorkbenchView(new URL(location.href)));
  const [surface, setSurface] = useState(() => readSurface(new URL(location.href)));
  const agentActive = surface === "agent";
  const [agentRefresh, setAgentRefresh] = useState(0);
  const [agentDialog, setAgentDialog] = useState<"create" | "invite" | "roles" | "project" | "channels" | "search" | null>(null);
  const [obsPage, setObsPage] = useState<ObsPage>(() => readObsState(new URL(location.href)).page);
  const [sourceRun, setSourceRun] = useState(() => new URL(location.href).searchParams.get("source_run") ?? "");
  const [selectedChatId, setSelectedChatId] = useState("");
  const [modelConnection, setModelConnection] = useState<{ principal_id: string; generation: number; workspace_id: string; session_id: string; gateway_name: string | null } | null>(null);
  useEffect(() => {
    const receive = (event: Event) => {
      const value = (event as CustomEvent).detail;
      if (value && typeof value.principal_id === "string" && Number.isSafeInteger(value.generation) && typeof value.workspace_id === "string" && typeof value.session_id === "string" && (value.gateway_name === null || typeof value.gateway_name === "string")) setModelConnection(value);
    };
    window.addEventListener("krim:session-model-label", receive);
    return () => window.removeEventListener("krim:session-model-label", receive);
  }, []);
  const chatNavigation = useRef<{ key: string; state: SessionState } | null>(null);
  const liveKey = useRef(key);
  liveKey.current = key;
  const [, setChatNavigationRevision] = useState(0);
  const [selectedProductTaskId, setSelectedProductTaskId] = useState("");
  const [, redrawRoute] = useState(0);
  const [legacy, setLegacy] = useState<boolean | null>(null);
  const [identityState, setIdentity] = useState<{ key: string; actor: Actor } | null>(null);
  const identity = identityState?.key === key ? identityState.actor : null;
  const [identityLoading, setIdentityLoading] = useState(() => !loggedOut && readWorkbenchView(new URL(location.href)) !== "chat"), [identityError, setIdentityError] = useState("");
  const [httpEnabled, setHttpEnabled] = useState<boolean | null>(null);
  const [productEnabled, setProductEnabled] = useState<boolean | null>(null);
  const [automationEnabled, setAutomationEnabled] = useState(false);
  const [automationOpen, setAutomationOpen] = useState(false);
  const [chatMount, setChatMount] = useState(0);
  const [mountedModules, setMountedModules] = useState(() => ({
    trace: false, productEval: false, automation: false, legacyEval: false,
  }));
  const { theme, selectTheme } = useDisplayTheme();
  const { readingSize, selectReadingSize } = useReadingSize();
  const isLegacyRouteAvailable = !!identity?.legacy && !identityLoading;
  const run = useRun(key, !agentActive && mode === "run", isLegacyRouteAvailable ? JSON.stringify([identity!.principal_id, identity!.generation]) : null, defaultFormalTarget(identity?.target_keys));

  useEffect(() => {
    const url = new URL(location.href);
    if (mode === "trace" && url.searchParams.get("view") === "observe") {
      window.history.replaceState(null, "", writeObsState(url, readObsState(url)));
    }
  }, [mode]);

  const receiveChatNavigation = useCallback((value: SessionState, sourceKey: string) => {
    if (sourceKey !== liveKey.current) return;
    chatNavigation.current = { key: sourceKey, state: value };
    setChatNavigationRevision(revision => revision + 1);
  }, []);

  useEffect(() => {
    let current = true;
    const controller = new AbortController();
    setHttpEnabled(null); setProductEnabled(null); setAutomationEnabled(false);
    void request("/healthz", key, undefined, controller.signal).then(raw => {
      if (current) {
        const health = object(raw), value = health.http_enabled;
        setHttpEnabled(typeof value === "boolean" ? value : null);
        setProductEnabled(health.product_eval_enabled === true);
        setAutomationEnabled(health.evaluation_automation_enabled === true);
      }
    }).catch(() => { if (current) { setHttpEnabled(null); setProductEnabled(false); } });
    return () => { current = false; controller.abort(); };
  }, [key]);

  // 非对话页面仍读取同一个只读身份接口；会话账本仍只由 useSession 管理。
  useEffect(() => {
    if ((!agentActive && mode === "chat") || loggedOut) return;
    let current = true;
    const controller = new AbortController();
    setIdentityLoading(true);
    void request("/v2/me", key, undefined, controller.signal).then(raw => {
      const value = parseActor(raw);
      if (current && key === liveKey.current) {
        setIdentity({ key, actor: value });
        setLegacy(value.legacy);
        setIdentityLoading(false);
        setIdentityError("");
      }
    }).catch(error => {
      if (current && key === liveKey.current) {
        setIdentity(null);
        setIdentityLoading(false);
        setIdentityError(error instanceof RequestError && error.status === 401 && !key ? "" : chatReason(error));
      }
    });
    return () => { current = false; controller.abort(); };
  }, [key, mode, chatMount, loggedOut, agentActive]);

  const acceptChatIdentity = useCallback((value: Actor | null, error: string, sourceKey: string) => {
    if (sourceKey !== liveKey.current) return;
    setIdentity(value ? { key: sourceKey, actor: value } : null);
    setLegacy(value?.legacy ?? null);
    setIdentityLoading(value === null && !error);
    setIdentityError(error);
  }, []);

  function applyKey(value: string, preserveAccount = false) {
    preparedKey.current = null; setKeyPrepared(false);
    chatFence.current++;
    liveKey.current = value;
    setModelConnection(null);
    chatNavigation.current = null;
    run.invalidate();
    setSelectedChatId(""); setSelectedProductTaskId(""); setSourceRun("");
    const url = new URL(location.href);
    url.searchParams.delete("agent_room"); url.searchParams.delete("agent_workspace"); setAgentDialog(null);
    url.searchParams.delete("source_run"); url.searchParams.delete("product_candidate_id");
    for (const field of ["obs", "obs_status", "obs_session", "obs_turn", "obs_req", "obs_base", "obs_run", "obs_item", "obs_mode"]) url.searchParams.delete(field);
    if (!preserveAccount) {
      for (const field of ["workspace", "session", "turn", "run_id", "eval_id", "legacy_eval", "product_eval_id", "obs", "obs_status", "obs_session", "obs_turn", "obs_req", "obs_base", "obs_run", "obs_item", "obs_mode"]) url.searchParams.delete(field);
      url.hash = "";
      setAccountTab("profile");
    }
    window.history.replaceState(null, "", url);
    saveLoginState({ key: value, loggedOut: false });
    setLogin({ key: value, loggedOut: false }); setTaskOpen(false);
    setIdentity(null); setLegacy(null); setIdentityError(""); setIdentityLoading(true);
    setChatMount(revision => revision + 1);
  }

  function logout(message = "") {
    preparedKey.current = null; setKeyPrepared(false);
    chatFence.current++;
    liveKey.current = "";
    setModelConnection(null);
    chatNavigation.current = null;
    run.invalidate();
    saveLoginState({ key: "", loggedOut: true });
    setLogin({ key: "", loggedOut: true }); setIdentity(null); setLegacy(null);
    setIdentityError(message); setIdentityLoading(false); setKeyOpen(false); setTaskOpen(false);
    setSelectedChatId(""); setSelectedProductTaskId(""); setSourceRun("");
    setAccountTab("profile"); setChatMount(revision => revision + 1);
    const url = new URL(location.href);
    url.searchParams.delete("agent_room"); url.searchParams.delete("agent_workspace"); setAgentDialog(null);
    for (const field of ["workspace", "session", "turn", "run_id", "eval_id", "legacy_eval", "product_eval_id", "product_candidate_id", "source_run", "obs", "obs_status", "obs_session", "obs_turn", "obs_req", "obs_base", "obs_run", "obs_item", "obs_mode"]) url.searchParams.delete(field);
    url.hash = ""; window.history.replaceState(null, "", url);
  }

  useEffect(() => {
    const onPopState = () => {
      if (preparedKey.current) applyKey(preparedKey.current, true);
      chatFence.current++;
      const next = readWorkbenchView(new URL(location.href));
      setMode(next);
      setSurface(readSurface(new URL(location.href)));
      setAgentDialog(null);
      setObsPage(readObsState(new URL(location.href)).page);
      redrawRoute(value => value + 1);
      setSourceRun(new URL(location.href).searchParams.get("source_run") ?? ""); setSelectedProductTaskId("");
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  function choose(view: WorkbenchView) {
    if (preparedKey.current) applyKey(preparedKey.current, true);
    if (!agentActive && view === "chat" && mode === "trace" && readWorkbenchView(new URL(location.href)) === "trace") {
      const selection = readObsState(new URL(location.href));
      if (selection.session) { returnToTraceSession(selection.session); return; }
    }
    const url = new URL(location.href);
    url.searchParams.delete("surface");
    setSurface("code"); setAgentDialog(null);
    url.searchParams.set("view", view);
    if (productEnabled && (view === "eval" || view === "datasets")) {
      url.searchParams.delete("eval_id"); url.searchParams.delete("legacy_eval");
    }
    if (view !== mode || url.href !== location.href) {
      chatFence.current++;
      if (url.href !== location.href) window.history.pushState(null, "", url);
      if (view !== "chat" && legacy === null) setIdentityLoading(true);
      setMode(view); redrawRoute(value => value + 1);
      if (view === "trace") setObsPage(readObsState(url).page);
    }
  }

  function chooseObservabilityPage(page: ObsPage) {
    if (agentActive) return;
    if (!identity?.workspaces.some(value => value.workspace_id === productWorkspace)) return;
    const next = { ...readObsState(new URL(location.href)), page };
    const url = writeObsState(new URL(location.href), next);
    url.searchParams.set("view", "trace");
    url.searchParams.set("workspace", productWorkspace);
    window.history.pushState(null, "", url);
    setObsPage(page);
    if (mode !== "trace") setMode("trace");
  }

  function chooseWorkspace(workspace: string) {
    if (!identity?.workspaces.some(value => value.workspace_id === workspace)) return;
    chatFence.current++;
    chatNavigation.current = null;
    const url = new URL(location.href);
    url.searchParams.set("workspace", workspace);
    for (const field of ["session", "turn", "eval_id", "legacy_eval", "product_eval_id", "product_candidate_id", "source_run", "obs_session", "obs_turn", "obs_req", "obs_base", "obs_run", "obs_item"]) url.searchParams.delete(field);
    window.history.pushState(null, "", url);
    setSelectedChatId(""); setSelectedProductTaskId(""); setSourceRun("");
    setChatMount(value => value + 1);
  }

  function evaluateRun(workspace: string, id: string) {
    const membership = identity?.workspaces.find(value => value.workspace_id === workspace);
    if (productEnabled !== true || !membership || membership.role === "viewer" || !id) return;
    chatFence.current++;
    const url = new URL(location.href);
    url.searchParams.set("view", "datasets"); url.searchParams.set("workspace", workspace);
    url.searchParams.set("source_run", id);
    for (const field of ["eval_id", "legacy_eval", "product_eval_id", "product_candidate_id"]) url.searchParams.delete(field);
    window.history.pushState(null, "", url);
    setSourceRun(id); setSelectedProductTaskId(""); setMode("datasets");
  }

  function openTrace(workspace: string, sessionId: string, turnId: string, page: "runs" | "context" = "runs") {
    if (!workspace || !sessionId || !turnId) return;
    chatFence.current++;
    const url = writeObsState(new URL(location.href), {
      ...readObsState(new URL(location.href)), page, session: sessionId, turn: turnId,
      run: "", request: "", base: "", item: "", status: "",
    });
    url.searchParams.set("workspace", workspace);
    url.searchParams.delete("surface");
    setSurface("code"); setAgentDialog(null);
    window.history.pushState(null, "", url);
    setMode("trace");
    setObsPage(page);
    redrawRoute(value => value + 1);
  }

  function returnToTraceSession(sessionId: string) {
    if (!sessionId) return;
    chatFence.current++;
    const url = new URL(location.href);
    url.searchParams.set("view", "chat");
    url.searchParams.set("session", sessionId);
    const observation = readObsState(url);
    const turn = observation.session === sessionId ? observation.turn : "";
    if (turn) url.searchParams.set("turn", turn); else url.searchParams.delete("turn");
    window.history.pushState(null, "", url);
    const state = chatNavigation.current?.state;
    if (state?.ready && state.actor?.workspaces.some(item => item.workspace_id === productWorkspace)) state.select(productWorkspace, sessionId, turn || null);
    setMode("chat"); setSelectedChatId(sessionId); redrawRoute(value => value + 1);
  }

  function openFeedbackCandidate(runId: string, candidateId: string) {
    const membership = identity?.workspaces.find(value => value.workspace_id === productWorkspace);
    if (!membership || !productEnabled || !candidateId || !runId) return;
    const url = new URL(location.href);
    url.searchParams.set("view", "datasets"); url.searchParams.set("workspace", productWorkspace);
    url.searchParams.set("source_run", runId); url.searchParams.set("product_candidate_id", candidateId);
    for (const field of ["eval_id", "legacy_eval", "product_eval_id"]) url.searchParams.delete(field);
    chatFence.current++; window.history.pushState(null, "", url);
    setSourceRun(runId); setSelectedProductTaskId(""); setMode("datasets"); setAutomationOpen(false);
  }

  const selectProductCandidate = useCallback((id: string, runId?: string) => {
    const url = new URL(location.href);
    if (url.searchParams.get("view") !== "datasets" || url.searchParams.get("product_candidate_id") === id) return;
    url.searchParams.set("product_candidate_id", id);
    if (runId) { url.searchParams.set("source_run", runId); setSourceRun(runId); }
    else { url.searchParams.delete("source_run"); setSourceRun(""); }
    window.history.pushState(null, "", url); redrawRoute(value => value + 1);
  }, []);

  const selectProductTask = useCallback((id: string) => {
    setSelectedProductTaskId(id);
    const url = new URL(location.href);
    if (url.searchParams.get("view") === "eval" && url.searchParams.get("product_eval_id") !== id) {
      url.searchParams.set("product_eval_id", id);
      window.history.pushState(null, "", url);
    }
  }, []);

  function recordChatSelection(workspace: string, sessionId: string) {
    const url = new URL(location.href);
    if (url.searchParams.get("view") === "chat" && url.searchParams.get("workspace") === workspace && (url.searchParams.get("session") ?? "") === sessionId) return;
    window.history.pushState(null, "", url);
  }

  function recordEvaluationSelection(currentId: string) {
    const url = new URL(location.href);
    if (currentId && url.searchParams.get("eval_id") === currentId) return;
    window.history.pushState(null, "", url);
  }

  const currentUrl = new URL(location.href);
  const productWorkspace = identity?.workspaces.find(value => value.workspace_id === currentUrl.searchParams.get("workspace"))?.workspace_id ?? identity?.workspaces[0]?.workspace_id ?? "local";
  const productMembership = identity?.workspaces.find(value => value.workspace_id === productWorkspace);
  const productCanWrite = !!productMembership && productMembership.role !== "viewer";
  const agentWorkspace = identity?.workspaces.find(item => item.workspace_id === currentUrl.searchParams.get("agent_workspace"))?.workspace_id ?? productWorkspace;
  const agentMember = identity?.workspaces.find(item => item.workspace_id === agentWorkspace);
  const agentReady = agentActive && !loggedOut && !identityLoading && !keyPrepared && !!agentMember;
  const agentCanWrite = agentReady && agentMember?.role !== "viewer";
  const agentRoomId = agentReady ? selectedRoom(currentUrl, agentWorkspace) : "";
  const { rooms: agentRooms, error: agentRoomsError } = useRooms(key, agentReady ? agentWorkspace : "", chatMount + agentRefresh);
  const agentRoom = agentRooms?.find(room => room.id === agentRoomId);
  function openAgent() {
    if (agentActive) return;
    if (preparedKey.current) applyKey(preparedKey.current, true);
    const url = new URL(location.href);
    url.searchParams.set("surface", "agent");
    window.history.pushState(null, "", url);
    chatFence.current++; setTaskOpen(false); setIdentityLoading(!loggedOut); setSurface("agent");
  }
  function navigateAgent(workspace: string, room = "") {
    const url = new URL(location.href);
    url.searchParams.set("agent_workspace", workspace);
    if (room) url.searchParams.set("agent_room", room); else url.searchParams.delete("agent_room");
    if (url.href !== location.href) window.history.pushState(null, "", url);
    setAgentDialog(null); redrawRoute(value => value + 1);
  }
  const legacyEvaluation = productEnabled !== true || currentUrl.searchParams.has("eval_id") || currentUrl.searchParams.get("legacy_eval") === "1";
  const traceActive = !agentActive && !loggedOut && mode === "trace";
  const productEvalActive = !agentActive && !!productEnabled && !!identity && (mode === "datasets" || mode === "eval" && !legacyEvaluation && !(automationEnabled && automationOpen)) && !identityLoading;
  const automationActive = !agentActive && !!automationEnabled && !!identity && mode === "eval" && !legacyEvaluation && automationOpen && !identityLoading;
  const legacyEvalActive = !agentActive && mode === "eval" && legacyEvaluation && isLegacyRouteAvailable;
  useEffect(() => {
    if (
      (traceActive && !mountedModules.trace)
      || (productEvalActive && !mountedModules.productEval)
      || (automationActive && !mountedModules.automation)
      || (legacyEvalActive && !mountedModules.legacyEval)
    ) {
      setMountedModules(previous => ({
        trace: previous.trace || traceActive,
        productEval: previous.productEval || productEvalActive,
        automation: previous.automation || automationActive,
        legacyEval: previous.legacyEval || legacyEvalActive,
      }));
    }
  }, [traceActive, productEvalActive, automationActive, legacyEvalActive, mountedModules.trace, mountedModules.productEval, mountedModules.automation, mountedModules.legacyEval]);
  const mountTrace = !loggedOut && (traceActive || mountedModules.trace);
  const mountProductEval = !!productEnabled && !!identity && (productEvalActive || mountedModules.productEval);
  const mountAutomation = !!automationEnabled && !!identity && (automationActive || mountedModules.automation);
  const mountLegacyEval = legacyEvalActive || mountedModules.legacyEval;
  const objectId = mode === "chat" ? selectedChatId
    : mode === "run" ? isLegacyRouteAvailable ? run.id || currentUrl.hash.slice(1) || currentUrl.searchParams.get("run_id") || "" : ""
      : mode === "trace" ? readObsState(currentUrl).run || readObsState(currentUrl).turn
        : mode === "eval" ? (legacyEvaluation ? currentUrl.searchParams.get("eval_id") ?? "" : selectedProductTaskId) : "";
  const navigationState = chatNavigation.current?.key === key ? chatNavigation.current.state : null;
  const sidebarChat = identity && navigationState?.actor && navigationState.actor.principal_id === identity.principal_id && navigationState.actor.generation === identity.generation ? navigationState : null;
  const chatTitle = sidebarChat?.session?.title ?? sidebarChat?.list.find(value => value.id === sidebarChat?.id)?.title ?? "";
  // 切换会话时不提前使用另一个目标的接入标签；会话加载后核对完整指纹。
  const connectionTarget = sidebarChat?.session?.target_key
    ?? (selectedChatId || sidebarChat?.id ? null : defaultFormalTarget(identity?.target_keys));
  const accountIdentity = useAccountIdentity({
    apiKey: key, identity: loggedOut ? null : identity,
    targetKey: connectionTarget, targetFingerprint: sidebarChat?.session?.target_fingerprint,
    paused: keyPrepared,
    onIdentityStale: () => refreshAccount(),
    onUnauthorized: () => {
      if (preparedKey.current) return;
      logout("登录已失效，请重新输入访问密钥。");
    },
  });
  const accountName = identity ? accountIdentity.profile?.display_name
    ?? (accountIdentity.legacy ? "本地账号" : accountIdentity.profileLoading ? "正在读取账号" : "账号资料未读取") : "未登录";
  const selectedConnection = modelConnection?.principal_id === identity?.principal_id && modelConnection?.generation === identity?.generation && modelConnection?.workspace_id === sidebarChat?.workspace && modelConnection?.session_id === (sidebarChat?.id ?? "") ? modelConnection.gateway_name : null;
  const gatewayName = selectedConnection ?? accountIdentity.connection?.display_name
    ?? (accountIdentity.connectionLoading || !connectionTarget ? "正在读取接入" : "接入信息未读取");
  const workspaceNames = Object.fromEntries((accountIdentity.profile?.workspaces ?? []).map(value => [value.workspace_id, value.workspace_id === "local" && value.display_name === "local" ? "个人工作区" : value.display_name]));
  function openAccountTab(tab: AccountTab) { setAccountTab(tab); choose("settings"); }
  useEffect(() => {
    const open = () => { setAccountTab("gateways"); choose("settings"); };
    window.addEventListener("krim:gateway-settings", open);
    return () => window.removeEventListener("krim:gateway-settings", open);
  }, [mode]);
  function refreshAccount() {
    const source = key, owner = identity?.principal_id;
    void request("/v2/me", source).then(raw => {
      const actor = parseActor(raw);
      if (source !== liveKey.current || actor.principal_id !== owner) return;
      setIdentity({ key: source, actor }); setLegacy(actor.legacy);
      if (actor.generation !== identity?.generation) setChatMount(value => value + 1);
      accountIdentity.refresh();
    }).catch(() => { if (source === liveKey.current) accountIdentity.refresh(); });
  }

  return <ModelGatewaysProvider apiKey={key} identity={loggedOut ? null : identity}><div className={`app-shell${legacy === false ? " core-member" : ""}`} data-reading-size={readingSize}>
    <WorkbenchLayout
      apiKey={key}
      onAgent={openAgent}
      onCode={agentActive ? () => { const url = new URL(location.href); url.searchParams.delete("surface"); window.history.pushState(null, "", url); chatFence.current++; setAgentDialog(null); setSurface("code"); } : undefined}
      collaboration={agentActive ? { canCreate: agentCanWrite, create: () => setAgentDialog("create"), search: () => { if (agentReady) setAgentDialog("search"); }, customize: () => { if (agentReady) setAgentDialog("roles"); }, content: close => agentReady ? <Suspense fallback={null}><CollaborationRooms rooms={agentRooms} error={agentRoomsError} selected={agentRoomId} onSelect={id => { navigateAgent(agentWorkspace, id); close?.(); }}/></Suspense> : null } : undefined}
      collaborationTitle={agentRoom?.title}
      collaborationActions={agentReady && <>
        {identity && identity.workspaces.length > 1 && <KrimSelect compact className="workbench-workspace-select" label="协作工作区" value={agentWorkspace} options={identity.workspaces.map(item => [item.workspace_id, workspaceNames[item.workspace_id] ?? item.workspace_id] as const)} onChange={value => navigateAgent(value)} />}
        <Button variant="ghost" className="icon-button" aria-label="新建协作会话" title="新建协作会话" disabled={!agentCanWrite} onClick={() => setAgentDialog("create")}><SquarePlus aria-hidden="true"/></Button>
        {agentRoom && <Button variant="ghost" className="icon-button" aria-label="项目执行环境" title={agentRoom.project_id ? "项目执行环境" : "绑定项目"} onClick={() => setAgentDialog("project")}><Folder aria-hidden="true"/></Button>}
        {agentRoom && <Button variant="ghost" className="icon-button" aria-label="查看渠道" title="消息渠道" onClick={() => setAgentDialog("channels")}><Globe aria-hidden="true"/></Button>}
      </>}
      view={mode}
      identity={identity}
      identityLoading={identityLoading}
      identityError={identityError}
      accountName={accountName}
      gatewayName={gatewayName}
      workspaceNames={workspaceNames}
      accountAdmin={accountIdentity.profile?.platform_role === "platform_admin"}
      onAccountTab={openAccountTab}
      onLogout={() => logout()}
      theme={theme}
      onThemeSelect={selectTheme}
      readingSize={readingSize}
      onReadingSizeSelect={selectReadingSize}
      chatTitle={chatTitle}
      chat={sidebarChat}
      httpEnabled={httpEnabled === true}
      beforeSessionSelect={recordChatSelection}
      onNavigate={choose}
      onObservabilityPage={chooseObservabilityPage}
      observabilityPage={obsPage}
      onConnect={() => setKeyOpen(true)}
      onOpenTask={() => setTaskOpen(true)}
      canOpenTask={isLegacyRouteAvailable}
      actions={<>
        {mode !== "chat" && identity && identity.workspaces.length > 1 && <KrimSelect compact className="workbench-workspace-select" label="当前工作区" value={productWorkspace} options={identity.workspaces.map(value => [value.workspace_id, workspaceNames[value.workspace_id] ?? "工作区"] as const)} onChange={value => chooseWorkspace(value)} />}
      </>}
      inspector={<WorkbenchInspector view={mode} objectId={objectId} identity={identity} accountName={accountName} gatewayName={gatewayName} workspaceNames={workspaceNames}/>}
    >
      {agentActive && <>
        {!agentReady ? <UnavailablePage title={loggedOut ? "登录 Krim" : "协作"}>
          {loggedOut ? <Button variant="outline" onClick={() => setKeyOpen(true)}>输入访问密钥</Button> : identityError || "正在读取协作工作区…"}
        </UnavailablePage> : <>
          {agentRoomId && agentRooms?.some(room => room.id === agentRoomId) ? <ErrorBoundary title="协作会话加载异常" resetKey={`${chatMount}:${agentWorkspace}:${agentRoomId}`}>
            <Suspense fallback={<UnavailablePage title="正在加载协作会话">正在载入协作模块。</UnavailablePage>}>
              <CollaborationThread key={JSON.stringify([chatMount, identity?.principal_id, identity?.generation, agentWorkspace, agentRoomId])} apiKey={key} workspace={agentWorkspace} roomId={agentRoomId} canWrite={agentCanWrite} canApprove={agentMember?.approve === true} refresh={agentRefresh} currentUserId={identity?.principal_id} currentUserName={accountName} currentUserAvatar={accountIdentity.profile?.avatar_url} onInvite={() => setAgentDialog("invite")} onTrace={(sessionId, turnId) => openTrace(agentWorkspace, sessionId, turnId)}/>
            </Suspense>
          </ErrorBoundary>
            : <UnavailablePage title="协作会话">{agentRoomsError || (agentRoomId && agentRooms ? "当前身份无法读取这条会话。" : "从侧栏选择群聊或私聊。")}</UnavailablePage>}
          {agentDialog === "search" && <Suspense fallback={null}><CollaborationRoomSearch rooms={agentRooms} onSelect={id => navigateAgent(agentWorkspace, id)} onClose={() => setAgentDialog(null)}/></Suspense>}
          {agentDialog && agentDialog !== "search" && <ErrorBoundary title="协作配置加载异常" resetKey={`${chatMount}:${agentWorkspace}:${agentRoomId}:${agentDialog}`}>
            <Suspense fallback={null}>
              <CollaborationConfiguration key={JSON.stringify([chatMount, identity?.principal_id, identity?.generation, agentWorkspace, agentRoomId, agentDialog])} apiKey={key} workspace={agentWorkspace} roomId={agentRoomId} canWrite={agentCanWrite} mode={agentDialog} onClose={() => setAgentDialog(null)} onChanged={id => { setAgentRefresh(value => value + 1); if (id) navigateAgent(agentWorkspace, id); }}/>
            </Suspense>
          </ErrorBoundary>}
        </>}
      </>}
      <section className={`page-view${!loggedOut ? " chat-page-view" : ""}`} hidden={agentActive || mode !== "chat"} aria-label="对话页面">
        {!loggedOut ? <ChatWorkbench key={chatMount} theme={theme} apiKey={key} active={!agentActive && mode === "chat"} fence={chatFence} onLegacy={setLegacy} onIdentity={acceptChatIdentity} onChatState={receiveChatNavigation} onTrace={openTrace} onSelection={setSelectedChatId} onConnect={() => setKeyOpen(true)}/>
          : <UnavailablePage title="登录 Krim">{identityError || "使用访问密钥登录你的账号。"}<br/><Button variant="outline" onClick={() => setKeyOpen(true)}>输入访问密钥</Button></UnavailablePage>}
      </section>
      {!agentActive && <>
      <section className="page-view" hidden={mode !== "run"} aria-label="运行记录页面">
        {mode === "run" && (legacy === false ? <UnavailablePage title="运行记录暂不可用">当前身份未提供旧版运行接口。工作区任务仍可从对话入口发起。</UnavailablePage>
          : !isLegacyRouteAvailable ? <UnavailablePage title={identityLoading ? "正在读取身份" : "请连接以读取运行记录"}>{identityError || "确认当前身份的运行能力后显示对应记录。"}</UnavailablePage>
            : <ErrorBoundary title="运行记录模块加载异常" resetKey={`${chatMount}:${run.id}`}>
              <Suspense fallback={<UnavailablePage title="正在加载运行记录">正在载入运行记录模块。</UnavailablePage>}>
                <div className="workbench"><RunComposer run={run} onConnect={() => setKeyOpen(true)}/><RunWorkspace key={run.id} run={run} onCandidate={id => { if (productEnabled) evaluateRun(productWorkspace, id); else { setSourceRun(id); choose("eval"); } }}/></div>
              </Suspense>
            </ErrorBoundary>)}
      </section>
      <section className="page-view" hidden={mode !== "trace"} aria-label="Trace 页面">
        {mountTrace && <ErrorBoundary title="观测模块加载异常" resetKey={`${chatMount}:${mode}:${obsPage}`}>
          <Suspense fallback={<UnavailablePage title="正在加载观测">正在载入观测模块。</UnavailablePage>}>
            <ObservabilityModule key={`observability-${chatMount}`} active={mode === "trace"} apiKey={key} workspace={productWorkspace} identity={identity} identityLoading={identityLoading} theme={theme} page={obsPage} onPageChange={setObsPage} onNavigate={choose} onSession={returnToTraceSession} onEvaluate={productEnabled && productCanWrite ? runId => evaluateRun(productWorkspace, runId) : undefined}/>
          </Suspense>
        </ErrorBoundary>}
      </section>
      {productEnabled && (mode === "datasets" || mode === "eval" && !legacyEvaluation) && (identityLoading || !identity) && <UnavailablePage title={identityLoading ? "正在读取工作区" : "请连接工作区"}>{identityError || "正在确认当前身份与工作区能力。"}</UnavailablePage>}
      {productEnabled && automationEnabled && mode === "eval" && !legacyEvaluation && <nav className="product-eval-actions" aria-label="评测功能"><Button variant={automationOpen ? "ghost" : "secondary"} aria-pressed={!automationOpen} onClick={() => setAutomationOpen(false)}>评测任务</Button><Button variant={automationOpen ? "secondary" : "ghost"} aria-pressed={automationOpen} onClick={() => setAutomationOpen(true)}>持续回归</Button></nav>}
      {mountProductEval && <ErrorBoundary title="评测工作台加载异常" resetKey={`${chatMount}:${mode}:${productWorkspace}`}>
        <Suspense fallback={<UnavailablePage title="正在加载评测工作台">正在载入评测模块。</UnavailablePage>}>
          <EvaluationProductWorkbench key={`product-${chatMount}`} apiKey={key} workspace={productWorkspace} identity={identity!} canWrite={productCanWrite} canApprove={productCanWrite && productMembership?.approve === true} active={productEvalActive} view={mode === "datasets" ? "datasets" : "eval"} sourceRun={sourceRun} candidateId={currentUrl.searchParams.get("product_candidate_id") ?? undefined} onCandidateSelection={selectProductCandidate} taskId={currentUrl.searchParams.get("product_eval_id") ?? undefined} onTaskSelection={selectProductTask} onRun={isLegacyRouteAvailable ? id => { choose("run"); run.select(id); } : undefined}/>
        </Suspense>
      </ErrorBoundary>}
      {mountAutomation && <ErrorBoundary title="持续回归模块加载异常" resetKey={`${chatMount}:${productWorkspace}`}>
        <Suspense fallback={<UnavailablePage title="正在加载持续回归">正在载入持续回归模块。</UnavailablePage>}>
          <EvaluationAutomationPanel key={`automation-${chatMount}`} apiKey={key} workspace={productWorkspace} identity={identity!} active={automationActive} canWrite={productCanWrite} canApprove={productCanWrite && productMembership?.approve === true} isAdmin={productMembership?.role === "admin"} sourceRun={sourceRun} onCandidate={openFeedbackCandidate} onTask={id => { setAutomationOpen(false); selectProductTask(id); }}/>
        </Suspense>
      </ErrorBoundary>}
      <section className="page-view" hidden={mode !== "datasets" || productEnabled === true} aria-label="数据集页面">
        <UnavailablePage title="数据集工作流尚未独立接入">候选审核、样本编辑与冻结目前仍位于旧版评测流程中。{identityLoading ? "正在读取当前身份的能力。" : legacy === false ? "当前身份没有旧版评测能力。" : " 可前往评测查看现有能力。"}</UnavailablePage>
        {isLegacyRouteAvailable && <button className="inline-navigation" type="button" onClick={() => choose("eval")}>打开旧版评测</button>}
      </section>
      <section className="page-view" hidden={mode !== "eval" || !legacyEvaluation} aria-label="评测页面">
        {legacy === false ? <UnavailablePage title="旧版评测能力不可用">当前身份未提供旧版评测接口；中性评测页面尚未接入。</UnavailablePage>
          : !isLegacyRouteAvailable && <UnavailablePage title={identityLoading ? "正在读取身份" : "请连接以读取评测"}>{identityError || "确认当前身份的评测能力后显示可用入口。"}</UnavailablePage>}
        {mountLegacyEval && <ErrorBoundary title="旧版评测模块加载异常" resetKey={`${chatMount}:${mode}`}>
          <Suspense fallback={<UnavailablePage title="正在加载评测">正在载入评测模块。</UnavailablePage>}>
            <EvaluationWorkbench apiKey={key} active={legacyEvalActive} available={isLegacyRouteAvailable && legacyEvaluation} sourceRun={sourceRun} onRun={id => { choose("run"); run.select(id); }} beforeSelect={recordEvaluationSelection}/>
          </Suspense>
        </ErrorBoundary>}
      </section>
      <section className="page-view" hidden={mode !== "settings"} aria-label="设置页面">
        {mode === "settings" && !accountIdentity.legacy && <>
          {identity && accountIdentity.profile ? <ErrorBoundary title="账号设置模块加载异常" resetKey={`${chatMount}:${accountTab}`}>
            <Suspense fallback={<UnavailablePage title="正在加载设置">正在载入账号设置模块。</UnavailablePage>}>
              <AccountSettings key={JSON.stringify([key, identity.principal_id, identity.generation])}
                apiKey={key} identity={identity} profile={accountIdentity.profile} active tab={accountTab}
                onTabChange={setAccountTab} onProfileChange={refreshAccount}
                onKeyChange={value => applyKey(value, true)} onKeyPrepared={value => { saveLoginState({ key: value, loggedOut: false }); preparedKey.current = value; setKeyPrepared(true); }} onLogout={() => logout()}
                gatewayName={gatewayName} onConnect={() => setKeyOpen(true)} gateways={<ModelGatewaySettings/>} appearance={<AppearanceSettings theme={theme} onTheme={selectTheme} size={readingSize} onSize={selectReadingSize}/>}/>
            </Suspense>
          </ErrorBoundary>
            : <UnavailablePage title={accountIdentity.profileLoading || identityLoading ? "正在读取账号" : "账号设置"}>
              {accountIdentity.profileError || identityError || "使用访问密钥登录后管理个人资料。"}<br/>
              <Button variant="outline" onClick={() => identity ? refreshAccount() : setKeyOpen(true)}>{identity ? "重新读取" : "输入访问密钥"}</Button>
            </UnavailablePage>}
        </>}
        {mode === "settings" && accountIdentity.legacy && <section className="settings-page">
          <div className="settings-section"><h3>当前账号与工作区</h3>{identity ? <><p>{accountName} · {gatewayName}</p><ul>{identity.workspaces.map(workspace => <li key={workspace.workspace_id}><span>{workspaceNames[workspace.workspace_id] ?? "个人工作区"}</span><span>{workspace.role === "admin" ? "管理员" : workspace.role === "viewer" ? "只读" : "成员"}</span></li>)}</ul><p>{identity.legacy ? "旧版运行与评测能力可用。" : "当前身份提供工作区会话能力。"}</p></> : <p role="status">{identityLoading ? "正在读取账号与工作区能力。" : identityError || "登录后读取账号与工作区能力。"}</p>}</div>
        </section>}
        {mode === "settings" && accountIdentity.legacy && <section className="accounts-settings model-gateway-settings-wide"><ErrorBoundary title="模型接入设置加载异常" resetKey={`${chatMount}:legacy-gateways`}><Suspense fallback={null}><ModelGatewaySettings/></Suspense></ErrorBoundary></section>}
        {mode === "settings" && accountIdentity.legacy && <AppearanceSettings theme={theme} onTheme={selectTheme} size={readingSize} onSize={selectReadingSize}/>}
      </section>
      </>}
    </WorkbenchLayout>
    <RunAccess apiKey={key} onKey={applyKey} onOpen={id => { choose("run"); run.select(id); }} keyOpen={keyOpen} setKeyOpen={setKeyOpen} taskOpen={taskOpen} setTaskOpen={setTaskOpen} isLegacy={isLegacyRouteAvailable}/>
  </div></ModelGatewaysProvider>;
}
