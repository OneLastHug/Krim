import { useEffect, useMemo, useRef, useState } from "react";
import { Search, X } from "lucide-react";
import { filterCommands, type CommandEntry } from "../lib/commands";
import type { Session } from "../lib/session-contracts";
import "./command-palette.css";

type PaletteRow =
  | { kind: "command"; key: string; group: string; entry: CommandEntry }
  | { kind: "session"; key: string; group: string; session: Session };

export function CommandPalette({
  open,
  onClose,
  commands,
  sessions,
  onRunCommand,
  onSelectSession,
}: {
  open: boolean;
  onClose: () => void;
  commands: readonly CommandEntry[];
  sessions: readonly Session[];
  onRunCommand: (entry: CommandEntry) => void;
  onSelectSession: (session: Session) => void;
}) {
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setSelected(0);
    const timer = window.setTimeout(() => inputRef.current?.focus(), 10);
    return () => window.clearTimeout(timer);
  }, [open]);

  const rows = useMemo<PaletteRow[]>(() => {
    const matchedCommands: PaletteRow[] = filterCommands(commands, query).map(entry => ({
      kind: "command",
      key: entry.id,
      group: entry.group,
      entry,
    }));
    const trimmed = query.trim().toLowerCase();
    const matchedSessions: PaletteRow[] = sessions
      .filter(item => !item.deleted_at && (!trimmed || item.title.toLowerCase().includes(trimmed)))
      .slice(0, 8)
      .map(session => ({
        kind: "session",
        key: `session:${session.id}`,
        group: "会话",
        session,
      }));
    return [...matchedCommands, ...matchedSessions];
  }, [commands, sessions, query]);

  useEffect(() => {
    setSelected(0);
  }, [query]);

  if (!open) return null;

  const activeIndex = rows.length ? Math.min(selected, rows.length - 1) : -1;

  function trigger(row: PaletteRow) {
    onClose();
    if (row.kind === "command") onRunCommand(row.entry);
    else onSelectSession(row.session);
  }

  let lastGroup = "";
  return (
    <div
      className="krim-palette-backdrop"
      onClick={event => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="krim-command-palette"
        role="dialog"
        aria-modal="true"
        aria-label="命令面板"
        onKeyDown={event => {
          if (event.key === "Escape") {
            event.preventDefault();
            onClose();
          } else if (event.key === "ArrowDown" && rows.length) {
            event.preventDefault();
            setSelected(prev => (prev + 1) % rows.length);
          } else if (event.key === "ArrowUp" && rows.length) {
            event.preventDefault();
            setSelected(prev => (prev - 1 + rows.length) % rows.length);
          } else if (event.key === "Enter" && activeIndex >= 0 && rows[activeIndex]) {
            event.preventDefault();
            trigger(rows[activeIndex]!);
          }
        }}
      >
        <div className="krim-palette-input-row">
          <Search aria-hidden="true" />
          <input
            ref={inputRef}
            type="text"
            className="krim-palette-input"
            value={query}
            placeholder="搜索命令、模式、Skills 或会话…"
            autoComplete="off"
            onChange={event => setQuery(event.target.value)}
          />
          <button type="button" className="icon-button small" aria-label="关闭命令面板" onClick={onClose}>
            <X aria-hidden="true" />
          </button>
        </div>
        <div className="krim-palette-list" role="listbox" aria-label="命令结果">
          {rows.length === 0 && <div className="krim-palette-empty">无匹配项</div>}
          {rows.map((row, idx) => {
            const showGroup = row.group !== lastGroup;
            lastGroup = row.group;
            return (
              <div key={row.key}>
                {showGroup && <div className="krim-palette-group">{row.group}</div>}
                <button
                  type="button"
                  role="option"
                  aria-selected={idx === activeIndex}
                  className={`krim-palette-item${idx === activeIndex ? " is-selected" : ""}`}
                  onMouseEnter={() => setSelected(idx)}
                  onClick={() => trigger(row)}
                >
                  {row.kind === "command" ? (
                    <>
                      <span className="krim-palette-primary">{row.entry.cmd}</span>
                      <span className="krim-palette-secondary">{row.entry.label}</span>
                      {row.entry.shortcut && <span className="krim-palette-tag">{row.entry.shortcut}</span>}
                    </>
                  ) : (
                    <span className="krim-palette-primary is-session">{row.session.title}</span>
                  )}
                </button>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
