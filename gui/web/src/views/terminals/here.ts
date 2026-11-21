import { useTerminalActions } from "../../api/queries";
import { notify } from "../../notice";
import { useOpenView } from "../opening";

/** "Terminal here": makes a new Terminal in a directory, then opens its Terminal View. */
export function useTerminalHere(): (directory: string) => void {
  const { create } = useTerminalActions();
  const openView = useOpenView();
  return (directory) =>
    create.mutate(
      { directory },
      {
        onSuccess: (terminal) => openView({ kind: "terminal", params: { id: terminal.id } }),
        onError: (error) => notify(`Could not open a terminal here: ${error.message}`),
      },
    );
}
