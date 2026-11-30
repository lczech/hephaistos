// For tests only: what they need of the renderer, kept here as all its use is (docs/development.md).
import { WorkerPoolManager } from "@pierre/diffs/worker";
import { onTestFinished, vi } from "vitest";

/**
 * Holds back the start of the renderer's highlighters, until which it draws nothing, not even
 * plain text, as it does while they start; until `start` lets them. Restored as the test ends.
 */
export function holdHighlighters(): { start: () => void } {
  let start!: () => void;
  const started = new Promise<void>((resolve) => {
    start = resolve;
  });
  const initialize = WorkerPoolManager.prototype.initialize;
  const held = vi
    .spyOn(WorkerPoolManager.prototype, "initialize")
    .mockImplementation(async function (this: WorkerPoolManager, ...args) {
      await started;
      return initialize.apply(this, args);
    });
  // Not started then: the pool may be gone, and would start workers nothing stops.
  onTestFinished(() => held.mockRestore());
  return { start };
}
