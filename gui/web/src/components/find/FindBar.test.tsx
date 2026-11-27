import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { FindBar, TYPING_PAUSE } from "./FindBar";
import type { FindQuery } from "./pattern";

const query = { text: "a", matchCase: false, wholeWord: false, regex: false };

function bar(busy: boolean) {
  return (
    <FindBar
      label="Find"
      query={query}
      onChange={() => {}}
      onTypingEnd={() => {}}
      finding={{ matches: [{ line: 0, start: 0, end: 1 }], more: false, busy: false, in: ["a"] }}
      count={1}
      current={0}
      onStep={() => {}}
      onClose={() => {}}
      busy={busy}
      note={{ text: "timed out after 10 s", title: "why" }}
    />
  );
}

describe("the find row", () => {
  it("says it searches until something is found, and when there are more", () => {
    const props = { label: "Find", query, onChange: () => {}, onTypingEnd: () => {}, current: 0 };
    const more = { onStep: () => {}, onClose: () => {} };
    const { rerender } = render(
      <FindBar {...props} {...more} finding={{ busy: true }} count={0} />,
    );
    expect(screen.getByText("Searching…")).toBeInTheDocument();
    const matches = Array.from({ length: 3 }, (_, line) => ({ line, start: 0, end: 1 }));
    const found = { matches, more: true, busy: false, in: ["a", "a", "a"] };
    rerender(<FindBar {...props} {...more} finding={found} count={3} />);
    expect(screen.getByText("1 of 3+")).toBeInTheDocument();
  });

  it("steps once on Enter on its next button", async () => {
    const onStep = vi.fn();
    render(
      <FindBar
        label="Find"
        query={query}
        onChange={() => {}}
        onTypingEnd={() => {}}
        finding={{ matches: [{ line: 0, start: 0, end: 1 }], more: false, busy: false, in: ["a"] }}
        count={1}
        current={0}
        onStep={onStep}
        onClose={() => {}}
      />,
    );
    screen.getByRole("button", { name: "Next match" }).focus();
    await userEvent.keyboard("{Enter}");
    expect(onStep.mock.calls).toEqual([[1]]);
  });

  it("turns its search icon while busy, and says why there may be more", () => {
    const { container, rerender } = render(bar(false));
    const search = container.querySelector("search") as HTMLElement; // jsdom knows no role for it
    expect(search.querySelector(".lucide-loader-circle")).toBeNull();
    expect(screen.getByText("1 of 1; timed out after 10 s")).toHaveAttribute("title", "why");
    rerender(bar(true));
    expect(search).toHaveAttribute("data-busy");
    expect(search.querySelector(".lucide-loader-circle")).not.toBeNull();
  });
});

/** The row as a View holds it: its query changed only as the row passes it on. */
function Held({
  query,
  onChange,
  onStep,
  onTypingEnd = () => {},
}: {
  query: FindQuery;
  onChange: (query: FindQuery, typing: boolean) => void;
  onStep: () => void;
  onTypingEnd?: () => void;
}) {
  return (
    <FindBar
      label="Find"
      query={query}
      onChange={onChange}
      onTypingEnd={onTypingEnd}
      finding={undefined}
      count={0}
      current={0}
      onStep={onStep}
      onClose={() => {}}
    />
  );
}

describe("what is typed in the find row", () => {
  const empty = { ...query, text: "" };

  it("goes to the View once typing pauses, all of it at once", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const onChange = vi.fn();
      render(<Held query={empty} onChange={onChange} onStep={() => {}} />);
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      await user.type(screen.getByRole("textbox", { name: "Find" }), "abc");
      expect(screen.getByRole("textbox", { name: "Find" })).toHaveValue("abc"); // at once
      expect(onChange).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(TYPING_PAUSE));
      expect(onChange.mock.calls).toEqual([[{ ...empty, text: "abc" }, true]]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("goes at once on Enter, which then looks for it rather than stepping", async () => {
    const [onChange, onStep] = [vi.fn(), vi.fn()];
    render(<Held query={empty} onChange={onChange} onStep={onStep} />);
    await userEvent.type(screen.getByRole("textbox", { name: "Find" }), "ab{Enter}");
    expect(onChange).toHaveBeenCalledWith({ ...empty, text: "ab" }, true);
    expect(onStep).not.toHaveBeenCalled();
  });

  it("goes at once on leaving the field, ending the typing", async () => {
    const [onChange, onTypingEnd] = [vi.fn(), vi.fn()];
    render(<Held query={empty} onChange={onChange} onStep={() => {}} onTypingEnd={onTypingEnd} />);
    await userEvent.type(screen.getByRole("textbox", { name: "Find" }), "ab");
    await userEvent.tab();
    expect(onChange.mock.calls).toEqual([[{ ...empty, text: "ab" }, true]]);
    expect(onTypingEnd).toHaveBeenCalledTimes(1);
  });

  it("goes at once with an option turned on, not as typing", async () => {
    const onChange = vi.fn();
    render(<Held query={empty} onChange={onChange} onStep={() => {}} />);
    await userEvent.type(screen.getByRole("textbox", { name: "Find" }), "ab");
    await userEvent.click(screen.getByRole("button", { name: "Match case" }));
    // Not necessarily last: the pause may pass on the text too, the query here not changing.
    expect(onChange).toHaveBeenCalledWith({ ...empty, text: "ab", matchCase: true }, false);
  });

  it("keeps a key typed before the View has the text passed on", async () => {
    const { rerender } = render(<Held query={empty} onChange={() => {}} onStep={() => {}} />);
    const field = screen.getByRole("textbox", { name: "Find" });
    await userEvent.type(field, "ab{Enter}c"); // "ab" passed on, the View not drawn again yet
    rerender(<Held query={{ ...empty, text: "ab" }} onChange={() => {}} onStep={() => {}} />);
    expect(field).toHaveValue("abc");
  });

  it("gives way to a text the View has otherwise, e.g. going back", async () => {
    const { rerender } = render(<Held query={empty} onChange={() => {}} onStep={() => {}} />);
    await userEvent.type(screen.getByRole("textbox", { name: "Find" }), "ab");
    rerender(<Held query={{ ...empty, text: "x" }} onChange={() => {}} onStep={() => {}} />);
    expect(screen.getByRole("textbox", { name: "Find" })).toHaveValue("x");
  });
});
