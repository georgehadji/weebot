"use client";

/**
 * ConversationPane — the timeline + composer for one session.
 *
 * The timeline sticks to the newest row only while the reader is at the bottom
 * (`useStickToBottom`); scrolled up, a "Jump to latest" pill counts what arrived. It is a
 * `role="log"` that is not itself announced — only coarse moments (a step done, a question,
 * an error) reach screen readers, through the AnnouncerProvider.
 *
 * User messages appear immediately with a delivery state; the server's echo settles them and a
 * failed send keeps its row with a Retry.
 */

import { useCallback, useEffect, useEffectEvent, useRef, useState } from "react";
import { ArrowDown, Loader2 } from "lucide-react";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Button } from "@/components/ui/button";
import { StateView } from "@/components/common/StateView";
import { StatusBadge } from "@/components/common/StatusBadge";
import { Composer, SessionLifecycleStatus } from "./Composer";
import { EventRenderer, isRendered } from "./EventRenderer";
import { GapMarkerRow } from "./GapMarkerRow";
import { RunControls } from "./RunControls";
import { useAsyncAction } from "@/hooks/useAsyncAction";
import { useIntlContext } from "@/hooks/useIntlContext";
import { useSessionEvents } from "@/hooks/useSessionEvents";
import { useStickToBottom } from "@/hooks/useStickToBottom";
import { announcementFor } from "@/lib/announce";
import { api } from "@/lib/api";
import { formatNumber } from "@/lib/format";
import {
  getDisplayItems,
  initialSessionViewState,
  markDelivery,
  mergeHistory,
  sessionReducer,
  SessionViewState,
} from "@/lib/session-reducer";
import { useAnnounce } from "@/providers/AnnouncerProvider";
import { Remote } from "@/types/remote";
import { AgentEvent, DeliveryState, MessageEvent, SessionAction } from "@/types/events";

const EXAMPLE_PROMPTS = [
  "Summarise the files in my Downloads folder",
  "Find and fix the failing test in this project",
  "Research the latest news on a topic and write me a brief",
];

interface ConversationPaneProps {
  sessionId: string | null;
  status: SessionLifecycleStatus;
  /** What the server allows the session to do now; Interrupt and Continue show only when listed. */
  allowedActions?: SessionAction[];
  initialEvents?: AgentEvent[];
  /** Why the run stopped; shown for a failed session so the next step is not a guess. */
  failureReason?: string;
  model?: string;
  onSessionCreated: (sessionId: string) => void;
}

export function ConversationPane({
  sessionId,
  status,
  allowedActions = [],
  initialEvents,
  failureReason,
  model,
  onSessionCreated,
}: ConversationPaneProps) {
  const [state, setState] = useState<SessionViewState>(() =>
    (initialEvents ?? []).reduce(sessionReducer, initialSessionViewState)
  );
  // Ids already shown, so a reconnect replaying history is not announced a second time.
  const [seen] = useState(() => new Set((initialEvents ?? []).map((e) => e.id)));
  const announce = useAnnounce();
  const ctx = useIntlContext();
  // Whether the history refresh below failed; a failure is shown with a Retry, not swallowed.
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const refreshState: Remote<null> =
    refreshError === null ? { status: "idle" } : { status: "error", message: refreshError };

  const sessionIdRef = useRef(sessionId);
  useEffect(() => {
    sessionIdRef.current = sessionId;
  }, [sessionId]);
  // Only the newest history request may apply: overlapping ones (a flapping socket, a settle
  // during a reconnect) must not land out of order. Bumped on unmount so a late answer is dropped.
  const latestRequest = useRef(0);
  useEffect(() => {
    const request = latestRequest;
    return () => {
      request.current += 1;
    };
  }, []);

  // Fetch the stored history and add whatever the live stream missed.
  const mergeMissed = useCallback(
    (id: string) => {
      const ticket = ++latestRequest.current;
      const stale = () => ticket !== latestRequest.current || sessionIdRef.current !== id;
      return api.sessions
        .events(id)
        .then((events) => {
          if (stale()) return;
          setRefreshError(null);
          const missed = events.filter((e) => !seen.has(e.id));
          if (missed.length === 0) return;
          missed.forEach((e) => seen.add(e.id));
          setState((prev) => mergeHistory(prev, events));
        })
        .catch((e) => {
          console.warn("[Conversation] could not refresh events", e);
          if (!stale()) setRefreshError(e instanceof Error ? e.message : "Something went wrong");
        });
    },
    [seen]
  );

  useSessionEvents(
    sessionId ?? undefined,
    (event) => {
      setState((prev) => sessionReducer(prev, event));
      if (seen.has(event.id)) return;
      seen.add(event.id);
      const text = announcementFor(event);
      if (text) announce(text);
    },
    // The socket replays nothing, so whatever was published while it was down is gone from
    // the live feed. Refetch whatever the status is: a run in progress is exactly when this
    // happens, and a missed step would otherwise stay missing until a reload.
    () => {
      if (sessionId) void mergeMissed(sessionId);
    }
  );

  // The socket replays nothing, so an event published between the page's REST load and the
  // socket subscribing never arrived (a plan rejected at once left "Waiting for events…" until
  // a reload). When the session settles, fetch the history and add whatever was missed.
  useEffect(() => {
    if (!sessionId || status === "none" || status === "pending" || status === "running") return;
    void mergeMissed(sessionId);
  }, [sessionId, status, mergeMissed]);

  const addOptimisticMessage = useCallback(
    (event: MessageEvent) => setState((prev) => sessionReducer(prev, event)),
    []
  );
  // Mirrors `state` so a settle can report the row's outcome synchronously (see useComposer).
  const stateRef = useRef(state);
  useEffect(() => {
    stateRef.current = state;
  }, [state]);
  const settleDelivery = useCallback((id: string, delivery: DeliveryState) => {
    const known = stateRef.current.eventsById.get(id);
    setState((prev) => markDelivery(prev, id, delivery));
    return known?.type === "message" && known.delivery === "sent" ? ("sent" as const) : delivery;
  }, []);
  const retryRef = useRef<(event: MessageEvent) => void>(undefined);
  const registerRetry = useCallback((fn: (event: MessageEvent) => void) => {
    retryRef.current = fn;
  }, []);
  const setDraftRef = useRef<(text: string) => void>(undefined);
  const registerSetDraft = useCallback((fn: (text: string) => void) => {
    setDraftRef.current = fn;
  }, []);
  const onRetry = useCallback((event: MessageEvent) => retryRef.current?.(event), []);
  const quickReplyRef = useRef<(text: string) => Promise<boolean>>(undefined);
  const registerQuickReply = useCallback((fn: (text: string) => Promise<boolean>) => {
    quickReplyRef.current = fn;
  }, []);
  // Throws when the reply was not delivered, so an approval card does not say "approved"
  // for a reply that never left (useAsyncAction turns the throw into a failed run).
  const onReply = useCallback(async (text: string) => {
    if (!(await quickReplyRef.current?.(text))) throw new Error("Reply not sent");
  }, []);
  const focusRef = useRef<() => void>(undefined);
  const registerFocus = useCallback((fn: () => void) => {
    focusRef.current = fn;
  }, []);
  const onRequestChanges = useCallback(() => focusRef.current?.(), []);
  const { run: runContinue, pending: continuing } = useAsyncAction(() => onReply("continue"));

  // Events with no row (title, plan, …) are not timeline rows: they must not hide the empty state
  // or inflate the "new" count.
  const items = getDisplayItems(state).filter((item, index, all) => {
    if (item.kind === "gap" || !isRendered(item.event)) return false;
    // ToolApprovalEvent contains the same prompt as the following wait event, plus controls.
    // Keep the wait event as a fallback for older clients, but do not render duplicate text here.
    const previous = all[index - 1];
    return !(
      item.event.type === "wait_for_user" &&
      previous?.kind === "event" &&
      previous.event.type === "tool_approval"
    );
  });
  const { viewportRef, sentinelRef, atBottom, unseen, scrollToBottom } = useStickToBottom(items.length);
  const isRunning = status === "running";

  // The log is not a live region, so the two waiting states are announced here, once each time
  // they begin. The running one skips the first render: a session opened mid-run is not news.
  const showWaiting = items.length === 0 && !!sessionId;
  const say = useEffectEvent((text: string) => announce(text));
  useEffect(() => {
    if (showWaiting) say("Waiting for events…");
  }, [showWaiting]);
  const wasRunning = useRef(isRunning);
  useEffect(() => {
    if (isRunning && !wasRunning.current) say("Agent is working…");
    wasRunning.current = isRunning;
  }, [isRunning]);

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="relative flex min-h-0 flex-1 flex-col">
        <StateView
          state={refreshState}
          errorTitle="Couldn’t refresh the conversation"
          // Straight to the fetch: the settle effect is idle while a run is still going.
          onRetry={() => {
            setRefreshError(null);
            if (sessionId) void mergeMissed(sessionId);
          }}
        >
          {() => null}
        </StateView>
        <ScrollArea className="min-h-0 flex-1" viewportRef={viewportRef}>
          <div role="log" aria-label="Conversation" aria-live="off" className="flex flex-col gap-3 p-4">
            {items.length === 0 ? (
              sessionId ? (
                <div className="flex items-center justify-center py-16 text-sm text-muted-foreground">
                  Waiting for events…
                </div>
              ) : (
                <div className="mx-auto flex max-w-xl flex-col items-center gap-3 py-12 text-center">
                  <p className="text-sm text-muted-foreground">Start a conversation below, or try one of these:</p>
                  <ul className="flex flex-wrap justify-center gap-2">
                    {EXAMPLE_PROMPTS.map((prompt) => (
                      <li key={prompt}>
                        <button
                          type="button"
                          onClick={() => setDraftRef.current?.(prompt)}
                          className="focus-ring rounded-full border bg-surface-2 px-3 py-1.5 text-xs transition-colors hover:bg-surface-3 pointer-coarse:min-h-11"
                        >
                          {prompt}
                        </button>
                      </li>
                    ))}
                  </ul>
                </div>
              )
            ) : (
              // content-visibility skips off-screen rows; the 4px of padding (cancelled by the negative
              // margin) keeps a row's focus ring inside the box that paint containment clips to.
              items.map((item) => (
                <div key={item.kind === "gap" ? item.key : item.event.id} className="cv-auto -m-1 p-1">
                  {item.kind === "gap" ? (
                    <GapMarkerRow droppedCount={item.droppedCount} />
                  ) : (
                    <EventRenderer
                      event={item.event}
                      onRetry={onRetry}
                      onReply={onReply}
                      onRequestChanges={onRequestChanges}
                    />
                  )}
                </div>
              ))
            )}
            {isRunning && (
              <div className="flex items-center gap-2 py-1 text-xs text-muted-foreground">
                <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                <span>Agent is working…</span>
              </div>
            )}
            <div ref={sentinelRef} aria-hidden="true" className="h-px" />
          </div>
        </ScrollArea>

        {!atBottom && (
          <button
            type="button"
            onClick={scrollToBottom}
            className="absolute bottom-safe left-1/2 flex -translate-x-1/2 items-center gap-1.5 rounded-full border bg-surface-2 px-3 py-1.5 text-xs font-medium tabular-nums shadow-lg transition-colors hover:bg-surface-3 focus-ring pointer-coarse:min-h-11"
          >
            <ArrowDown className="h-3.5 w-3.5" aria-hidden="true" />
            Jump to latest
            {unseen > 0 && <span className="text-muted-foreground">· {formatNumber(unseen, ctx)} new</span>}
          </button>
        )}
      </div>

      {sessionId && allowedActions.includes("cancel") && <RunControls sessionId={sessionId} />}

      {(status === "failed" || status === "cancelled") && (
        <div
          role="status"
          className={`flex flex-wrap items-center gap-2 border-t px-3 py-2 text-xs ${
            status === "failed" ? "bg-status-error/10" : "bg-surface-2"
          }`}
        >
          <StatusBadge status={status} variant="icon" />
          <p className="min-w-0 flex-1 break-words text-muted-foreground">
            {status === "cancelled"
              ? "You cancelled this run."
              : failureReason || "This run stopped before finishing."}
          </p>
          {allowedActions.includes("run") && (
            <Button size="sm" variant="outline" loading={continuing} onClick={() => void runContinue()}>
              Continue
            </Button>
          )}
        </div>
      )}

      <Composer
        sessionId={sessionId}
        status={status}
        model={model}
        onSessionCreated={onSessionCreated}
        onOptimisticMessage={addOptimisticMessage}
        onDelivery={settleDelivery}
        registerRetry={registerRetry}
        registerSetDraft={registerSetDraft}
        registerQuickReply={registerQuickReply}
        registerFocus={registerFocus}
      />
    </div>
  );
}
