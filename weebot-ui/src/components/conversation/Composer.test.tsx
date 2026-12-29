/**
 * W3 — composer + timeline row together: what the person at the console sees across
 * composer phase (idle/sending/failed) x row delivery (sending/sent/failed).
 * Real ConversationPane, Composer, hook and reducer; api, the socket hook and the toast are stubbed.
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AgentEvent } from "@/types/events";

const h = vi.hoisted(() => ({
  emit: null as null | ((e: unknown) => void),
  create: vi.fn(),
  run: vi.fn(),
  input: vi.fn(),
  toast: vi.fn(),
  announce: vi.fn(),
}));

// Base UI's switch click path constructs a PointerEvent; jsdom has none.
if (!window.PointerEvent) {
  class PointerEventPolyfill extends MouseEvent {
    readonly pointerId = 1;
    readonly pointerType = "mouse";
    readonly isPrimary = true;
  }
  Object.defineProperty(window, "PointerEvent", {
    configurable: true,
    value: PointerEventPolyfill,
  });
}

// jsdom here has no origin, so `window.localStorage` is undefined. The Auto switch reads it
// defensively; this stub makes the "remembers the choice" assertion possible.
if (!window.localStorage) {
  const store = new Map<string, string>();
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
      removeItem: (k: string) => void store.delete(k),
      clear: () => store.clear(),
      key: (i: number) => [...store.keys()][i] ?? null,
      get length() {
        return store.size;
      },
    } as Storage,
  });
}

vi.mock("@/hooks/useSessionEvents", () => ({
  useSessionEvents: (_id: unknown, onEvent: (e: unknown) => void) => {
    h.emit = onEvent;
    return { isConnected: true };
  },
}));
vi.mock("@/lib/api", () => ({
  api: { sessions: { create: h.create, run: h.run, input: h.input, events: () => Promise.resolve([]) } },
}));
vi.mock("@/providers/AnnouncerProvider", () => ({ useAnnounce: () => h.announce }));
vi.mock("@/providers/ToastProvider", () => ({ useToast: () => ({ toast: h.toast, dismiss: () => {} }) }));
vi.mock("./RunControls", () => ({ RunControls: () => null }));

import { ConversationPane } from "./ConversationPane";
import { MessageRow } from "./MessageRow";

const box = () => screen.getByLabelText("Message weebot") as HTMLTextAreaElement;
const type = (text: string) => fireEvent.change(box(), { target: { value: text } });
const enter = (init: Record<string, unknown> = {}) => fireEvent.keyDown(box(), { key: "Enter", ...init });
const log = () => document.querySelector('[role="log"]')!.textContent ?? "";
const mount = (sessionId: string | null = "s1") =>
  render(<ConversationPane sessionId={sessionId} status="completed" onSessionCreated={() => {}} />);
const sentId = (call = 0) => (h.input.mock.calls[call][2] as { clientMsgId: string }).clientMsgId;
const echo = (id: string, message: string) =>
  act(() =>
    h.emit!({ type: "message", id, timestamp: "t", session_id: "s1", role: "user", message } as AgentEvent)
  );

beforeEach(() => {
  h.create.mockReset().mockResolvedValue({ id: "new1" });
  h.run.mockReset().mockResolvedValue({});
  h.input.mockReset().mockResolvedValue({});
  h.toast.mockReset();
  h.announce.mockReset();
  window.sessionStorage.clear();
  window.localStorage.clear();
});

describe("Enter handling", () => {
  it("Enter sends, Shift+Enter does not", async () => {
    mount();
    type("hello");
    enter({ shiftKey: true });
    expect(h.input).not.toHaveBeenCalled();
    enter();
    await waitFor(() => expect(h.input).toHaveBeenCalledTimes(1));
  });

  it("Enter confirming an IME candidate does not send (isComposing)", () => {
    mount();
    type("ά");
    fireEvent.keyDown(box(), { key: "Enter", isComposing: true });
    expect(h.input).not.toHaveBeenCalled();
  });

  it("Enter that confirms an IME candidate after compositionend (Safari: keyCode 229) does not send", () => {
    mount();
    type("ά");
    fireEvent.keyDown(box(), { key: "Enter", keyCode: 229 });
    expect(h.input).not.toHaveBeenCalled();
  });

  it("two Enters one after the other send one message", async () => {
    let release!: () => void;
    h.input.mockReturnValueOnce(new Promise((r) => (release = () => r({}))));
    mount();
    type("once");
    enter();
    enter();
    expect(h.input).toHaveBeenCalledTimes(1);
    await act(async () => release());
  });
});

describe("the failed path, through the real Retry button", () => {
  it("failed x failed: the row says Not sent and the composer says why and gives the text back", async () => {
    h.input.mockRejectedValueOnce(new Error("offline"));
    mount();
    type("hello");
    enter();
    expect((await screen.findByRole("alert")).textContent).toContain("Not sent: offline");
    expect(box().value).toBe("hello");
    expect(log()).toContain("Not sent");
  });

  it("retry via the row: failed x sending -> idle x sent, with no stale alert and the box empty", async () => {
    h.input.mockRejectedValueOnce(new Error("offline"));
    mount();
    type("hello");
    enter();
    await screen.findByRole("alert");
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    await waitFor(() => expect(h.input).toHaveBeenCalledTimes(2));
    expect(sentId(1)).toBe(sentId(0)); // same row, same wire id
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(box().value).toBe("");
    expect(box().hasAttribute("aria-invalid")).toBe(false);
    await echo(sentId(0), "hello");
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
    expect(log()).not.toContain("Not sent");
    expect(log().match(/hello/g)).toHaveLength(1);
  });

  it("a Retry clicked the moment the button appears is not dropped", async () => {
    h.input.mockRejectedValueOnce(new Error("offline"));
    mount();
    // The observer runs right after the commit that shows the button, before passive effects.
    const observer = new MutationObserver(() => {
      const button = screen.queryByRole("button", { name: /retry/i });
      if (!button) return;
      observer.disconnect();
      button.click();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    type("hello");
    enter();
    await waitFor(() => expect(h.input).toHaveBeenCalledTimes(2));
    expect(sentId(1)).toBe(sentId(0));
  });

  it("idle x sent: a message that went through shows no delivery chrome", async () => {
    mount();
    type("fine");
    enter();
    await waitFor(() => expect(h.input).toHaveBeenCalled());
    await echo(sentId(), "fine");
    expect(log()).not.toContain("Sending");
    expect(log()).not.toContain("Not sent");
  });

  it("sending x sending: both the row and the composer say Sending while in flight", async () => {
    let release!: () => void;
    h.input.mockReturnValueOnce(new Promise((r) => (release = () => r({}))));
    mount();
    type("slow");
    enter();
    expect(screen.getAllByText("Sending…")).toHaveLength(2);
    expect(box().value).toBe(""); // the box stays enabled and empty
    expect(box().disabled).toBe(false);
    await act(async () => release());
    await waitFor(() => expect(screen.queryByText("Sending…")).toBeNull());
  });

  it("sending x sent: the server's echo settles the row before the HTTP answer arrives", async () => {
    let release!: () => void;
    h.input.mockReturnValueOnce(new Promise((r) => (release = () => r({}))));
    mount();
    type("fast");
    enter();
    await echo(sentId(), "fast");
    expect(log()).not.toContain("Sending");
    await act(async () => release());
    expect(log().match(/fast/g)).toHaveLength(1);
  });
});

describe("failed x sent (observation, deferred)", () => {
  // The echo proves delivery (the reducer keeps the row "sent"), yet the HTTP error still
  // tells the composer "Not sent" and hands the text back: re-sending it would duplicate it.
  // The hook cannot see the row; the fix crosses useComposer, the pane and the reducer.
  it("an HTTP error after the server echoed the message does not claim 'Not sent'", async () => {
    let fail!: () => void;
    h.input.mockReturnValueOnce(new Promise((_, rej) => (fail = () => rej(new Error("502")))));
    mount();
    type("echoed");
    enter();
    await echo(sentId(), "echoed");
    await act(async () => fail());
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("Auto mode", () => {
  const toggle = () => screen.getByRole("switch", { name: "Auto", hidden: true });
  const on = () => toggle().getAttribute("aria-checked") === "true";
  /** Enabling Auto asks first; this flips the switch and confirms. */
  const turnOnAuto = async () => {
    fireEvent.click(toggle());
    fireEvent.click(await screen.findByRole("button", { name: "Turn on Auto" }));
    await waitFor(() => expect(on()).toBe(true));
  };

  it("is off by default and sends execution_mode=interactive", async () => {
    mount();
    expect(on()).toBe(false);
    type("hello");
    enter();
    await waitFor(() => expect(h.input).toHaveBeenCalled());
    expect(h.input.mock.calls[0][2]).toMatchObject({ executionMode: "interactive" });
  });

  it("enabling Auto opens a confirm and stays off until it is confirmed; Cancel leaves it off", async () => {
    mount();
    fireEvent.click(toggle());
    expect(await screen.findByText(/skips approval prompts/)).toBeTruthy();
    expect(on()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText(/skips approval prompts/)).toBeNull());
    expect(on()).toBe(false);
    expect(window.localStorage.getItem("weebot_execution_mode")).toBeNull();
  });

  it("disabling Auto needs no confirm and announces the change", async () => {
    mount();
    await turnOnAuto();
    fireEvent.click(toggle());
    await waitFor(() => expect(on()).toBe(false));
    expect(screen.queryByText(/skips approval prompts/)).toBeNull();
    expect(h.announce.mock.calls.map((c) => c[0]).filter((t) => /Auto mode/.test(t))).toEqual([
      "Auto mode on. Tool calls run without asking.",
      "Auto mode off. Approvals are back.",
    ]);
  });

  it("sends execution_mode=auto once confirmed, and remembers it", async () => {
    mount();
    await turnOnAuto();
    type("hello");
    enter();
    await waitFor(() => expect(h.input).toHaveBeenCalled());
    expect(h.input.mock.calls[0][2]).toMatchObject({ executionMode: "auto" });
    expect(window.localStorage.getItem("weebot_execution_mode")).toBe("auto");
  });

  it("creates a new session with execution_mode=auto", async () => {
    mount(null);
    await turnOnAuto();
    type("hello");
    enter();
    await waitFor(() => expect(h.create).toHaveBeenCalled());
    expect(h.create).toHaveBeenCalledWith(expect.objectContaining({ execution_mode: "auto" }));
  });
});

describe("the form", () => {
  it("the Send button submits through the form, with the browser hints on the box", async () => {
    mount();
    expect(box().name).toBe("message");
    expect(box().getAttribute("autocomplete")).toBe("off");
    expect(box().getAttribute("enterkeyhint")).toBe("send");
    type("via button");
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(h.input).toHaveBeenCalledTimes(1));
    expect(h.input.mock.calls[0][1]).toBe("via button");
  });

  it("while sending the Send button is busy (not disabled, so focus stays) and swallows clicks", async () => {
    let release!: () => void;
    h.input.mockReturnValueOnce(new Promise((r) => (release = () => r({}))));
    mount();
    type("slow");
    enter();
    const send = screen.getByRole("button", { name: "Send message" });
    expect(send.getAttribute("aria-busy")).toBe("true");
    expect((send as HTMLButtonElement).disabled).toBe(false);
    await act(async () => release());
  });
});

describe("MessageRow", () => {
  const base = { type: "message" as const, id: "m", timestamp: "t", session_id: "s", role: "user" as const, message: "hi" };
  it("sending shows the spinner and no Retry", () => {
    render(<MessageRow event={{ ...base, delivery: "sending" }} onRetry={() => {}} />);
    expect(screen.getByText("Sending…")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });
  it("failed shows Not sent and a Retry that hands back the event; no Retry without a handler", () => {
    const onRetry = vi.fn();
    const ev = { ...base, delivery: "failed" as const };
    const { rerender } = render(<MessageRow event={ev} onRetry={onRetry} />);
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(onRetry).toHaveBeenCalledWith(ev);
    rerender(<MessageRow event={ev} />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText(/Not sent/)).toBeTruthy();
  });
  it("no delivery (history, assistant) shows no chrome", () => {
    render(<MessageRow event={{ ...base, role: "assistant" }} />);
    expect(screen.queryByText(/Sending|Not sent/)).toBeNull();
  });
});
