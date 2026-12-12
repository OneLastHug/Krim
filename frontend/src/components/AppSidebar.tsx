import { useRef, useState, type ReactNode } from "react";
import { ArrowLeft, ChevronDown, CodeXml, Ellipsis, KeyRound, LogOut, Search, Settings2, SquarePen, UserRound, Users } from "lucide-react";
import type { AccountTab } from "./AccountSettings";
import type { Actor } from "../lib/session-contracts";
import type { SessionState } from "../hooks/use-session";
import type { WorkbenchView } from "../lib/workbench-route";
import type { ObsPage } from "../observability/obs-route";
import type { DisplayTheme } from "../lib/use-display-theme";
import type { ReadingSize } from "../hooks/use-reading-size";
import { workbenchNavigationEntries, workbenchThemeOptions, workbenchReadingSizes } from "./WorkbenchLayout";
import { PopoverMenu } from "./popover-menu";
import { SessionList } from "./SessionList";
import { Button } from "./ui/button";

const sectionLabels: Record<WorkbenchView, string> = {
  chat: "对话",
  run: "运行记录",
  trace: "Trace",
  datasets: "数据集",
  eval: "评测",
  settings: "设置",
};

const observationEntries = [
  ["overview", "概览"], ["runs", "运行"], ["session", "会话"], ["context", "上下文"],
  ["eval", "评测"], ["review", "复核"], ["status", "数据状态"],
] as const;

export type CollaborationNavigation = { content: (close?: () => void) => ReactNode; canCreate: boolean; create: () => void; search: () => void; customize: () => void };

export function AppSidebar({ collaboration, onAgent, onCode, active, apiKey = "", onCreateInGroup, identity, identityLoading, identityError, accountName = "", gatewayName = "", accountAdmin = false, onAccountTab, onLogout, chat, beforeSessionSelect, onClose, onNavigate, onObservabilityPage, observabilityPage = "context", onOpenSearch, onConnect, onCreate, theme, onThemeSelect, readingSize, onReadingSizeSelect, footerExtra, className = "" }: {
  active: WorkbenchView;
  collaboration?: CollaborationNavigation;
  onAgent?: () => void;
  onCode?: () => void;
  apiKey?: string;
  onCreateInGroup?: (groupId: string) => void;
  identity: Actor | null;
  identityLoading: boolean;
  identityError: string;
  accountName?: string; gatewayName?: string; workspaceNames?: Record<string, string>; accountAdmin?: boolean;
  onAccountTab?: (tab: AccountTab) => void; onLogout?: () => void;
  chat: SessionState | null;
  beforeSessionSelect?: (workspace: string, sessionId: string) => void;
  onClose?: () => void;
  onNavigate: (view: WorkbenchView) => void;
  onObservabilityPage?: (page: ObsPage) => void;
  observabilityPage?: ObsPage;
  onOpenSearch: () => void;
  onConnect: () => void;
  onCreate: () => void;
  theme: DisplayTheme;
  onThemeSelect: (theme: DisplayTheme) => void;
  readingSize: ReadingSize;
  onReadingSizeSelect: (size: ReadingSize) => void;
  footerExtra?: ReactNode;
  className?: string;
}) {
  const [accountOpen, setAccountOpen] = useState(false), [settingsOpen, setSettingsOpen] = useState(false), [navigationOpen, setNavigationOpen] = useState(false), [future, setFuture] = useState("");
  const accountRef = useRef<HTMLButtonElement>(null), settingsRef = useRef<HTMLButtonElement>(null);
  const chatMode = active === "chat";
  const invalidKey = Boolean(identityError && apiKey);
  const identityLabel = identity ? accountName || "账号" : identityLoading ? "正在读取账号" : invalidKey ? "登录失效" : "未登录";
  const connection = identity ? gatewayName || "正在读取接入" : identityLoading ? "读取账号" : invalidKey ? "请重新登录" : "未登录";
  const canCreate = !!chat?.ready && chat.canWrite;

  return <aside className={`app-sidebar ${className}`} aria-label="Krim Agent 工作区侧栏">
    {<div className="sidebar-code-navigation sidebar-buttons">
      <div className="sidebar-mode-tabs" aria-label="工作模式"><button type="button" aria-current={collaboration ? "page" : undefined} onClick={() => { if (!onAgent) { setFuture("敬请期待"); return; } setFuture(""); onAgent(); onClose?.(); }}>Krim Agent</button><button type="button" aria-current={collaboration ? undefined : "page"} aria-label="导航到对话" onClick={() => { if (onCode) onCode(); else onNavigate("chat"); }}><CodeXml aria-hidden="true"/>Code</button></div>
      {collaboration ? <>
        <Button variant="ghost" className="sidebar-code-action" disabled={!collaboration.canCreate} onClick={() => { collaboration.create(); onClose?.(); }}><SquarePen aria-hidden="true"/>新建会话<kbd aria-hidden="true">Ctrl⇧N</kbd></Button>
        <Button variant="ghost" className="sidebar-code-action" disabled={!identity} onClick={() => { collaboration.search(); onClose?.(); }}><Search aria-hidden="true"/>搜索会话<kbd aria-hidden="true">Ctrl K</kbd></Button>
        <Button variant="ghost" className="sidebar-code-action" disabled={!identity} onClick={() => { collaboration.customize(); onClose?.(); }}><Settings2 aria-hidden="true"/>自定义</Button>
      </> : <>
      {!chatMode && <Button variant="ghost" className="sidebar-code-action" onClick={() => { onNavigate("chat"); onClose?.(); }}><ArrowLeft aria-hidden="true"/>返回对话</Button>}
      <Button variant="ghost" className="sidebar-code-action" aria-label="新建对话" disabled={!canCreate} onClick={() => { onCreate(); onClose?.(); }}><SquarePen aria-hidden="true"/>新会话<kbd aria-hidden="true">Ctrl⇧N</kbd></Button>
      <Button variant="ghost" className="sidebar-code-action" aria-label="查找对话" disabled={!identity} onClick={() => { onOpenSearch(); onClose?.(); }}><Search aria-hidden="true"/>搜索会话<kbd aria-hidden="true">Ctrl K</kbd></Button>
      <Button variant="ghost" className="sidebar-code-action" onClick={() => setFuture("敬请期待")}><Settings2 aria-hidden="true"/>自定义</Button>
      <Button variant="ghost" className="sidebar-code-action" aria-expanded={navigationOpen} onClick={() => setNavigationOpen(open => !open)}><Ellipsis aria-hidden="true"/>更多</Button>
      {future && <p className="session-sidebar-notice" role="status">{future}</p>}
      {(navigationOpen || !chatMode) && <nav className="sidebar-more-navigation" aria-label="工作台分区">{workbenchNavigationEntries.filter(entry => entry.id !== "chat" && (entry.id !== "run" || identity?.legacy)).map(({ id, label, icon: Icon }) => <Button key={id} variant="ghost" className="sidebar-code-action" aria-label={`导航到${label}`} aria-current={active === id ? "page" : undefined} onClick={() => { onNavigate(id); onClose?.(); }}><Icon aria-hidden="true"/>{label}</Button>)}</nav>}
      </>}
    </div>}
    {collaboration ? collaboration.content(onClose) : <>
    {chatMode && chat && <SessionList chat={chat} apiKey={apiKey} onCreateInGroup={onCreateInGroup} beforeSelect={(workspace, sessionId) => { beforeSessionSelect?.(workspace, sessionId); onClose?.(); }} />}
    {active === "trace" ? <nav className="sidebar-current-section sidebar-observability-nav" aria-label="观测分析">
      <span className="workspace-label">观测分析</span>
      {observationEntries.map(([id, label]) => <button key={id} type="button" className="sidebar-observe-link" aria-current={observabilityPage === id ? "page" : undefined} onClick={() => { onObservabilityPage?.(id); onClose?.(); }}>{label}</button>)}
    </nav> : !chatMode && <section className="sidebar-current-section" aria-label="当前分区"><span className="workspace-label">当前分区</span><strong>{sectionLabels[active]}</strong></section>}
    </>}
    {footerExtra && <div className="sidebar-footer-extra">{footerExtra}</div>}
    <div className="sidebar-account">
      <Button variant="ghost" className="account-button" ref={accountRef} aria-label="账号菜单" title={identity ? `${identityLabel} · ${connection}` : identityLabel} aria-haspopup="menu" aria-expanded={accountOpen} onClick={() => identity ? setAccountOpen(open => !open) : onConnect()}>
        <span className="account-avatar" aria-hidden="true">{identity ? identityLabel[0] : <KeyRound aria-hidden="true" />}</span>
        <span className="account-identity-line"><strong title={identityLabel}>{identityLabel}</strong>{identity && <><span className="identity-dot">·</span><span className="account-gateway" title={connection}>{connection}</span></>}</span>
        <ChevronDown aria-hidden="true" />
      </Button>
      <Button variant="ghost" className="icon-button small" ref={settingsRef} aria-label="设置" title="设置" aria-haspopup="menu" aria-expanded={settingsOpen} onClick={() => setSettingsOpen(open => !open)}><Settings2 aria-hidden="true" /></Button>
    </div>

    <PopoverMenu open={accountOpen && !!identity} anchor={accountRef.current} onClose={() => setAccountOpen(false)} placement="above" label="账号菜单">
      <div className="menu-identity">
        <div><strong title={identityLabel}>{identityLabel}</strong><span>{connection}</span></div>
      </div>
      <button type="button" role="menuitem" className="menu-item" onClick={() => { setAccountOpen(false); onAccountTab?.("profile"); onClose?.(); }}><UserRound aria-hidden="true" />个人资料</button>
      <button type="button" role="menuitem" className="menu-item" onClick={() => { setAccountOpen(false); onAccountTab?.("gateways"); onClose?.(); }}><Settings2 aria-hidden="true"/>接入与模型</button>
      {accountAdmin && <button type="button" role="menuitem" className="menu-item" onClick={() => { setAccountOpen(false); onAccountTab?.("accounts"); onClose?.(); }}><Users aria-hidden="true" />账号管理</button>}
      <hr className="menu-separator" />
      <button type="button" role="menuitem" className="menu-item" onClick={() => { setAccountOpen(false); onConnect(); }}><KeyRound aria-hidden="true" />切换账号</button>
      <button type="button" role="menuitem" className="menu-item" onClick={() => { setAccountOpen(false); onLogout?.(); onClose?.(); }}><LogOut aria-hidden="true" />退出登录</button>
    </PopoverMenu>

    <PopoverMenu open={settingsOpen} anchor={settingsRef.current} onClose={() => setSettingsOpen(false)} label="设置" className="settings-popover">
      <h3>设置</h3>
      <section>
        <h4>主题</h4>
        <div className="theme-options pop-grid" role="group" aria-label="选择显示主题">
          {workbenchThemeOptions.map(option => <Button key={option.id} variant="ghost" className={theme === option.id ? "is-selected" : ""} aria-pressed={theme === option.id} onClick={() => { onThemeSelect(option.id); setSettingsOpen(false); }}><span className={`theme-swatch theme-swatch-${option.id}`} aria-hidden="true"></span>{option.label}</Button>)}
        </div>
      </section>
      <section>
        <h4>阅读字号</h4>
        <div className="reading-size-options pop-grid sizes" role="group" aria-label="选择阅读字号">
          {workbenchReadingSizes.map(size => <Button key={size} variant="ghost" className={readingSize === size ? "is-selected" : ""} aria-pressed={readingSize === size} onClick={() => { onReadingSizeSelect(size); setSettingsOpen(false); }}>{size}</Button>)}
        </div>
      </section>
      <button type="button" role="menuitem" className="menu-item" onClick={() => { setSettingsOpen(false); onNavigate("settings"); onClose?.(); }}>全部设置…</button>
    </PopoverMenu>
  </aside>;
}
