"use client";

import { useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import { Loader2 } from "lucide-react";
import { StateView } from "@/components/common/StateView";
import { ConversationPane } from "@/components/conversation/ConversationPane";
import { SessionLifecycleStatus } from "@/components/conversation/Composer";
import { useSessionEvents } from "@/hooks/useSessionEvents";
import { useShellSlots } from "@/hooks/useShellSlots";
import { useSessionPresence } from "@/hooks/useSessionPresence";
import { applyPresence } from "@/hooks/useSessionList";
import { useEventStreamContext } from "@/providers/EventStreamProvider";
import { api, ApiError } from "@/lib/api";
import { AgentEvent, Session } from "@/types/events";

// SessionStatus and SessionLifecycleStatus share the same vocabulary
// (both mirror the backend's weebot.domain.models.session.SessionStatus).
function toLifecycleStatus(status: Session["status"]): SessionLifecycleStatus {
  return status;
}

export default function SessionPage() {
  const params = useParams();
  const router = useRouter();
  const sessionId = params.id as string;
  const [loadedSession, setLoadedSession] = useState<Session | null>(null);
  const [initialEvents, setInitialEvents] = useState<AgentEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [eventsError, setEventsError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const { isConnected } = useSessionEvents(sessionId);
  const presence = useSessionPresence();
  const { streamEpoch } = useEventStreamContext();
  // Applied at read time, so a status change that arrives before the REST
  // load finishes still shows once the session is in.
  const session = loadedSession && applyPresence(loadedSession, presence.get(sessionId));
  const failureReason =
    typeof session?.context?.extra?.failure_reason === "string"
      ? session.context.extra.failure_reason
      : undefined;

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setLoadError(null);
      setEventsError(null);
      try {
        const data = await api.sessions.get(sessionId);
        if (cancelled) return;
        setLoadedSession(data);
      } catch (e) {
        if (!cancelled) {
          setLoadedSession(null);
          setLoadError(e instanceof Error ? e.message : "Unable to load this session.");
          setLoading(false);
        }
        return;
      }

      try {
        const events = await api.sessions.events(sessionId);
        if (!cancelled) setInitialEvents(events);
      } catch (e) {
        // The session stays usable (live events can still reconnect), but an empty history
        // must not pass for the real one: say so and offer a retry.
        if (!cancelled) setEventsError(e instanceof Error ? e.message : "The history request failed.");
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    load();
    return () => {
      cancelled = true;
    };
  }, [sessionId, reloadKey]);

  // streamEpoch changes when the presence socket reconnects: the status loaded before the
  // backend restarted is stale, so refetch it then. In place: the spinner would unmount the
  // conversation and lose its optimistic rows, failed sends and scroll. The pane recovers
  // missed events by itself when its own stream reconnects.
  const lastEpoch = useRef(streamEpoch);
  useEffect(() => {
    if (streamEpoch === lastEpoch.current) return;
    lastEpoch.current = streamEpoch;
    let cancelled = false;
    api.sessions
      .get(sessionId)
      .then((data) => {
        if (cancelled) return;
        // An answer older than the row already shown (a slow refresh behind a Retry) is dropped.
        setLoadedSession((prev) =>
          prev && Date.parse(prev.updated_at) > Date.parse(data.updated_at) ? prev : data
        );
      })
      .catch((e) => {
        if (cancelled) return;
        if (e instanceof ApiError && e.status === 404) {
          // Deleted while the backend was away: the same error view a fresh load shows.
          setLoadedSession(null);
          setLoadError(e.message);
          return;
        }
        console.warn("[Session] could not refresh the status after a reconnect", e);
      });
    return () => {
      cancelled = true;
    };
  }, [streamEpoch, sessionId]);

  useShellSlots({
    title: loading ? "Loading session…" : session ? session.title || "New session" : "Session not found",
    isConnected,
    dockSessionId: session ? sessionId : null,
  });

  if (loading) {
    return (
      <div role="status" className="flex flex-1 items-center justify-center">
        <Loader2 className="h-6 w-6 animate-spin text-muted-foreground motion-reduce:animate-none" aria-hidden="true" />
        <span className="sr-only">Loading session…</span>
      </div>
    );
  }

  if (!session) {
    return (
      <StateView
        state={{
          status: "error",
          message: loadError || "The session may have been deleted or is no longer available.",
        }}
        errorTitle="Couldn't open this session"
        onRetry={() => setReloadKey((key) => key + 1)}
      >
        {() => null}
      </StateView>
    );
  }

  const pane = (
    <ConversationPane
      key={sessionId}
      sessionId={sessionId}
      status={toLifecycleStatus(session.status)}
      allowedActions={session.allowed_actions}
      initialEvents={initialEvents}
      failureReason={failureReason}
      onSessionCreated={(id) => router.push(`/sessions/${id}`)}
    />
  );

  // The same StateView either way, so the pane keeps its place (no remount) when a banner shows.
  return (
    <StateView
      state={
        eventsError
          ? { status: "error", message: eventsError, data: pane }
          : { status: "ready", data: pane }
      }
      errorTitle="Couldn't load this session's history"
      onRetry={() => setReloadKey((key) => key + 1)}
    >
      {(content) => content}
    </StateView>
  );
}
