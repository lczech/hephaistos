import { act, renderHook } from "@testing-library/react";
import type { DockviewPanelApi } from "dockview-react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FOCUS_FRAMES, useFocusing } from "./focusing";

// How long the focus is tried for; where it goes, as browsers move it, is in
// `focusing.browser.test.tsx`.

type Listener = (event: { isActive?: boolean; isVisible?: boolean }) => void;

/** A Panel API that is active or not as a test says, with the events `useFocusing` hears. */
function fakeApi(isActive: boolean) {
  const listeners = new Set<Listener>();
  const listen = (listener: Listener) => {
    listeners.add(listener);
    return { dispose: () => listeners.delete(listener) };
  };
  const api = { isActive, onDidActiveChange: listen, onDidVisibilityChange: listen };
  const activate = () => {
    api.isActive = true;
    for (const listener of listeners) listener({ isActive: true, isVisible: true });
  };
  return { api, activate, listeners };
}

/** The hook on a Panel with content, and a focus that never lands, so it is tried each frame. */
function renderFocusing(isActive: boolean) {
  const fake = fakeApi(isActive);
  const content = { current: document.createElement("div") };
  const focus = vi.fn();
  const hook = renderHook(() => useFocusing(fake.api as unknown as DockviewPanelApi, content));
  act(() => hook.result.current(focus));
  return { ...fake, focus, hook };
}

function frames(count: number) {
  for (let frame = 0; frame < count; frame++) act(() => vi.advanceTimersToNextFrame());
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame"] });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("trying the focus", () => {
  it("goes on for its frames at most, once a frame", () => {
    const { focus } = renderFocusing(true);
    frames(1);
    expect(focus).toHaveBeenCalledTimes(1);
    frames(FOCUS_FRAMES + 2);
    expect(focus).toHaveBeenCalledTimes(FOCUS_FRAMES);
  });

  it("starts as the Panel becomes active, and stops once it is no longer", () => {
    const { api, activate, focus } = renderFocusing(false);
    frames(2);
    expect(focus).not.toHaveBeenCalled();
    activate();
    frames(2);
    expect(focus).toHaveBeenCalledTimes(2);
    api.isActive = false;
    frames(FOCUS_FRAMES);
    expect(focus).toHaveBeenCalledTimes(2);
  });

  it("stops once unmounted, no longer hearing the Panel", () => {
    const { activate, focus, hook, listeners } = renderFocusing(true);
    hook.unmount();
    expect(listeners.size).toBe(0);
    activate();
    frames(FOCUS_FRAMES);
    expect(focus).not.toHaveBeenCalled();
  });
});
