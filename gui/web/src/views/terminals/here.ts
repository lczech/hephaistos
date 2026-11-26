import { useTerminalActions } from "../../api/queries";
import { notify } from "../../notice";
import { type Opening, useOpenView } from "../opening";

/**
 * A Terminal here: makes a new Terminal in a directory, then opens its Terminal View, where the
 * click asked, as a link opens its View (`clickOpening`).
 */
export function useTerminalHere(): (directory: string, opening?: Opening) => void {
  const { create } = useTerminalActions();
  const openView = useOpenView();
  return (directory, opening) =>
    create.mutate(
      { directory },
      {
        onSuccess: (terminal) =>
          openView({ kind: "terminal", params: { id: terminal.id } }, opening),
        onError: (error) => notify(`Could not open a terminal here: ${error.message}`),
      },
    );
}
