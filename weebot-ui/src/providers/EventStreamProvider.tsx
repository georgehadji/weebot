"use client";

/**
 * EventStreamProvider — Facade over the live event transport.
 *
 * Backend reality (see mission_center_ui_implementation_plan.md T0.4):
 * a session's AgentEvents are routed ONLY to /ws/sessions/{id} — never to
 * the global /ws socket (session isolation, verified by
 * test_event_broadcaster_wiring.py). So "one shared connection" here means
 * "one WebSocket per session_id, reused across every component watching
 * that session" (reference-counted), NOT "one socket for the whole app" —
 * that would require the backend to broadcast every session's traffic
 * globally, which the isolation guarantee deliberately rules out.
 *
 * SessionPresenceEvent is the one event type that IS global (no session_id
 * set — see its docstring), delivered over a single always-on connection
 * to /ws, independent of which session views are open.
 *
 * Strategy: WebSocket first; after repeated reconnect failures a session
 * connection falls back to polling /api/events/stream (SSE) and filters
 * client-side by session_id — that endpoint is a real, working, all-events
 * stream (unlike the old useEventSource.ts, which polled a REST endpoint
 * the backend never implemented). When that stream ends, the WebSocket is tried again at the
 * capped delay, for as long as anyone is listening; only a refused key ends the retries.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { AgentEvent, SessionPresenceEvent } from "@/types/events";
import { ENDPOINTS } from "@/lib/endpoints";
import { apiKey, backendUrl, wsUrl } from "@/lib/settings";
import { openSocket } from "@/lib/api";

type Listener = (event: AgentEvent) => void;
type ConnectionMode = "connecting" | "websocket" | "sse" | "closed";

interface SessionConnection {
  listeners: Set<Listener>;
  ws: WebSocket | null;
  sseController: AbortController | null;
  mode: ConnectionMode;
  reconnectAttempts: number;
  reconnectTimer: ReturnType<typeof setTimeout> | null;
  /** Called when the stream resumes after a gap (events may have been missed). */
  reconnectListeners: Set<() => void>;
}

interface EventStreamContextValue {
  /**
   * `onReconnect` fires when the stream resumes after it dropped (a WebSocket reopened after
   * a failure, or the SSE fallback took over): the socket replays nothing, so the caller
   * should refetch history to recover what it missed.
   */
  subscribeSession: (
    sessionId: string,
    listener: Listener,
    onReconnect?: () => void
  ) => () => void;
  subscribePresence: (listener: (event: SessionPresenceEvent) => void) => () => void;
  getSessionMode: (sessionId: string) => ConnectionMode;
  /** Increments on each reconnect of the always-on presence socket (not the first open). */
  streamEpoch: number;
}

const MAX_RECONNECT_ATTEMPTS = 5;
const BASE_RECONNECT_DELAY_MS = 1000;

const EventStreamContext = createContext<EventStreamContextValue | null>(null);

/** Avoid browser noise when React Strict Mode tears down a socket mid-handshake. */
function closeSocketAfterOpen(socket: WebSocket | null): void {
  if (!socket) return;
  if (socket.readyState === WebSocket.CONNECTING) {
    socket.onopen = () => socket.close();
    socket.onmessage = null;
    socket.onerror = null;
    socket.onclose = null;
    return;
  }
  if (socket.readyState === WebSocket.OPEN) socket.close();
}

const getWsToken = apiKey;

function getStreamUrls(): { ws: string; api: string } {
  const backend = backendUrl();
  return {
    ws: wsUrl() || ENDPOINTS.ws,
    api: backend ? `${backend}/api` : ENDPOINTS.api,
  };
}

export function EventStreamProvider({ children }: { children: React.ReactNode }) {
  const sessionConnections = useRef<Map<string, SessionConnection>>(new Map());
  const presenceListeners = useRef<Set<(event: SessionPresenceEvent) => void>>(new Set());
  const presenceWsRef = useRef<WebSocket | null>(null);
  const presenceReconnectRef = useRef(0);
  const presenceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const presenceOpened = useRef(false);
  const [streamEpoch, setStreamEpoch] = useState(0);
  const [, forceRender] = useState(0);

  // ── per-session connections ──────────────────────────────────────

  const closeSessionConnection = useCallback((sessionId: string, conn: SessionConnection) => {
    if (conn.reconnectTimer) clearTimeout(conn.reconnectTimer);
    closeSocketAfterOpen(conn.ws);
    conn.sseController?.abort();
    conn.ws = null;
    conn.sseController = null;
    conn.mode = "closed";
    sessionConnections.current.delete(sessionId);
  }, []);

  const startSessionSSE = useCallback((sessionId: string, conn: SessionConnection, retry: () => void) => {
    const controller = new AbortController();
    conn.sseController = controller;
    conn.mode = "sse";
    forceRender((n) => n + 1);

    (async () => {
      let refused = false;
      try {
        const token = getWsToken();
        const headers: Record<string, string> = {};
        if (token) headers["X-API-Key"] = token;
        const response = await fetch(`${getStreamUrls().api}/events/stream`, {
          headers,
          signal: controller.signal,
        });
        // A refused key will be refused again; anything else (a 503 from the proxy) may pass.
        refused = response.status === 401 || response.status === 403;
        if (!response.ok || !response.body) return; // `finally` settles the connection
        // The stream is live. The socket was down for the retries before this, so refetch
        // what it missed now: earlier, an event could fall between the snapshot and the connect.
        conn.reconnectListeners.forEach((l) => l());
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          // Frames end at a blank line, which the producer (sse_starlette) writes as
          // CRLF; bare LF is legal SSE too. Splitting on "\n\n" alone dropped every
          // frame the backend actually sends.
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop() ?? "";
          for (const frame of frames) {
            // A frame may carry several `data:` lines; the payload is their join.
            const data = frame
              .split(/\r?\n/)
              .filter((line) => line.startsWith("data:"))
              .map((line) => line.slice(5).replace(/^ /, ""))
              .join("\n");
            if (!data) continue;
            try {
              const event = JSON.parse(data) as AgentEvent;
              if (event.session_id === sessionId) {
                conn.listeners.forEach((l) => l(event));
              }
            } catch {
              // ignore malformed frame
            }
          }
        }
      } catch {
        // Aborted (teardown) or the stream died — settled in `finally`.
      } finally {
        // The stream is over. Leaving mode at "sse" kept the AppBar claiming "Live"
        // over a feed that delivered nothing, forever.
        if (!controller.signal.aborted) {
          conn.sseController = null;
          conn.mode = refused ? "closed" : "connecting";
          if (!refused) {
            conn.reconnectTimer = setTimeout(retry, BASE_RECONNECT_DELAY_MS * 2 ** (MAX_RECONNECT_ATTEMPTS - 1));
          }
          forceRender((n) => n + 1);
        }
      }
    })();
  }, []);

  const connectSessionWs = useCallback(
    (sessionId: string, conn: SessionConnection) => {
      // Reconnects call `open` rather than `connectSessionWs`, so the
      // callback never references itself before its declaration completes.
      function open() {
        conn.mode = "connecting";
        const token = getWsToken();
        const url = `${getStreamUrls().ws}/sessions/${sessionId}`;
        const ws = openSocket(url, token);
        conn.ws = ws;

        ws.onopen = () => {
          // Attempts are only non-zero after a close, so this open follows a gap.
          const resumed = conn.reconnectAttempts > 0;
          conn.reconnectAttempts = 0;
          conn.mode = "websocket";
          forceRender((n) => n + 1);
          if (resumed) conn.reconnectListeners.forEach((l) => l());
        };

        ws.onmessage = (evt) => {
          try {
            const event = JSON.parse(evt.data) as AgentEvent;
            conn.listeners.forEach((l) => l(event));
          } catch {
            // ignore malformed frame
          }
        };

        ws.onclose = () => {
          if (conn.listeners.size === 0) return; // intentionally torn down
          // Not "websocket" while the socket is down: the AppBar read that as "Live".
          conn.mode = "connecting";
          forceRender((n) => n + 1);
          if (conn.reconnectAttempts < MAX_RECONNECT_ATTEMPTS) {
            conn.reconnectAttempts += 1;
            const delay = BASE_RECONNECT_DELAY_MS * 2 ** (conn.reconnectAttempts - 1);
            conn.reconnectTimer = setTimeout(open, delay);
          } else {
            startSessionSSE(sessionId, conn, open);
          }
        };

        ws.onerror = () => {
          // onclose fires next and drives reconnect/fallback — nothing to do here.
        };
      }

      open();
    },
    [startSessionSSE]
  );

  const subscribeSession = useCallback(
    (sessionId: string, listener: Listener, onReconnect?: () => void) => {
      let conn = sessionConnections.current.get(sessionId);
      if (!conn) {
        conn = {
          listeners: new Set(),
          ws: null,
          sseController: null,
          mode: "connecting",
          reconnectAttempts: 0,
          reconnectTimer: null,
          reconnectListeners: new Set(),
        };
        sessionConnections.current.set(sessionId, conn);
        connectSessionWs(sessionId, conn);
      }
      conn.listeners.add(listener);
      if (onReconnect) conn.reconnectListeners.add(onReconnect);

      return () => {
        const current = sessionConnections.current.get(sessionId);
        if (!current) return;
        current.listeners.delete(listener);
        if (onReconnect) current.reconnectListeners.delete(onReconnect);
        if (current.listeners.size === 0) {
          closeSessionConnection(sessionId, current);
        }
      };
    },
    [connectSessionWs, closeSessionConnection]
  );

  const getSessionMode = useCallback((sessionId: string): ConnectionMode => {
    return sessionConnections.current.get(sessionId)?.mode ?? "closed";
  }, []);

  // ── global presence connection ───────────────────────────────────

  const connectPresence = useCallback(() => {
    // Same shape as connectSessionWs: reconnects re-enter `open`.
    function open() {
      const token = getWsToken();
      const url = getStreamUrls().ws;
      const ws = openSocket(url, token);
      presenceWsRef.current = ws;

      ws.onopen = () => {
        presenceReconnectRef.current = 0;
        // A reconnect means the server may have restarted while this tab was open:
        // replaying presence is not guaranteed, so consumers refetch on the new epoch.
        // The first open follows the page's own REST load and does not need a second one.
        if (presenceOpened.current) setStreamEpoch((n) => n + 1);
        else presenceOpened.current = true;
      };
      ws.onmessage = (evt) => {
        try {
          const event = JSON.parse(evt.data) as AgentEvent;
          if (event.type === "session_presence") {
            presenceListeners.current.forEach((l) => l(event as SessionPresenceEvent));
          }
        } catch {
          // ignore malformed frame
        }
      };
      ws.onclose = () => {
        // A replaced socket's late close must not reconnect: that opened a second socket.
        if (presenceWsRef.current !== ws || presenceListeners.current.size === 0) return;
        // Keep retrying at the capped delay: giving up after 5 left the rail stale for good.
        const attempt = Math.min(presenceReconnectRef.current, MAX_RECONNECT_ATTEMPTS - 1);
        presenceReconnectRef.current += 1;
        presenceTimerRef.current = setTimeout(open, BASE_RECONNECT_DELAY_MS * 2 ** attempt);
      };
    }

    open();
  }, []);

  const subscribePresence = useCallback(
    (listener: (event: SessionPresenceEvent) => void) => {
      if (presenceListeners.current.size === 0 && !presenceWsRef.current) {
        connectPresence();
      }
      presenceListeners.current.add(listener);
      return () => {
        presenceListeners.current.delete(listener);
        if (presenceListeners.current.size === 0) {
          if (presenceTimerRef.current) clearTimeout(presenceTimerRef.current);
          closeSocketAfterOpen(presenceWsRef.current);
          presenceWsRef.current = null;
        }
      };
    },
    [connectPresence]
  );

  useEffect(() => {
    const connections = sessionConnections.current;
    const presence = presenceListeners.current;
    return () => {
      connections.forEach((conn, id) => {
        // Clear first: the close event would otherwise see a non-empty listener set
        // and schedule a reconnect for a provider that no longer exists.
        conn.listeners.clear();
        closeSessionConnection(id, conn);
      });
      presence.clear();
      if (presenceTimerRef.current) clearTimeout(presenceTimerRef.current);
      closeSocketAfterOpen(presenceWsRef.current);
      presenceWsRef.current = null;
    };
  }, [closeSessionConnection]);

  const value = useMemo<EventStreamContextValue>(
    () => ({ subscribeSession, subscribePresence, getSessionMode, streamEpoch }),
    [subscribeSession, subscribePresence, getSessionMode, streamEpoch]
  );

  return <EventStreamContext.Provider value={value}>{children}</EventStreamContext.Provider>;
}

export function useEventStreamContext(): EventStreamContextValue {
  const ctx = useContext(EventStreamContext);
  if (!ctx) throw new Error("useEventStreamContext must be used within EventStreamProvider");
  return ctx;
}
