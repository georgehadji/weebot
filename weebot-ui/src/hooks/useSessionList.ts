"use client";

/**
 * useSessionList — session rail data, WS-driven instead of polled.
 *
 * Replaces the old sessions page's `setInterval(loadSessions, 5000)`.
 * One REST fetch seeds the list; every status change after that arrives
 * via SessionPresenceEvent over the always-on global connection (T1.6),
 * patched into the same array in place.
 */

import { useEffect, useMemo, useRef } from "react";
import { api } from "@/lib/api";
import { useRemote } from "./useRemote";
import { useSessionPresence } from "./useSessionPresence";
import { useEventStreamContext } from "@/providers/EventStreamProvider";
import { Session, SessionPresenceEvent } from "@/types/events";
import { Remote, remoteData } from "@/types/remote";

const STATUSES = new Set<string>([
  "pending",
  "running",
  "waiting",
  "completed",
  "failed",
  "cancelled",
]);

/**
 * A frame older than the loaded row describes a status the row has already moved past (a
 * refetched FAILED after a restart must not sit behind a stale "running"). Frames are sent
 * right after the save, so the frame for the row's own status is never older. A time that
 * cannot be compared is not stale.
 */
function isStale(update: SessionPresenceEvent, session: Session): boolean {
  return Date.parse(update.timestamp) < Date.parse(session.updated_at);
}

export function applyPresence(session: Session, update?: SessionPresenceEvent): Session {
  if (!update || isStale(update, session)) return session;
  // "deleted" (or a status this UI does not know) is not a session status: keep the loaded one.
  const status = STATUSES.has(update.status) ? (update.status as Session["status"]) : session.status;
  const title = update.title || session.title;
  if (session.status === status && session.title === title) return session;
  // The loaded list belongs to the old status: take the frame's, or none (never a stale one).
  const allowed_actions = status === session.status ? session.allowed_actions : update.allowed_actions;
  return { ...session, status, title, allowed_actions };
}

const SETTLED = new Set(["waiting", "completed", "failed", "cancelled"]);

const loadSessions = () => api.sessions.list({ limit: "100" }).then((data) => data.sessions);

export function useSessionList() {
  const { state, reload } = useRemote(loadSessions);
  const presence = useSessionPresence();
  const { streamEpoch } = useEventStreamContext();
  const sessions = remoteData(state);

  // Presence is not replayed to a reconnecting socket. After the backend restarts,
  // the seed loaded while it was down (or before the last status change) is stale,
  // so one refetch per presence connection keeps the rail truthful.
  const lastEpoch = useRef(streamEpoch);
  useEffect(() => {
    if (streamEpoch === lastEpoch.current) return;
    lastEpoch.current = streamEpoch;
    reload();
  }, [streamEpoch, reload]);

  // Presence deltas are applied at read time rather than copied into
  // `sessions`, so an update that lands before the REST seed isn't lost.
  // A "deleted" frame (the delete route sends one, D10) removes the row.
  const liveSessions = useMemo(
    () =>
      sessions && presence.size > 0
        ? sessions
            .filter((s) => presence.get(s.id)?.status !== "deleted")
            .map((s) => applyPresence(s, presence.get(s.id)))
        : sessions,
    [sessions, presence]
  );

  // Presence only patches sessions already in the list, so a session created after the seed
  // never showed in the rail until a reload. An id the list lacks triggers one reload.
  const asked = useRef(new Set<string>());
  useEffect(() => {
    if (!sessions) return;
    const known = new Set(sessions.map((s) => s.id));
    for (const [id, update] of presence) {
      if (update.status === "deleted") continue;
      if (!known.has(id) && !asked.current.has(id)) {
        asked.current.add(id);
        reload();
        return;
      }
    }
  }, [sessions, presence, reload]);

  // Models come from the event store, not presence: when a run settles, refetch once so the
  // rail shows the models it used.
  const settled = useRef(new Set<string>());
  useEffect(() => {
    if (!sessions) return;
    for (const s of sessions) {
      const frame = presence.get(s.id);
      const status = frame?.status;
      // A frame the row has outrun is ignored by applyPresence; it is no reason to reload.
      if (!frame || !status || isStale(frame, s) || !SETTLED.has(status) || status === s.status) {
        continue;
      }
      const key = `${s.id}:${status}`;
      if (settled.current.has(key)) continue;
      settled.current.add(key);
      reload();
      return;
    }
  }, [sessions, presence, reload]);

  const live = useMemo<Remote<Session[]>>(() => {
    if (state.status === "ready") return { status: "ready", data: liveSessions ?? state.data };
    if (state.status === "error") return { ...state, data: liveSessions };
    return state;
  }, [state, liveSessions]);

  return { state: live, sessions: liveSessions ?? [], reload };
}
