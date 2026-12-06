import { Search } from "lucide-react";
import { useState } from "react";
import { Button } from "../../components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "../../components/ui/dialog";
import { formatMessageTime, platformMeta, type Conversation } from "./contracts";
import { ParticipantAvatar } from "./ParticipantAvatar";
import "./collaboration.css";

export function Rooms({
  rooms,
  error,
  selected,
  onSelect,
}: {
  rooms: Conversation[] | null;
  error: string;
  selected: string;
  onSelect: (id: string) => void;
}) {
  return (
    <section className="collaboration-room-list" aria-label="协作会话">
      {error && <p className="session-sidebar-notice" role="status">{error}</p>}
      {!error && !rooms && <p className="session-sidebar-notice" role="status">正在读取会话…</p>}
      {rooms?.length === 0 && <p className="session-sidebar-notice">暂无协作会话</p>}
      {(["group", "direct"] as const).map(kind => {
        const entries = rooms?.filter(room => room.kind === kind);
        if (!entries?.length) return null;
        return (
          <div key={kind} className="collab-room-section">
            <div className="collab-room-section-head">
              <span>{kind === "group" ? "群聊" : "私聊"}</span>
              <span className="collab-room-section-count">{entries.length}</span>
            </div>
            {entries.map(room => {
              const platform = room.channel_provider ? platformMeta(room.channel_provider) : null;
              const time = formatMessageTime(room.last_message_at);
              const preview = room.last_message_preview
                || (room.project_id ? `项目 · ${room.project_id}` : kind === "group" ? "多 Agent 协作群" : "1 对 1 私聊");
              return (
                <Button
                  key={room.id}
                  type="button"
                  className="collab-room-item"
                  variant="ghost"
                  title={room.title}
                  aria-current={selected === room.id ? "page" : undefined}
                  onClick={() => onSelect(room.id)}
                >
                  <ParticipantAvatar
                    id={room.id}
                    name={room.title}
                    kind={kind}
                    size="sm"
                    platform={room.channel_provider}
                  />
                  <span className="collab-room-item-body">
                    <span className="collab-room-item-top">
                      <span className="collab-room-item-title">{room.title}</span>
                      {platform && (
                        <span
                          className="collab-room-channel-tag"
                          style={{ background: platform.color }}
                          title={`已接入 ${platform.label}`}
                        >
                          {platform.short}
                        </span>
                      )}
                      {time && <span className="collab-room-item-time">{time}</span>}
                    </span>
                    <span className="collab-room-item-sub">
                      <span className="collab-room-item-preview">{preview}</span>
                      {room.unread_count && room.unread_count > 0 ? (
                        <span className="collab-room-unread" aria-label={`${room.unread_count} 条未读`}>
                          {room.unread_count > 99 ? "99+" : room.unread_count}
                        </span>
                      ) : null}
                    </span>
                  </span>
                </Button>
              );
            })}
          </div>
        );
      })}
    </section>
  );
}

export function RoomSearch({
  rooms,
  onClose,
  onSelect,
}: {
  rooms: Conversation[] | null;
  onClose: () => void;
  onSelect: (id: string) => void;
}) {
  const [query, setQuery] = useState("");
  const [highlight, setHighlight] = useState(0);
  const trimmed = query.trim().toLocaleLowerCase();
  const results = rooms?.filter(room =>
    room.title.toLocaleLowerCase().includes(trimmed)
    || (room.last_message_preview ?? "").toLocaleLowerCase().includes(trimmed)
  ) ?? [];
  const safeIndex = results.length ? Math.min(highlight, results.length - 1) : 0;

  return (
    <Dialog open onOpenChange={open => { if (!open) onClose(); }}>
      <DialogContent className="collab-search-dialog" aria-describedby={undefined}>
        <DialogTitle className="sr-only">搜索协作会话</DialogTitle>
        <div className="collab-search-dialog-top">
          <Search aria-hidden="true" />
          <input
            autoFocus
            aria-label="按名称查找协作会话"
            placeholder="搜索群聊、私聊或最近消息…"
            value={query}
            onChange={event => {
              setQuery(event.target.value);
              setHighlight(0);
            }}
            onKeyDown={event => {
              if (event.nativeEvent.isComposing) return;
              if (event.key === "ArrowDown") {
                event.preventDefault();
                setHighlight(value => Math.min(value + 1, Math.max(0, results.length - 1)));
              } else if (event.key === "ArrowUp") {
                event.preventDefault();
                setHighlight(value => Math.max(0, value - 1));
              } else if (event.key === "Enter" && results[safeIndex]) {
                event.preventDefault();
                onSelect(results[safeIndex]!.id);
                onClose();
              }
            }}
          />
        </div>
        <div className="collab-search-dialog-results">
          {results.map((room, index) => {
            const platform = room.channel_provider ? platformMeta(room.channel_provider) : null;
            return (
              <Button
                key={room.id}
                variant="ghost"
                className={`collab-search-result-btn${index === safeIndex ? " is-highlighted" : ""}`}
                onMouseEnter={() => setHighlight(index)}
                onClick={() => {
                  onSelect(room.id);
                  onClose();
                }}
              >
                <ParticipantAvatar id={room.id} name={room.title} kind={room.kind} size="sm" />
                <span className="collab-room-item-body">
                  <span className="collab-room-item-top">
                    <span className="collab-room-item-title">{room.title}</span>
                    {platform && (
                      <span className="collab-room-channel-tag" style={{ background: platform.color }}>
                        {platform.label}
                      </span>
                    )}
                    <span className="collab-badge is-plain">{room.kind === "group" ? "群聊" : "私聊"}</span>
                  </span>
                  {room.last_message_preview && (
                    <span className="collab-room-item-sub">
                      <span className="collab-room-item-preview">{room.last_message_preview}</span>
                    </span>
                  )}
                </span>
              </Button>
            );
          })}
          {results.length === 0 && (
            <div className="collab-empty-box">
              <Search aria-hidden="true" />
              <span>没有匹配的协作会话</span>
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
