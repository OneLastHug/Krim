import { MessageSquare, Users } from "lucide-react";
import { useState } from "react";
import { Button } from "../../components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "../../components/ui/dialog";
import { Input } from "../../components/ui/input";
import type { Conversation } from "./contracts";
import "./collaboration.css";

export function Rooms({ rooms, error, selected, onSelect }: {
  rooms: Conversation[] | null; error: string; selected: string; onSelect: (id: string) => void;
}) {
  return <section className="collaboration-room-list" aria-label="协作会话">
    {error && <p className="session-sidebar-notice" role="status">{error}</p>}
    {!error && !rooms && <p className="session-sidebar-notice" role="status">正在读取会话…</p>}
    {rooms?.length === 0 && <p className="session-sidebar-notice">暂无协作会话</p>}
    {(["group", "direct"] as const).map(kind => {
      const entries = rooms?.filter(room => room.kind === kind);
      return entries?.length ? <div key={kind}><span className="workspace-label">{kind === "group" ? "群聊" : "私聊"}</span>{entries.map(room =>
        <Button key={room.id} type="button" className="sidebar-code-action" variant="ghost" title={room.title} aria-current={selected === room.id ? "page" : undefined} onClick={() => onSelect(room.id)}>
          {kind === "group" ? <Users aria-hidden="true"/> : <MessageSquare aria-hidden="true"/>}<span>{room.title}</span>
        </Button>)}</div> : null;
    })}
  </section>;
}

export function RoomSearch({ rooms, onClose, onSelect }: { rooms: Conversation[] | null; onClose: () => void; onSelect: (id: string) => void }) {
  const [query, setQuery] = useState("");
  const results = rooms?.filter(room => room.title.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()));
  return <Dialog open onOpenChange={open => { if (!open) onClose(); }}>
    <DialogContent className="session-search-dialog collaboration-dialog" aria-describedby={undefined}>
      <DialogHeader><DialogTitle>搜索协作会话</DialogTitle></DialogHeader>
      <div className="collaboration-scroll collaboration-fields"><Input aria-label="按名称查找协作会话" value={query} onChange={event => setQuery(event.target.value)} />
        <div className="session-search-results">{results?.map(room => <Button key={room.id} variant="ghost" onClick={() => { onSelect(room.id); onClose(); }}>{room.title}</Button>)}{results?.length === 0 && <p>没有匹配的协作会话</p>}</div>
      </div>
    </DialogContent>
  </Dialog>;
}
