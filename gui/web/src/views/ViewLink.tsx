import type { LucideIcon } from "lucide-react";
import type { Address } from "./address";
import { familyClass, familyIcon } from "./families";
import { viewIcon, viewKind } from "./kinds";
import { clickOpening, type Opening, useOpenView } from "./opening";
import styles from "./ViewLink.module.css";

interface LookProps {
  label: string; // what it shows: `The log of the Daemon`
  named?: boolean; // the name of the kind after its icon, where there is room: `Log`
  quiet?: boolean; // greyed out, when what it shows needs no look, e.g. no changes
  note?: string; // after the label in its tooltip: `no changes`
}

interface Props extends LookProps {
  address: Address;
  icon?: LucideIcon; // instead of the icon of the kind
}

/**
 * A button with an icon, in the colour of the family of a kind, that opens what it shows as a
 * link opens a View: in its Group, or beside it by the middle button or Alt (`clickOpening`).
 */
export function LinkButton({
  kind,
  icon: Icon,
  label,
  named = false,
  quiet,
  note,
  onOpen,
}: LookProps & {
  kind: string;
  icon: LucideIcon | undefined;
  onOpen: (opening: Opening) => void;
}) {
  return (
    <button
      type="button"
      className={[styles.link, named && styles.named, quiet && styles.quiet, familyClass(kind)]
        .filter(Boolean)
        .join(" ")}
      onClick={(event) => onOpen(clickOpening(event))}
      onAuxClick={(event) => event.button === 1 && onOpen(clickOpening(event))}
      title={note === undefined ? label : `${label}: ${note}`}
      aria-label={label}
    >
      {Icon ? <Icon className={familyIcon} aria-hidden="true" /> : "→"}
      {named && viewKind(kind)?.name}
    </button>
  );
}

/**
 * A button with a kind's icon, in its family's colour, that shows a View, as a preview: in its
 * Group, or beside it by the middle button or Alt.
 */
export function ViewLink({ address, icon, ...look }: Props) {
  const open = useOpenView();
  return (
    <LinkButton
      {...look}
      kind={address.kind}
      icon={icon ?? viewIcon(address)}
      onOpen={(opening) => open(address, opening)}
    />
  );
}

/** The room of a link a row lacks, so that the links before it stay where they are in others. */
export function LinkSpace() {
  return (
    <span className={`${styles.link} ${styles.space}`} aria-hidden="true">
      <svg />
    </span>
  );
}
