import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { DockviewApi, IDockviewPanel } from "dockview-react";
import { describe, expect, it, vi } from "vitest";
import type { CloseQuestion, Lost } from "../views/index";
import { CloseDialog } from "./CloseDialog";
import { closeAsked, forgetTold, holdsLoss, mayClose, tellingOf } from "./tabs";

/** A question of one kind of loss, its title counting what it lists. */
function question(kind: string): CloseQuestion {
  return {
    title: (lost) =>
      lost.length === 1 ? `Close ${lost[0]?.label}?` : `Close ${lost.length} ${kind}?`,
    text: () => `Closing ends the ${kind}.`,
    answers: [
      { id: "end", label: "End it", several: "End them" },
      { id: "keep", label: "Keep it", several: "Keep them" },
    ],
    focused: "cancel",
  };
}
const RUNS = question("programs");

/** A Panel as dockview gives it, noting whether it closed and was shown. */
function panel(id: string) {
  const api = { close: vi.fn(), setActive: vi.fn() };
  return { id, api } as unknown as IDockviewPanel & { api: typeof api };
}

/** A dock holding `panels`, as long as they did not close. */
function dockOf(...panels: ReturnType<typeof panel>[]): DockviewApi {
  return {
    getPanel: (id: string) =>
      panels.find((each) => each.id === id && !each.api.close.mock.calls.length),
  } as unknown as DockviewApi;
}

/** A loss that finds `found` as it closes, and notes the answers given. */
function losing(
  of: ReturnType<typeof panel>,
  found: "closed" | "kept" | "lost",
  { kind = RUNS, may = true }: { kind?: CloseQuestion; may?: boolean } = {},
) {
  const answers: string[] = [];
  const lost: Lost = {
    question: kind,
    key: of.id,
    label: of.id,
    detail: `vim runs in ${of.id}`,
    answer: async (answer) => {
      answers.push(answer);
      return may;
    },
  };
  const closing = vi.fn(async () => (found === "lost" ? lost : found));
  tellingOf(of).setLoss({ closing });
  return { closing, answers };
}

describe("closing a Panel", () => {
  it("closes at once one whose View told no loss, or took its word back", async () => {
    const plain = panel("a");
    closeAsked(dockOf(plain), plain);
    expect(plain.api.close).toHaveBeenCalledOnce();
    const told = panel("b");
    const { closing } = losing(told, "lost");
    expect(holdsLoss(told)).toBe(true);
    tellingOf(told).setLoss(null);
    expect(holdsLoss(told)).toBe(false);
    losing(told, "lost");
    forgetTold(told); // another View shown in it
    closeAsked(dockOf(told), told);
    expect(told.api.close).toHaveBeenCalledOnce();
    expect(closing).not.toHaveBeenCalled();
  });

  it("closes without asking where its View finds nothing to lose, and stays where it keeps it", async () => {
    render(<CloseDialog />);
    const idle = panel("idle");
    const failing = panel("failing");
    losing(idle, "closed");
    losing(failing, "kept");
    const dock = dockOf(idle, failing);
    closeAsked(dock, idle);
    closeAsked(dock, failing);
    await waitFor(() => expect(idle.api.close).toHaveBeenCalledOnce());
    expect(failing.api.close).not.toHaveBeenCalled();
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(idle.api.setActive).not.toHaveBeenCalled(); // not shown, as nothing was asked
  });

  it("asks first where its View would lose something, showing it; Enter takes Cancel", async () => {
    render(<CloseDialog />);
    const busy = panel("api");
    const { answers } = losing(busy, "lost");
    closeAsked(dockOf(busy), busy);
    const dialog = await screen.findByRole("alertdialog", { name: "Close api?" });
    expect(dialog).toHaveTextContent("Close api?vim runs in apiClosing ends the programs.");
    expect(
      within(dialog)
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual(["End it", "Keep it", "Cancel"]);
    expect(busy.api.setActive).toHaveBeenCalledOnce();
    await waitFor(() =>
      expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus(),
    );
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(answers).toEqual([]);
    expect(busy.api.close).not.toHaveBeenCalled();
    closeAsked(dockOf(busy), busy);
    await userEvent.click(await screen.findByRole("button", { name: "Keep it" }));
    await waitFor(() => expect(busy.api.close).toHaveBeenCalledOnce());
    expect(answers).toEqual(["keep"]);
  });

  it("stays where the answer could not be done, e.g. a close refused", async () => {
    render(<CloseDialog />);
    const busy = panel("api");
    const { answers } = losing(busy, "lost", { may: false });
    closeAsked(dockOf(busy), busy);
    await userEvent.click(await screen.findByRole("button", { name: "End it" }));
    await waitFor(() => expect(answers).toEqual(["end"]));
    expect(busy.api.close).not.toHaveBeenCalled();
  });

  it("closes nothing closed meanwhile, e.g. by its View", async () => {
    render(<CloseDialog />);
    const busy = panel("api");
    losing(busy, "lost");
    const dock = { getPanel: () => undefined } as unknown as DockviewApi;
    closeAsked(dock, busy);
    await userEvent.click(await screen.findByRole("button", { name: "Keep it" }));
    await act(() => Promise.resolve());
    expect(busy.api.close).not.toHaveBeenCalled();
  });
});

describe("closing several Panels", () => {
  it("asks once for all of a kind, listing all, its answer applying to each", async () => {
    render(<CloseDialog />);
    const [idle, api, web] = [panel("idle"), panel("api"), panel("web")];
    losing(idle, "closed");
    const first = losing(api, "lost");
    const second = losing(web, "lost");
    const may = mayClose([idle, api, web]);
    const dialog = await screen.findByRole("alertdialog", { name: "Close 2 programs?" });
    expect(
      within(dialog)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual(["api vim runs in api", "web vim runs in web"]);
    expect(
      within(dialog)
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual(["End them", "Keep them", "Cancel"]);
    expect(api.api.setActive).not.toHaveBeenCalled(); // not asked to show
    await userEvent.click(within(dialog).getByRole("button", { name: "End them" }));
    expect(await may).toEqual([idle, api, web]);
    expect([first.answers, second.answers]).toEqual([["end"], ["end"]]);
  });

  it("asks once for each kind, and no further after a Cancel", async () => {
    render(<CloseDialog />);
    const [api, notes, draft] = [panel("api"), panel("notes"), panel("draft")];
    const edits = question("edits");
    const running = losing(api, "lost");
    const unsaved = losing(notes, "lost", { kind: edits });
    losing(draft, "lost", { kind: edits });
    const may = mayClose([api, notes, draft]);
    await userEvent.click(await screen.findByRole("button", { name: "Keep it" }));
    await screen.findByRole("alertdialog", { name: "Close 2 edits?" });
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await may).toEqual([api]);
    expect([running.answers, unsaved.answers]).toEqual([["keep"], []]);
  });
});
