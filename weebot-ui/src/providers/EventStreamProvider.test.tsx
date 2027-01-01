/**
 * Transport lifecycle — proof-of-defect tests for wave W1.
 *
 * Each test names the property it asserts. They were written against HEAD before the fix,
 * so the docstrings record which defect they reproduce:
 *   D1  — the connection mode must not claim a live feed after the SSE body ends
 *   D12 — SSE frames must be parsed per the wire format the backend emits (CRLF)
 *   D15 — tearing a connection down must not schedule a reconnect
 */

import { act, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentEvent } from "@/types/events";
import { EventStreamProvider, useEventStreamContext } from "./EventStreamProvider";
import { useSessionEvents } from "@/hooks/useSessionEvents";
import { useSessionPresence } from "@/hooks/useSessionPresence";
import {
  FakeWebSocketControl,
  flushStream,
  installFakeSse,
  installFakeWebSocket,
  sseFrame,
} from "../../tests/harness/fake-transport";

const SESSION = "sess-1";

function wrapper({ children }: { children: React.ReactNode }) {
  return <EventStreamProvider>{children}</EventStreamProvider>;
}

/**
 * Drive the provider through its own fallback policy: five reconnect attempts after the
 * first drop, then the SSE fallback (EventStreamProvider's MAX_RECONNECT_ATTEMPTS).
 */
async function forceSseFallback(sockets: FakeWebSocketControl) {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      sockets.last.serverClose();
      await vi.advanceTimersByTimeAsync(16_000);
      await flushStream();
    });
  }
}

describe("EventStreamProvider — SSE fallback wire format", () => {
  let sockets: FakeWebSocketControl;
  let sse: ReturnType<typeof installFakeSse>;

  beforeEach(() => {
    vi.useFakeTimers();
    sockets = installFakeWebSocket();
    sse = installFakeSse();
  });

  afterEach(() => {
    sse.restore();
    sockets.restore();
    vi.useRealTimers();
  });

  it("D12: delivers a frame encoded the way sse_starlette encodes it (CRLF separators)", async () => {
    const events: AgentEvent[] = [];
    renderHook(() => useSessionEvents(SESSION, (event) => events.push(event)), { wrapper });

    await forceSseFallback(sockets);
    expect(sse.streams).toHaveLength(1);

    await act(async () => {
      sse.last.push(sseFrame({ id: "e1", type: "message", session_id: SESSION }));
      await flushStream();
    });

    expect(events.map((event) => event.id)).toEqual(["e1"]);
  });

  it("D12 boundary: still delivers a frame whose separators are bare LF", async () => {
    const events: AgentEvent[] = [];
    renderHook(() => useSessionEvents(SESSION, (event) => events.push(event)), { wrapper });

    await forceSseFallback(sockets);
    await act(async () => {
      sse.last.push(
        `event: message\ndata: ${JSON.stringify({ id: "lf-1", type: "message", session_id: SESSION })}\n\n`
      );
      await flushStream();
    });

    expect(events.map((event) => event.id)).toEqual(["lf-1"]);
  });

  it("D12 boundary: a frame split across two reads is delivered once, whole", async () => {
    const events: AgentEvent[] = [];
    renderHook(() => useSessionEvents(SESSION, (event) => events.push(event)), { wrapper });

    await forceSseFallback(sockets);
    await act(async () => {
      sse.last.push("event: message\r\ndata: {\"id\":\"split\",\"type\":\"message\",");
      await flushStream();
    });
    expect(events).toHaveLength(0);
    await act(async () => {
      sse.last.push(`"session_id":"${SESSION}"}\r\n\r\n`);
      await flushStream();
    });

    expect(events.map((event) => event.id)).toEqual(["split"]);
  });
});

describe("EventStreamProvider — mode after the SSE body ends", () => {
  let sockets: FakeWebSocketControl;
  let sse: ReturnType<typeof installFakeSse>;

  beforeEach(() => {
    vi.useFakeTimers();
    sockets = installFakeWebSocket();
    sse = installFakeSse();
  });

  afterEach(() => {
    sse.restore();
    sockets.restore();
    vi.useRealTimers();
  });

  it("D1: stops reporting a live subscription once the stream is over", async () => {
    const { result } = renderHook(
      () => {
        const { getSessionMode } = useEventStreamContext();
        return { mode: getSessionMode(SESSION), ...useSessionEvents(SESSION) };
      },
      { wrapper }
    );

    await forceSseFallback(sockets);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(result.current.isConnected).toBe(true);

    // The backend restarted: the body ends with no error frame.
    await act(async () => {
      sse.last.end();
      await flushStream();
      await vi.advanceTimersByTimeAsync(1000);
    });

    expect(result.current.mode).not.toBe("sse");
    expect(result.current.isConnected).toBe(false);
  });

  it("D1 boundary: a failed stream is not reported as live either", async () => {
    const { result } = renderHook(
      () => {
        const { getSessionMode } = useEventStreamContext();
        return { mode: getSessionMode(SESSION), ...useSessionEvents(SESSION) };
      },
      { wrapper }
    );

    await forceSseFallback(sockets);
    await act(async () => {
      sse.last.fail(new Error("socket hang up"));
      await flushStream();
      await vi.advanceTimersByTimeAsync(1000);
    });

    expect(result.current.mode).not.toBe("sse");
    expect(result.current.isConnected).toBe(false);
  });
});

describe("EventStreamProvider — teardown", () => {
  let sockets: FakeWebSocketControl;
  let sse: ReturnType<typeof installFakeSse>;

  beforeEach(() => {
    vi.useFakeTimers();
    sockets = installFakeWebSocket();
    sse = installFakeSse();
  });

  afterEach(() => {
    sse.restore();
    sockets.restore();
    vi.useRealTimers();
  });

  it("D15: unmounting the provider does not open a replacement socket", async () => {
    function Consumer() {
      useSessionEvents(SESSION);
      return null;
    }

    const app = render(
      <EventStreamProvider>
        <Consumer />
      </EventStreamProvider>
    );
    await act(async () => {
      await flushStream();
    });
    await act(async () => {
      sockets.last.accept();
    });
    const opened = sockets.sockets.length;

    app.unmount();
    await flushStream();
    await vi.advanceTimersByTimeAsync(30_000);
    await flushStream();

    expect(sockets.sockets.length).toBe(opened);
    expect(sse.streams).toHaveLength(0);
  });
});

describe("EventStreamProvider — reconnect epoch", () => {
  let sockets: FakeWebSocketControl;

  beforeEach(() => {
    vi.useFakeTimers();
    sockets = installFakeWebSocket();
  });

  afterEach(() => {
    sockets.restore();
    vi.useRealTimers();
  });

  function Probe() {
    useSessionPresence();
    return <span data-testid="epoch">{useEventStreamContext().streamEpoch}</span>;
  }

  it("increments when the presence socket reconnects, so open tabs can refetch", async () => {
    render(
      <EventStreamProvider>
        <Probe />
      </EventStreamProvider>
    );
    expect(screen.getByTestId("epoch").textContent).toBe("0");

    // The first open follows the page's own load; it is not a reconnect.
    await act(async () => {
      sockets.last.accept();
    });
    expect(screen.getByTestId("epoch").textContent).toBe("0");

    await act(async () => {
      sockets.last.serverClose();
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(sockets.sockets).toHaveLength(2);

    await act(async () => {
      sockets.last.accept();
    });
    expect(screen.getByTestId("epoch").textContent).toBe("1");
  });

  it("presence keeps reconnecting after five failed attempts instead of going stale", async () => {
    render(
      <EventStreamProvider>
        <Probe />
      </EventStreamProvider>
    );
    for (let i = 0; i < 7; i += 1) {
      await act(async () => {
        sockets.last.serverClose();
        await vi.advanceTimersByTimeAsync(16_000);
      });
    }
    expect(sockets.sockets).toHaveLength(8);
  });

  it("unmounting during a presence reconnect wait opens no socket", async () => {
    const app = render(
      <EventStreamProvider>
        <Probe />
      </EventStreamProvider>
    );
    await act(async () => {
      sockets.last.accept();
      sockets.last.serverClose(); // schedules a reconnect in 1s
    });
    const opened = sockets.sockets.length;
    app.unmount();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(sockets.sockets.length).toBe(opened);
  });

  it("a dropped session socket is not reported as live while it reconnects", async () => {
    const { result } = renderHook(
      () => useEventStreamContext(),
      {
        wrapper: ({ children }) => {
          function Sub() {
            useSessionEvents(SESSION);
            return null;
          }
          return (
            <EventStreamProvider>
              <Sub />
              {children}
            </EventStreamProvider>
          );
        },
      }
    );
    const session = () => sockets.sockets.find((ws) => ws.url.includes(SESSION))!;
    await act(async () => {
      session().accept();
    });
    expect(result.current.getSessionMode(SESSION)).toBe("websocket");
    await act(async () => {
      session().serverClose();
    });
    expect(result.current.getSessionMode(SESSION)).toBe("connecting");
  });
});

describe("EventStreamProvider — connection settings", () => {
  let sockets: FakeWebSocketControl;
  beforeEach(() => {
    vi.useFakeTimers();
    sockets = installFakeWebSocket();
  });
  afterEach(() => {
    sockets.restore();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("opens the presence socket on the WebSocket URL saved in Settings", async () => {
    vi.stubGlobal("localStorage", { getItem: (k: string) => (k === "weebot_ws_url" ? " ws://10.0.0.5:9000/ws " : null) });
    vi.stubGlobal("sessionStorage", { getItem: () => null });
    function Probe() {
      useSessionPresence();
      return null;
    }
    render(
      <EventStreamProvider>
        <Probe />
      </EventStreamProvider>
    );
    expect(sockets.last.url).toBe("ws://10.0.0.5:9000/ws");
  });
});

describe("EventStreamProvider — session reconnect notification (X6)", () => {
  let sockets: FakeWebSocketControl;
  let sse: ReturnType<typeof installFakeSse>;

  beforeEach(() => {
    vi.useFakeTimers();
    sockets = installFakeWebSocket();
    sse = installFakeSse();
  });

  afterEach(() => {
    sse.restore();
    sockets.restore();
    vi.useRealTimers();
  });

  const session = () => sockets.sockets.filter((ws) => ws.url.includes(SESSION)).at(-1)!;

  it("fires when the session socket reopens after a drop, not on the first open", async () => {
    const onReconnect = vi.fn();
    renderHook(() => useSessionEvents(SESSION, undefined, onReconnect), { wrapper });

    await act(async () => {
      session().accept();
    });
    expect(onReconnect).not.toHaveBeenCalled();

    await act(async () => {
      session().serverClose();
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(onReconnect).not.toHaveBeenCalled(); // reconnecting, not yet resumed

    await act(async () => {
      session().accept();
    });
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it("fires when the first connect failed and a later retry opened", async () => {
    const onReconnect = vi.fn();
    renderHook(() => useSessionEvents(SESSION, undefined, onReconnect), { wrapper });

    await act(async () => {
      session().serverClose(); // never opened
      await vi.advanceTimersByTimeAsync(1_000);
      session().accept();
    });
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it("fires when the SSE fallback takes over", async () => {
    const onReconnect = vi.fn();
    renderHook(() => useSessionEvents(SESSION, undefined, onReconnect), { wrapper });

    await forceSseFallback(sockets);

    expect(sse.streams).toHaveLength(1);
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it("does not announce a reconnect when the SSE endpoint refuses the stream", async () => {
    sse = installFakeSse({ status: 500 }); // restore() unstubs every global, so just re-stub fetch
    const onReconnect = vi.fn();
    renderHook(() => useSessionEvents(SESSION, undefined, onReconnect), { wrapper });

    await forceSseFallback(sockets);

    expect(sse.streams).toHaveLength(1);
    expect(onReconnect).not.toHaveBeenCalled(); // no live stream, nothing to catch up to
  });

  it("an unsubscribed callback is not called on a later reconnect, a remaining one is", async () => {
    const stays = vi.fn();
    const leaves = vi.fn();
    function Both({ showSecond }: { showSecond: boolean }) {
      useSessionEvents(SESSION, undefined, stays);
      return showSecond ? <Second /> : null;
    }
    function Second() {
      useSessionEvents(SESSION, undefined, leaves);
      return null;
    }
    const app = render(
      <EventStreamProvider>
        <Both showSecond />
      </EventStreamProvider>
    );
    await act(async () => {
      session().accept();
    });
    app.rerender(
      <EventStreamProvider>
        <Both showSecond={false} />
      </EventStreamProvider>
    );

    await act(async () => {
      session().serverClose();
      await vi.advanceTimersByTimeAsync(1_000);
      session().accept();
    });

    expect(stays).toHaveBeenCalledTimes(1);
    expect(leaves).not.toHaveBeenCalled();
  });
});

describe("EventStreamProvider — the session socket is retried after SSE ends (D34)", () => {
  let sockets: FakeWebSocketControl;
  let sse: ReturnType<typeof installFakeSse>;

  beforeEach(() => {
    vi.useFakeTimers();
    sockets = installFakeWebSocket();
    sse = installFakeSse();
  });

  afterEach(() => {
    sse.restore();
    sockets.restore();
    vi.useRealTimers();
  });

  async function endSse() {
    await act(async () => {
      sse.last.end();
      await flushStream();
    });
  }

  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
      await flushStream();
    });
  }

  function subscribe(onReconnect?: () => void) {
    const events: AgentEvent[] = [];
    const hook = renderHook(
      () => {
        useSessionEvents(SESSION, (event) => events.push(event), onReconnect);
        return useEventStreamContext();
      },
      { wrapper }
    );
    return { events, ...hook };
  }

  it("opens a new socket after the capped delay and delivers each event once", async () => {
    const onReconnect = vi.fn();
    const { events, result } = subscribe(onReconnect);
    await forceSseFallback(sockets);
    const before = sockets.sockets.length;

    await endSse();
    expect(result.current.getSessionMode(SESSION)).toBe("connecting");
    await advance(15_999);
    expect(sockets.sockets).toHaveLength(before); // no tight loop
    await advance(1);
    expect(sockets.sockets).toHaveLength(before + 1);

    onReconnect.mockClear();
    await act(async () => {
      sockets.last.accept();
      sockets.last.emit({ id: "after", type: "message", session_id: SESSION });
    });
    expect(result.current.getSessionMode(SESSION)).toBe("websocket");
    expect(onReconnect).toHaveBeenCalledTimes(1);
    expect(events.map((e) => e.id)).toEqual(["after"]);
    expect(sse.streams).toHaveLength(1); // no second transport beside the socket
  });

  it("keeps trying while the server stays down, one attempt at a time", async () => {
    sse = installFakeSse({ status: 503 });
    subscribe();
    await forceSseFallback(sockets);
    const before = sockets.sockets.length;

    for (let i = 1; i <= 3; i += 1) {
      await act(async () => {
        sockets.last.serverClose();
        await flushStream();
      });
      await advance(16_000);
      expect(sockets.sockets).toHaveLength(before + i);
    }
  });

  it.each([401, 403])("does not retry when the stream answers %i", async (status) => {
    sse = installFakeSse({ status });
    const { result } = subscribe();
    await forceSseFallback(sockets);
    const before = sockets.sockets.length;

    await advance(60_000);
    expect(sockets.sockets).toHaveLength(before);
    expect(result.current.getSessionMode(SESSION)).toBe("closed");
  });

  it("unmounting during the wait opens no socket", async () => {
    const { unmount } = subscribe();
    await forceSseFallback(sockets);
    await endSse();
    const before = sockets.sockets.length;

    unmount();
    await advance(60_000);
    expect(sockets.sockets).toHaveLength(before);
    expect(sse.streams).toHaveLength(1);
  });
});
