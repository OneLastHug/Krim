import { useEffect, useRef, useState } from "react";
import { RequestError, request } from "../../api";
import { chatReason } from "../../lib/copy";
import {
  participantProfileKey,
  roomPath,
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
const interval = 2500;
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
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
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
        const rooms = rawRooms.map(room => {
          const summary = summaryMap.get(room.id);
          if (!summary) return room;
          return {
            ...room,
            member_count: room.member_count ?? summary.member_count,
            last_message_preview: room.last_message_preview ?? summary.last_message_preview ?? null,
            last_message_at: room.last_message_at ?? summary.last_message_at ?? null,
            channel_provider: room.channel_provider ?? summary.channel_provider ?? null,
          };
        });
        setState({ workspace, apiKey, rooms, error: "" });
      } catch (error) {
        if (ctrl.signal.aborted) return;
        setState({ workspace, apiKey, rooms: null, error: error instanceof RequestError && error.status === 404 ? "此工作区未启用协作。" : chatReason(error) });
      } finally {
        if (!ctrl.signal.aborted) timer = setTimeout(() => { void read(); }, 12000);
      }
    }
    void read();
    return () => { ctrl.abort(); clearTimeout(timer); };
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

export function useRoom(apiKey: string, workspace: string, roomId: string, refresh: number) {
  const [thread, setThread] = useState<Thread | null>(null);
  const [error, setError] = useState("");
  const data = useRef<Thread | null>(null);
  const eventCursor = useRef(0);
  useEffect(() => {
    const ctrl = new AbortController();
    const base = roomPath(workspace, roomId);
    const read = (suffix = "") => request(base + suffix, apiKey, undefined, ctrl.signal);
    let timer: ReturnType<typeof setTimeout>;
    let force = true;
    async function sync() {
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
          pages<Message>(after => read(`/messages?limit=${limit}&after_seq=${after}&through_seq=${room.message_seq}`), item => String(item.seq), ctrl.signal, String(afterMessage)),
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
        // Events can arrive during fan-out. Advance only through the room snapshot we applied.
        eventCursor.current = room.event_seq;
        force = false;
        setThread(value); setError("");
      } catch (error) {
        if (ctrl.signal.aborted) return;
        if (accessLost(error)) { data.current = null; setThread(null); eventCursor.current = 0; }
        setError(chatReason(error));
      } finally {
        if (!ctrl.signal.aborted) timer = setTimeout(() => { void sync(); }, interval);
      }
    }
    void sync();
    return () => { ctrl.abort(); clearTimeout(timer); };
  }, [apiKey, workspace, roomId, refresh]);
  return { thread, error };
}
