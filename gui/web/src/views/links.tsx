// What a button of a row or a bar opens, a View or a new Terminal in a directory, as one value,
// so that the buttons of a row and its menu come from the same list and cannot differ.

import { Copy } from "lucide-react";
import type { RowAction } from "../components/list/RowMenu";
import { SquareTerminalPlus } from "../drawnIcons";
import type { Address } from "./address";
import { viewIconClass } from "./families";
import { viewIcon } from "./kinds";
import type { OpenView } from "./opening";
import { useTerminalHere } from "./terminals/here";
import { LinkButton, ViewLink } from "./ViewLink";

/** A button opening a View, or a new Terminal in a directory; `name` labels it in a menu. */
export type Link = {
  id: string;
  name: string; // in a menu: `History`
  label: string; // its tooltip and accessible name: `Commit history of main`
  quiet?: boolean;
  note?: string;
} & ({ address: Address } | { directory: string });

/** A new Terminal in a directory, by its button, its menu entry "Terminal". */
export function terminalLink(directory: string, name: string): Link {
  return { id: "terminal", name: "Terminal", label: `New terminal in ${name}`, directory };
}

/** The button of a Link: a ViewLink, or the same button making a new Terminal. */
export function LinkOf({ link }: { link: Link }) {
  const { label, quiet, note } = link;
  if ("address" in link) {
    return <ViewLink address={link.address} label={label} quiet={quiet} note={note} />;
  }
  return <TerminalLink directory={link.directory} label={label} />;
}

/** A button making a new Terminal in a directory, then opening it as a link opens a View. */
export function TerminalLink({ directory, label }: { directory: string; label: string }) {
  const terminalHere = useTerminalHere();
  return (
    <LinkButton
      kind="terminal"
      icon={SquareTerminalPlus}
      label={label}
      onOpen={(opening) => terminalHere(directory, opening)}
    />
  );
}

/** What opens Links from a menu: Views as previews, new Terminals in the current Group. */
export interface Openers {
  openView: OpenView;
  terminalHere: (directory: string) => void;
}

/** A Link in a menu, by its name after its icon, in the colour of its family. */
export function linkAction(link: Link, { openView, terminalHere }: Openers): RowAction {
  if ("address" in link) {
    const { address } = link;
    return {
      id: link.id,
      label: link.name,
      icon: viewIcon(address) ?? Copy,
      iconClass: viewIconClass(address.kind),
      onAction: () => openView(address, { preview: true }),
    };
  }
  const { directory } = link;
  return {
    id: link.id,
    label: link.name,
    icon: SquareTerminalPlus,
    iconClass: viewIconClass("terminal"),
    onAction: () => terminalHere(directory),
  };
}
