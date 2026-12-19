import { useEffect, useRef, useState } from "react";
import { RequestError, request } from "../../api";
import { chatReason } from "../../lib/copy";
import {
  participantProfileKey,
  roomPath,
  sortRoomsByActivity,
  upsertMessages,
  workspacePath,
  type Conversation,
  type ConversationSummary,
  type Delivery,
  type Member,
  type Message,
  type ParticipantProfile,
  type Role,
} from "./contracts";

const limit = 100;
const ACTIVE_POLL_INTERVAL = 2500;
const IDLE_POLL_INTERVAL = 8000;
const READ_SEQ_STORAGE_PREFIX = "krim:collab:read-seq:";

const isHidden = () => typeof document !== "undefined" && document.visibilityState === "hidden";

function readLastSeenSeq(workspace: string, roomId: string): number {
  try {
    const raw = localStorage.getItem(`${READ_SEQ_STORAGE_PREFIX}${workspace}:${roomId}`);
    const parsed = raw ? Number(raw) : 0;
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : 0;
  } catch {
    return 0;
  }
}

export function markRoomRead(workspace: string, roomId: string, messageSeq: number): void {
  if (!workspace || !roomId || messageSeq < 0) return;
  try {
    const prev = readLastSeenSeq(workspace, roomId);
    if (messageSeq > prev) {
      localStorage.setItem(`${READ_SEQ_STORAGE_PREFIX}${workspace}:${roomId}`, String(messageSeq));
    }
  } catch {
    /* Storage may be unavailable in restricted contexts. */
  }
}

const list = <T>(raw: unknown): T[] => {
  if (!Array.isArray(raw)) throw new Error("Invalid collaboration page");
  return raw as T[];
};

export const accessLost = (error: unknown) => error instanceof RequestError && [401, 403, 404].includes(error.status);

export async function pages<T>(get: (cursor: string) => Promise<unknown>, key: (item: T) => string, signal?: AbortSignal, initial = ""): Promise<T[]> {
  const result: T[] = [];
  let cursor = initial;
  while (!signal?.aborted) {
    const page = list<T>(await get(cursor));
    result.push(...page);
    if (page.length < limit) return result;
    const next = key(page[page.length - 1]!);
    if (next === cursor) throw new Error("Invalid collaboration cursor");
    cursor = next;
  }
  throw new DOMException("Request aborted", "AbortError");
}

export function useRooms(apiKey: string, workspace: string, refresh: number) {
  const [state, setState] = useState<{ workspace: string; apiKey: string; rooms: Conversation[] | null; error: string } | null>(null);
  useEffect(() => {
    if (!workspace) { setState(null); return; }
    const ctrl = new AbortController();
    const base = workspacePath(workspace);
    let timer: ReturnType<typeof setTimeout> | undefined;
    let inFlight = false;

    async function read() {
      if (ctrl.signal.aborted || inFlight) return;
      if (isHidden()) {
        timer = setTimeout(() => { void read(); }, 12000);
        return;
      }
      inFlight = true;
      try {
        const [rawRooms, summariesRaw] = await Promise.all([
          pages<Conversation>(after => request(`${base}/conversations?limit=${limit}&after_id=${encodeURIComponent(after)}`, apiKey, undefined, ctrl.signal), room => room.id, ctrl.signal),
          request(`${base}/conversations/summaries?limit=${limit}`, apiKey, undefined, ctrl.signal).catch(() => null),
        ]);
        if (ctrl.signal.aborted) return;
        if (rawRooms.some(room => room.workspace_id !== workspace)) throw new Error("Invalid workspace");
        const summaryMap = new Map<string, ConversationSummary>();
        if (summariesRaw && typeof summariesRaw === "object" && Array.isArray((summariesRaw as { items?: unknown }).items)) {
          for (const item of (summariesRaw as { items: ConversationSummary[] }).items) {
            if (item && typeof item.conversation_id === "string") summaryMap.set(item.conversation_id, item);
          }
        }
        const rooms = sortRoomsByActivity(rawRooms.map(room => {
          const summary = summaryMap.get(room.id);
          const seen = readLastSeenSeq(workspace, room.id);
          const derivedUnread = seen > 0 && room.message_seq > seen ? room.message_seq - seen : 0;
          return {
            ...room,
            member_count: room.member_count ?? summary?.member_count,
            last_message_preview: room.last_message_preview ?? summary?.last_message_preview ?? null,
            last_message_at: room.last_message_at ?? summary?.last_message_at ?? null,
            channel_provider: room.channel_provider ?? summary?.channel_provider ?? null,
            unread_count: room.unread_count ?? (derivedUnread > 0 ? derivedUnread : null),
          };
        }));
        setState({ workspace, apiKey, rooms, error: "" });
      } catch (error) {
        if (ctrl.signal.aborted) return;
        const message = error instanceof RequestError && error.status === 404 ? "此工作区未启用协作。" : chatReason(error);
        // Keep last valid room list on transient network/5xx errors so <CollaborationThread> never unmounts (F-B2).
        setState(prev => {
          const keepRooms = !accessLost(error) && prev?.workspace === workspace && prev.apiKey === apiKey ? prev.rooms : null;
          return { workspace, apiKey, rooms: keepRooms, error: message };
        });
      } finally {
        inFlight = false;
        if (!ctrl.signal.aborted) timer = setTimeout(() => { void read(); }, 12000);
      }
    }
    const onVisible = () => {
      if (!isHidden() && !ctrl.signal.aborted) {
        if (timer) clearTimeout(timer);
        void read();
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisible);
    }
    void read();
    return () => {
      ctrl.abort();
      if (timer) clearTimeout(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisible);
      }
    };
  }, [apiKey, workspace, refresh]);
  return workspace && state?.workspace === workspace && state.apiKey === apiKey ? state : { rooms: null, error: "" };
}

type Thread = {
  room: Conversation;
  messages: Message[];
  deliveries: Delivery[];
  members: Member[];
  roles: Role[];
  profiles: Map<string, ParticipantProfile>;
};
type RoomEvent = { seq: number; kind: string; conversation_id: string };

export function useRoom(apiKey: string, workspace: string, roomId: string, refresh: number, topicId: string | null = null) {
  const [thread, setThread] = useState<Thread | null>(null);
  const [error, setError] = useState("");
  const data = useRef<Thread | null>(null);
  const eventCursor = useRef(0);
  const identity = useRef("");
  useEffect(() => {
    const nextIdentity = `${workspace}:${roomId}:${topicId ?? ""}`;
    if (identity.current !== nextIdentity) {
      identity.current = nextIdentity;
      data.current = null;
      eventCursor.current = 0;
      setThread(null);
      setError("");
    }
    const ctrl = new AbortController();
    const base = roomPath(workspace, roomId);
    const read = (suffix = "") => request(base + suffix, apiKey, undefined, ctrl.signal);
    let timer: ReturnType<typeof setTimeout> | undefined;
    let force = true;
    let syncing = false;
    let pendingSync = false;
    let sseConnected = false;

    function nextInterval(): number {
      if (sseConnected) return 15000;
      const activeDeliveries = data.current?.deliveries.some(
        d => ["queued", "running", "waiting_input", "waiting_child", "waiting_resource"].includes(d.status),
      );
      return activeDeliveries ? ACTIVE_POLL_INTERVAL : IDLE_POLL_INTERVAL;
    }

    function scheduleSync(delayMs?: number) {
      if (ctrl.signal.aborted) return;
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => { void sync(); }, delayMs ?? nextInterval());
    }

    async function sync() {
      if (ctrl.signal.aborted) return;
      if (isHidden() && data.current !== null && !force) {
        scheduleSync(IDLE_POLL_INTERVAL);
        return;
      }
      if (syncing) {
        pendingSync = true;
        return;
      }
      syncing = true;
      try {
        const room = await read() as Conversation;
        if (ctrl.signal.aborted) return;
        if (room.id !== roomId || room.workspace_id !== workspace) throw new Error("Invalid conversation");
        if (data.current?.room.visibility_revision !== room.visibility_revision) {
          data.current = null;
          setThread(null);
          eventCursor.current = 0;
        }
        const previous = data.current;
        if (previous && !force && room.event_seq === eventCursor.current && room.revision === previous.room.revision) { setError(""); return; }
        const events = await pages<RoomEvent>(after => read(`/events?limit=${limit}&after_seq=${after}`), item => String(item.seq), ctrl.signal, String(previous ? eventCursor.current : room.event_seq));
        if (events.some(event => event.conversation_id !== roomId)) throw new Error("Invalid conversation event");
        const reset = !previous || events.some(event => event.kind === "message.edited");
        const afterMessage = reset ? 0 : previous.messages.at(-1)?.seq ?? 0;
        const [messages, deliveries, members, roles, profilesRaw] = await Promise.all([
          pages<Message>(after => read(`/messages?limit=${limit}&after_seq=${after}&through_seq=${room.message_seq}${topicId ? `&topic_id=${encodeURIComponent(topicId)}` : ""}`), item => String(item.seq), ctrl.signal, String(afterMessage)),
          pages<Delivery>(after => read(`/deliveries?limit=${limit}&after_id=${encodeURIComponent(after)}`), item => item.id, ctrl.signal),
          read("/members").then(list<Member>),
          (!previous || force || room.revision !== previous.room.revision)
            ? pages<Role>(after => request(`${workspacePath(workspace)}/agents?limit=${limit}&after_id=${encodeURIComponent(after)}`, apiKey, undefined, ctrl.signal), item => item.configuration.agent.agent_id, ctrl.signal)
            : Promise.resolve(previous.roles),
          read("/profiles").catch(() => null),
        ]);
        if (ctrl.signal.aborted) return;
        const latest = await read() as Conversation;
        if (ctrl.signal.aborted) return;
        if (latest.visibility_revision !== room.visibility_revision) {
          data.current = null; setThread(null); eventCursor.current = 0; force = true;
          return;
        }
        const profiles = new Map<string, ParticipantProfile>(previous?.profiles ?? []);
        if (profilesRaw && typeof profilesRaw === "object" && Array.isArray((profilesRaw as { items?: unknown }).items)) {
          profiles.clear();
          for (const item of (profilesRaw as { items: ParticipantProfile[] }).items) {
            if (item?.participant?.kind && item.participant.id) {
              profiles.set(participantProfileKey(item.participant), item);
            }
          }
        }
        const value = { room, deliveries, members, roles, profiles, messages: upsertMessages(reset ? [] : previous.messages, messages) };
        data.current = value;
        eventCursor.current = room.event_seq;
        if (!isHidden()) markRoomRead(workspace, roomId, room.message_seq);
        force = false;
        setThread(value); setError("");
      } catch (error) {
        if (ctrl.signal.aborted) return;
        if (accessLost(error)) { data.current = null; setThread(null); eventCursor.current = 0; }
        setError(chatReason(error));
      } finally {
        syncing = false;
        if (pendingSync && !ctrl.signal.aborted) {
          pendingSync = false;
          void sync();
        } else {
          scheduleSync();
        }
      }
    }

    // Subscribe to Batch 2 SSE event stream for instant room updates; degrade silently to polling if unavailable.
    async function connectSse() {
      if (typeof fetch !== "function") return;
      while (!ctrl.signal.aborted) {
        if (isHidden()) {
          await new Promise<void>(resolve => {
            const onVis = () => {
              if (!isHidden() || ctrl.signal.aborted) {
                document.removeEventListener("visibilitychange", onVis);
                resolve();
              }
            };
            if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVis);
            else resolve();
            ctrl.signal.addEventListener("abort", () => {
              if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVis);
              resolve();
            }, { once: true });
          });
          if (ctrl.signal.aborted) return;
        }
        try {
          const headers: Record<string, string> = { Accept: "text/event-stream" };
          if (apiKey) headers.Authorization = `Bearer ${apiKey}`;
          const cursor = Math.max(0, eventCursor.current);
          const resp = await fetch(`${base}/events/stream?after_seq=${cursor}`, {
            method: "GET",
            headers,
            signal: ctrl.signal,
          });
          if (!resp.ok) {
            sseConnected = false;
            try { await resp.body?.cancel(); } catch { /* 连接已关闭 */ }
            if ([401, 403, 404, 405, 501].includes(resp.status)) return;
            break;
          }
          if (!resp.body || !resp.headers.get("content-type")?.toLowerCase().includes("text/event-stream")) {
            sseConnected = false;
            try { await resp.body?.cancel(); } catch { /* 连接已关闭 */ }
            break;
          }
          sseConnected = true;
          const reader = resp.body.getReader();
          const decoder = new TextDecoder();
          let buffer = "";
          while (!ctrl.signal.aborted) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const blocks = buffer.split("\n\n");
            buffer = blocks.pop() ?? "";
            let sawEvent = false;
            for (const block of blocks) {
              if (block.includes("\nevent:") || block.startsWith("event:")) {
                if (block.includes("event: error")) {
                  sseConnected = false;
                  return;
                }
                sawEvent = true;
              }
            }
            if (sawEvent && !ctrl.signal.aborted) {
              void sync();
            }
          }
        } catch {
          if (ctrl.signal.aborted) return;
        }
        sseConnected = false;
        await new Promise(resolve => setTimeout(resolve, 4000));
      }
    }

    const onVisible = () => {
      if (!isHidden() && !ctrl.signal.aborted) {
        if (data.current) markRoomRead(workspace, roomId, data.current.room.message_seq);
        if (timer) clearTimeout(timer);
        void sync();
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisible);
    }
    void sync().then(() => {
      if (!ctrl.signal.aborted) void connectSse();
    });
    return () => {
      ctrl.abort();
      if (timer) clearTimeout(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisible);
      }
    };
  }, [apiKey, workspace, roomId, refresh, topicId]);
  return { thread, error };
}
