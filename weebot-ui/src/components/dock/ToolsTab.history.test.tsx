import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentEvent } from "@/types/events";

let emit: (event: AgentEvent) => void = () => {};
let reconnect: () => void = () => {};
vi.mock("@/hooks/useSessionEvents", () => ({
  useSessionEvents: (_id: string, onEvent: (event: AgentEvent) => void, onReconnect?: () => void) => {
    emit = onEvent;
    reconnect = () => onReconnect?.();
    return { isConnected: true };
  },
}));

const events = vi.fn<(id: string) => Promise<AgentEvent[]>>();
vi.mock("@/lib/api", () => ({ api: { sessions: { events: (id: string) => events(id) } } }));

import { ToolsTab } from "./ToolsTab";

function tool(id: string, status: "calling" | "called"): AgentEvent {
  return {
    id: `e-${id}-${status}`,
    type: "tool",
    tool_call_id: id,
    tool_name: "bash",
    function_name: `run_${id}`,
    status,
  } as unknown as AgentEvent;
}

const rows = () => screen.getAllByRole("listitem").map((li) => li.textContent);

describe("ToolsTab history (D33)", () => {
  beforeEach(() => {
    events.mockReset();
    events.mockResolvedValue([]);
  });

  it("shows the calls of a finished session, newest first, one row per call", async () => {
    events.mockResolvedValue([
      tool("a", "calling"),
      tool("a", "called"),
      { id: "m", type: "message" } as unknown as AgentEvent,
      tool("b", "called"),
    ]);
    render(<ToolsTab sessionId="s" />);
    expect(await screen.findAllByRole("listitem")).toHaveLength(2);
    expect(rows()).toEqual(["bashrun_bDone", "bashrun_aDone"]);
    expect(events).toHaveBeenCalledExactlyOnceWith("s");
  });

  it("keeps calls that arrive while the history loads, without duplicates or regressions", async () => {
    let resolve: (value: AgentEvent[]) => void = () => {};
    events.mockReturnValue(new Promise((r) => (resolve = r)));
    render(<ToolsTab sessionId="s" />);
    act(() => emit(tool("b", "called")));
    act(() => emit(tool("c", "calling")));
    // The snapshot is older for b (still running) and does not know c yet.
    await act(async () => resolve([tool("a", "called"), tool("b", "calling")]));
    expect(rows()).toEqual(["bashrun_cRunning", "bashrun_bDone", "bashrun_aDone"]);
    act(() => emit(tool("a", "calling")));
    expect(rows()[2]).toBe("bashrun_aDone");
  });

  it("reloads after a reconnect and recovers a missed call", async () => {
    events.mockResolvedValue([tool("a", "calling")]);
    render(<ToolsTab sessionId="s" />);
    await screen.findByRole("listitem");
    events.mockResolvedValue([tool("a", "called"), tool("b", "called")]);
    await act(async () => reconnect());
    expect(rows()).toEqual(["bashrun_bDone", "bashrun_aDone"]);
  });

  it("ignores a late answer for a previous session", async () => {
    let resolveOld: (value: AgentEvent[]) => void = () => {};
    events.mockReturnValueOnce(new Promise((r) => (resolveOld = r)));
    events.mockResolvedValue([tool("new", "called")]);
    const view = render(<ToolsTab sessionId="old" />);
    view.rerender(<ToolsTab sessionId="new" />);
    await screen.findByRole("listitem");
    await act(async () => resolveOld([tool("old", "called")]));
    expect(rows()).toEqual(["bashrun_newDone"]);
  });

  it("shows a load failure with a Retry, keeping live calls", async () => {
    events.mockRejectedValue(new Error("boom"));
    render(<ToolsTab sessionId="s" />);
    expect(within(await screen.findByRole("alert")).getByText("boom")).toBeTruthy();
    expect(screen.queryByText("No tool calls yet.")).toBeNull();
    act(() => emit(tool("c", "calling")));
    events.mockResolvedValue([tool("a", "called")]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(within(screen.getByRole("list")).getAllByRole("listitem")).toHaveLength(2);
  });
});
