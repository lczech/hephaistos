import type { Schemas } from "../../api/client";
import { Ago } from "../../components/Ago";
import { Chevron } from "../../components/list/List";
import { listColumnHelper } from "../../components/list/table";
import { TextIcon } from "../../components/TextIcon";
import { shortPath } from "../../paths";
import { STATUS_ICONS, statusOf, statusText } from "./status";
import styles from "./TerminalsView.module.css";

type Terminal = Schemas["TerminalJson"];

const column = listColumnHelper<Terminal>();

/** Where a Terminal is: its last current directory, else where it started. */
export function whereText(terminal: Terminal, home: string | undefined): string {
  return shortPath(terminal.current_directory ?? terminal.directory, home);
}

/** The Terminals list's columns; the status filter is the View's `status` parameter. */
export const columns = column.columns([
  column.display({
    id: "square",
    cell: Chevron,
    enableResizing: false,
    meta: { width: "var(--square)" },
  }),
  column.display({
    id: "name",
    header: "name",
    size: 160,
    meta: { identifies: true },
    cell: ({ row }) => row.original.name,
  }),
  column.display({
    id: "status",
    header: "status",
    size: 200,
    meta: { second: true, filter: { param: "status" } },
    cell: ({ row }) => (
      <span title={statusText(row.original)}>
        <TextIcon icon={STATUS_ICONS[statusOf(row.original)]} className={styles.icon} />
        {statusText(row.original)}
      </span>
    ),
  }),
  column.display({
    id: "directory",
    header: "directory",
    size: 280,
    cell: ({ row, table }) => {
      const where = whereText(row.original, table.options.meta?.home);
      return <span title={row.original.current_directory ?? row.original.directory}>{where}</span>;
    },
  }),
  column.display({
    id: "active",
    header: "active",
    size: 88,
    meta: {
      second: true,
      figures: true,
      align: "right",
      description: "When its program last wrote, or a key reached it",
    },
    cell: ({ row, table }) => <Ago at={row.original.active_at} now={table.options.meta?.now} />,
  }),
]);
