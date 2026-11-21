import type { DockviewApi } from "dockview-react";
import { describe, expect, it } from "vitest";
import { noteRestored, restoredWithLayout } from "./restored";

const terminal = (id: string) => ({ kind: "terminal", params: { id } });

describe("the Views restored with the Layout", () => {
  it("are those its Panels held as the page opened, while they show them", () => {
    const api = { panels: [{ id: "p1", params: terminal("T1") }] } as unknown as DockviewApi;
    noteRestored(api);
    expect(restoredWithLayout("p1", terminal("T1"))).toBe(true);
    expect(restoredWithLayout("p1", terminal("T2"))).toBe(false); // shows another since
    expect(restoredWithLayout("p2", terminal("T1"))).toBe(false); // opened later
    expect(restoredWithLayout("p1", undefined)).toBe(false);
  });
});
