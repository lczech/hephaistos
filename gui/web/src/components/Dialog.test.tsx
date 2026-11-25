import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Button } from "react-aria-components";
import { describe, expect, it, vi } from "vitest";
import { Dialog } from "./Dialog";

function Asking({ isOpen = true, onCancel = () => {} }) {
  return (
    <>
      <button type="button">Behind</button>
      <Dialog
        isOpen={isOpen}
        title="Go on?"
        onCancel={onCancel}
        buttons={
          <>
            <Button autoFocus>Yes</Button>
            <Button>No</Button>
          </>
        }
      >
        <p>It cannot be undone.</p>
      </Dialog>
    </>
  );
}

describe("a dialog", () => {
  it("asks by its title, says what it holds, and offers the buttons given", () => {
    render(<Asking />);
    const dialog = screen.getByRole("alertdialog", { name: "Go on?" });
    expect(dialog).toHaveTextContent("Go on?It cannot be undone.YesNo");
    // Behind the modal, hidden from the tree of accessibility meanwhile.
    expect(screen.queryByRole("button", { name: "Behind" })).toBeNull();
  });

  it("keeps the focus within, from the button given it first", async () => {
    render(<Asking />);
    const yes = screen.getByRole("button", { name: "Yes" });
    await waitFor(() => expect(yes).toHaveFocus());
    await userEvent.tab();
    expect(screen.getByRole("button", { name: "No" })).toHaveFocus();
    await userEvent.tab();
    expect(yes).toHaveFocus();
  });

  it("cancels on Escape, but not on a click outside, which leaves it the focus", async () => {
    const cancelled = vi.fn();
    render(<Asking onCancel={cancelled} />);
    const yes = screen.getByRole("button", { name: "Yes" });
    await waitFor(() => expect(yes).toHaveFocus());
    const modal = screen.getByRole("alertdialog").parentElement as HTMLElement;
    await userEvent.click(modal.parentElement as HTMLElement); // the dimmed page
    expect(cancelled).not.toHaveBeenCalled();
    // Back within, so that keys run nothing behind it.
    await waitFor(() => expect(yes).toHaveFocus());
    await userEvent.keyboard("{Escape}");
    expect(cancelled).toHaveBeenCalledOnce();
  });

  it("shows nothing while closed", () => {
    render(<Asking isOpen={false} />);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.getByRole("button", { name: "Behind" })).toBeInTheDocument();
  });
});
