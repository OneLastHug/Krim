import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { CornerDownLeft, Square } from "lucide-react";
import { Button } from "./ui/button";
import { Textarea } from "./ui/textarea";
import { Label } from "./ui/label";
import { chatCopy as c } from "../lib/copy";
import {
  BUILTIN_COMMANDS,
  filterCommands,
  parseSlashInput,
  type CommandEntry,
  type ComposerMode,
} from "../lib/commands";
import type { SessionState } from "../hooks/use-session";
import "./chat-composer-commands.css";

const MODE_LABELS: Record<ComposerMode, string> = {
  default: "默认",
  plan: "Plan",
  goal: "Goal",
};

export function ChatComposer({
  chat,
  onStart,
  busy = false,
  mode = "default",
  modeChanging = false,
  onModeChange,
  commands = BUILTIN_COMMANDS,
  onRunCommand,
  suppressSlashMenu = false,
  overlay,
}: {
  chat: SessionState;
  onStart?: () => void;
  busy?: boolean;
  mode?: ComposerMode;
  modeChanging?: boolean;
  onModeChange?: (next: ComposerMode) => void;
  commands?: readonly CommandEntry[];
  onRunCommand?: (entry: CommandEntry, args: string) => boolean | void | Promise<boolean | void>;
  suppressSlashMenu?: boolean;
  overlay?: ReactNode;
}) {
  const composing = useRef(false);
  const input = useRef<HTMLTextAreaElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const value = chat.turnPending?.body.text ?? chat.draft;
  const waiting = chat.history.some(t => t.status === "running" || t.status === "queued");
  const disabled = busy || !chat.ready || (!chat.session ? !onStart || chat.creating || !!chat.newPending : chat.reading || chat.session.status !== "open" || chat.session.dispatch_paused) || !chat.canWrite || !!chat.turnPending || chat.sending;
  const action = chat.sending ? "提交中" : waiting ? c.enqueue : c.send;
  const running = !!chat.currentTurn && ["queued", "running"].includes(chat.currentTurn.status);

  const [slashForced, setSlashForced] = useState(false);
  const [slashIndex, setSlashIndex] = useState(0);
  const [modeMenuOpen, setModeMenuOpen] = useState(false);

  const typedSlashQuery = useMemo(() => {
    if (!value.startsWith("/") || value.includes("\n") || /\s/.test(value)) return null;
    return value;
  }, [value]);

  const slashOpen = !disabled && !suppressSlashMenu && (slashForced || typedSlashQuery !== null);
  const filteredCommands = useMemo(
    () => (slashOpen ? filterCommands(commands, typedSlashQuery ?? "") : []),
    [slashOpen, commands, typedSlashQuery],
  );
  const activeSlashIndex = filteredCommands.length ? Math.min(slashIndex, filteredCommands.length - 1) : -1;

  useEffect(() => {
    setSlashIndex(0);
  }, [typedSlashQuery]);

  useEffect(() => {
    if (suppressSlashMenu) {
      setSlashForced(false);
      setModeMenuOpen(false);
    }
  }, [suppressSlashMenu]);

  useEffect(() => {
    if (!slashOpen && !modeMenuOpen) return;
    function onPointerDown(event: MouseEvent) {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) {
        setSlashForced(false);
        setModeMenuOpen(false);
      }
    }
    window.addEventListener("mousedown", onPointerDown);
    return () => window.removeEventListener("mousedown", onPointerDown);
  }, [slashOpen, modeMenuOpen]);

  useLayoutEffect(() => {
    const element = input.current;
    if (!element) return;
    const resize = () => {
      const maximum = Math.max(20, Math.min(220, window.innerHeight * 0.34));
      element.style.height = "0px";
      const height = element.scrollHeight;
      element.style.height = `${Math.max(20, Math.min(height, maximum))}px`;
      element.style.overflowY = height > maximum + 1 ? "auto" : "hidden";
    };
    resize();
    let width = element.clientWidth;
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => {
      if (element.clientWidth !== width) { width = element.clientWidth; resize(); }
    });
    observer?.observe(element);
    window.addEventListener("resize", resize);
    document.fonts?.addEventListener("loadingdone", resize);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", resize);
      document.fonts?.removeEventListener("loadingdone", resize);
    };
  }, [chat.id, value, mode]);

  function selectSlashCommand(entry: CommandEntry) {
    setSlashForced(false);
    setModeMenuOpen(false);
    if (onRunCommand && !entry.takesArgs) {
      chat.edit("");
      void onRunCommand(entry, "");
      input.current?.focus();
      return;
    }
    if (entry.id === "mode:plan" || entry.id === "mode:goal" || entry.id === "mode:default") {
      chat.edit("");
      void onRunCommand?.(entry, "");
      input.current?.focus();
      return;
    }
    chat.edit(`${entry.cmd} `);
    input.current?.focus();
  }

  function submit() {
    if (disabled || composing.current || !chat.draft.trim()) return;
    const parsed = onRunCommand ? parseSlashInput(chat.draft, commands) : null;
    if (parsed) {
      setSlashForced(false);
      void Promise.resolve(onRunCommand!(parsed.command, parsed.args)).then(handled => {
        if (handled !== false) chat.edit("");
      });
      return;
    }
    if (!chat.session && onStart) onStart();
    else void chat.submit();
  }

  const placeholder = waiting
    ? "补充下一条消息…"
    : mode === "plan"
      ? "Plan 只读模式：输入需求或敲 / 调用命令…"
      : mode === "goal"
        ? "Goal 模式：输入目标与验收标准…"
        : "给 Krim 一个任务，或输入 / 查看命令…";

  let lastGroup = "";
  return (
    <div className="chat-composer-wrap" ref={wrapRef}>
      {overlay}

      {slashOpen && (
        <div className="composer-slash-popover" role="listbox" aria-label="快捷命令">
          {filteredCommands.length === 0 && <div className="composer-slash-empty">无匹配项</div>}
          {filteredCommands.map((entry, idx) => {
            const showGroup = entry.group !== lastGroup;
            lastGroup = entry.group;
            return (
              <div key={entry.id}>
                {showGroup && <div className="composer-slash-group">{entry.group}</div>}
                <button
                  type="button"
                  role="option"
                  aria-selected={idx === activeSlashIndex}
                  className={`composer-slash-item${idx === activeSlashIndex ? " is-selected" : ""}`}
                  onMouseEnter={() => setSlashIndex(idx)}
                  onMouseDown={event => {
                    event.preventDefault();
                    selectSlashCommand(entry);
                  }}
                >
                  <span className="composer-slash-cmd">{entry.cmd}</span>
                  <span className="composer-slash-label">{entry.label}</span>
                  {entry.shortcut && <span className="composer-slash-tag">{entry.shortcut}</span>}
                </button>
              </div>
            );
          })}
        </div>
      )}

      {modeMenuOpen && onModeChange && (
        <div className="composer-mode-menu" role="menu" aria-label="切换模式">
          {(["default", "plan", "goal"] as const).map(item => (
            <button
              key={item}
              type="button"
              role="menuitemradio"
              aria-checked={mode === item}
              className={`composer-mode-opt${mode === item ? " is-current" : ""}`}
              onClick={() => {
                setModeMenuOpen(false);
                onModeChange(item);
                input.current?.focus();
              }}
            >
              <span className="composer-mode-dot" data-mode={item} aria-hidden="true" />
              <span>{MODE_LABELS[item]}</span>
            </button>
          ))}
        </div>
      )}

      <form
        className="chat-composer has-inline-controls"
        onSubmit={event => {
          event.preventDefault();
          submit();
        }}
      >
        <Label htmlFor="chat-prompt" className="sr-only">{c.message}</Label>
        <button
          type="button"
          className={`composer-slash-btn${slashOpen ? " is-active" : ""}`}
          aria-label="命令列表"
          aria-expanded={slashOpen}
          title="命令列表 (/)"
          disabled={disabled}
          onClick={() => {
            setModeMenuOpen(false);
            setSlashForced(prev => !prev);
            input.current?.focus();
          }}
        >
          /
        </button>

        {mode !== "default" && (
          <span className="composer-mode-pill" data-mode={mode}>
            <button
              type="button"
              className="composer-mode-switch"
              disabled={modeChanging || !onModeChange}
              aria-label={`当前模式：${MODE_LABELS[mode]}，点击切换`}
              title="切换模式 (Shift+Tab)"
              onClick={() => {
                setSlashForced(false);
                setModeMenuOpen(prev => !prev);
              }}
            >
              <span className="composer-mode-dot" data-mode={mode} aria-hidden="true" />
              <span>{MODE_LABELS[mode]}</span>
            </button>
            {onModeChange && (
              <button
                type="button"
                className="composer-mode-close"
                disabled={modeChanging}
                aria-label={`退出 ${MODE_LABELS[mode]} 模式`}
                title="退出当前模式"
                onClick={() => {
                  setModeMenuOpen(false);
                  onModeChange("default");
                }}
              >
                ×
              </button>
            )}
          </span>
        )}

        <Textarea
          id="chat-prompt"
          ref={input}
          placeholder={placeholder}
          rows={1}
          value={value}
          onChange={event => {
            const next = event.target.value;
            if (!next.startsWith("/")) setSlashForced(false);
            chat.edit(next);
          }}
          disabled={disabled}
          autoComplete="off"
          onCompositionStart={() => { composing.current = true; }}
          onCompositionEnd={() => { composing.current = false; }}
          onKeyDown={event => {
            if (event.nativeEvent.isComposing || composing.current || event.nativeEvent.keyCode === 229) return;
            if (event.shiftKey && event.key === "Tab" && onModeChange && !disabled) {
              event.preventDefault();
              const order: ComposerMode[] = ["default", "plan", "goal"];
              onModeChange(order[(order.indexOf(mode) + 1) % order.length]!);
              return;
            }
            if (slashOpen) {
              if (event.key === "ArrowDown" && filteredCommands.length) {
                event.preventDefault();
                setSlashIndex(prev => (prev + 1) % filteredCommands.length);
                return;
              }
              if (event.key === "ArrowUp" && filteredCommands.length) {
                event.preventDefault();
                setSlashIndex(prev => (prev - 1 + filteredCommands.length) % filteredCommands.length);
                return;
              }
              if (event.key === "Tab" && activeSlashIndex >= 0 && filteredCommands[activeSlashIndex]) {
                event.preventDefault();
                chat.edit(`${filteredCommands[activeSlashIndex]!.cmd} `);
                setSlashForced(false);
                return;
              }
              if (event.key === "Enter" && !event.shiftKey && activeSlashIndex >= 0 && filteredCommands[activeSlashIndex]) {
                event.preventDefault();
                selectSlashCommand(filteredCommands[activeSlashIndex]!);
                return;
              }
              if (event.key === "Escape") {
                event.preventDefault();
                setSlashForced(false);
                if (typedSlashQuery !== null) chat.edit("");
                return;
              }
            }
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              submit();
            }
          }}
        />
        <div className="chat-compose-actions">
          {running
            ? (
              <Button
                id="chat-stop"
                className="chat-send"
                type="button"
                variant="ghost"
                aria-label="停止"
                title="停止"
                disabled={!chat.canWrite || chat.controlling}
                onClick={() => { if (chat.currentTurn) void chat.control(chat.currentTurn, "cancel"); }}
              >
                <Square aria-hidden="true" />
              </Button>
            )
            : (
              <Button
                className="chat-send"
                type="submit"
                variant="ghost"
                aria-label={action}
                title={action}
                disabled={disabled || !chat.draft.trim()}
              >
                <CornerDownLeft aria-hidden="true" />
                <span className="sr-only">{action}</span>
              </Button>
            )}
        </div>
      </form>
    </div>
  );
}
