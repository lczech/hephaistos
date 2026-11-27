import { render, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DEFAULT_THEMES } from "./themes";

const PATCH = `diff --git a/a.ts b/a.ts
--- a/a.ts
+++ b/a.ts
@@ -1,2 +1,2 @@
-const a = 1;
+const a = "two";
 export default a;
`;

// The other tests highlight in workers, in every browser; this one where there are none, as the
// renderer then does on the page, with the same highlighter.
describe("a diff without workers", () => {
  it("is highlighted on the page", async () => {
    // Before the renderer loads, which looks for workers once (`POOL`); restored after the test.
    vi.stubGlobal("Worker", undefined);
    const { default: Diff, DiffScroll } = await import("./Diff");
    render(
      <div style={{ height: 400, display: "flex" }}>
        <DiffScroll themes={DEFAULT_THEMES}>
          <Diff
            patch={PATCH}
            look={{ split: false, wrap: false, whole: false }}
            themes={DEFAULT_THEMES}
            scheme="light"
            versions={undefined}
          />
        </DiffScroll>
      </div>,
    );
    // The keyword in its theme's colour: highlighted, not plain text.
    await waitFor(
      () => {
        const drawn = document.querySelector("diffs-container")?.shadowRoot;
        const keywords = [...(drawn?.querySelectorAll<HTMLElement>("[data-line] span") ?? [])]
          .filter((span) => span.textContent === "const")
          .map((span) => span.style.getPropertyValue("--diffs-token-light"));
        expect(keywords).toEqual(["#D73A49", "#D73A49"]); // the line removed, and that added
      },
      { timeout: 25_000 },
    );
  }, 30_000); // loading the renderer and its highlighter, slow while other tests run too
});
