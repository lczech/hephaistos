import { useAtom } from "@tanstack/react-store";
import type { Column, ReactTable, RowData } from "@tanstack/react-table";
import { ArrowLeft, ArrowRight, Check } from "lucide-react";
import { MenuItem, MenuSection, Separator } from "react-aria-components";
import { ContextMenu, type MenuPlace } from "../ContextMenu";
import popover from "../popover.module.css";
import styles from "./ColumnsMenu.module.css";
import { arrangedOrder, movable, movedPast } from "./columns";
import { columnOrder, hiddenColumns, hiddenOf, resetLook } from "./kept";
import type { ListFeatures } from "./table";

interface Props<TData extends RowData> {
  table: ReactTable<ListFeatures, TData>;
  clicked: string | undefined; // the column whose header was clicked, if one to arrange
  at: MenuPlace; // where it was asked for
  onElsewhere: (x: number, y: number) => boolean; // a right-click elsewhere: true if over the header
  onClose: () => void;
}

/**
 * A list's columns, as kept for its kind of View: those shown ticked, those that must show
 * greyed out, saying why; the one clicked moved left or right; and all as at first again, its
 * layout too.
 */
export function ColumnsMenu<TData extends RowData>({
  table,
  clicked,
  at,
  onElsewhere,
  onClose,
}: Props<TData>) {
  const kind = table.options.meta?.kind ?? "";
  const [kept, setHidden] = useAtom(hiddenColumns(kind));
  const hidden = hiddenOf(kept, table.options.columns);
  const [moved, setMoved] = useAtom(columnOrder(kind));
  const columns = arrangedOrder(table.options.columns, moved).flatMap((id) => {
    const column = table.getColumn(id);
    return column ? [column] : [];
  });
  const order = columns.map((column) => column.id);
  const shown = new Set(columns.filter((column) => column.getIsVisible()).map(({ id }) => id));
  const reasons = new Map(
    columns.flatMap((column) => {
      const reason = mustShow(column, shown);
      return reason === undefined ? [] : [[column.id, reason]];
    }),
  );
  const choose = (chosen: "all" | Set<unknown>) => {
    if (chosen === "all") return;
    const listed = new Set(order);
    setHidden([
      ...hidden.filter((id) => !listed.has(id) || reasons.has(id)), // as they were
      ...order.filter((id) => !reasons.has(id) && !chosen.has(id)),
    ]);
  };
  const name = clicked && table.getColumn(clicked)?.columnDef.header;
  const moving = new Set(
    [...shown].filter((id) => {
      const def = table.getColumn(id)?.columnDef;
      return def !== undefined && movable(def);
    }),
  );
  const moves = ([-1, 1] as const).map((step) => ({
    step,
    order:
      clicked === undefined || !moving.has(clicked)
        ? undefined
        : movedPast(order, clicked, step, moving),
    Icon: step < 0 ? ArrowLeft : ArrowRight,
    label: `Move "${name}" ${step < 0 ? "left" : "right"}`,
  }));
  return (
    <ContextMenu at={at} label="Columns" onClose={onClose} onElsewhere={onElsewhere}>
      <MenuSection
        aria-label="Columns shown"
        selectionMode="multiple"
        selectedKeys={shown}
        onSelectionChange={choose}
        shouldCloseOnSelect={false}
      >
        {columns.map((column) => (
          <MenuItem
            key={column.id}
            id={column.id}
            className={styles.item}
            isDisabled={reasons.has(column.id)}
            textValue={column.columnDef.header as string}
          >
            {/* Its own tooltip: React Aria's items take none. */}
            <span className={styles.label} title={reasons.get(column.id)}>
              <Check className={styles.tick} aria-hidden="true" />
              {column.columnDef.header as string}
            </span>
          </MenuItem>
        ))}
      </MenuSection>
      <Separator className={popover.separator} />
      {typeof name === "string" && (
        <MenuSection className={styles.moves} aria-label={`Move "${name}"`}>
          {moves.map(({ step, order, Icon, label }) => (
            <MenuItem
              key={step}
              id={step}
              className={styles.item}
              aria-label={label}
              isDisabled={order === undefined}
              shouldCloseOnSelect={false}
              onAction={() => order && setMoved(order)}
            >
              <span className={styles.label} title={label}>
                <Icon aria-hidden="true" />
              </span>
            </MenuItem>
          ))}
        </MenuSection>
      )}
      <MenuItem className={styles.item} onAction={() => resetLook(kind)}>
        <span className={styles.label}>Reset columns</span>
      </MenuItem>
    </ContextMenu>
  );
}

/** Why a column cannot be hidden now, if so. */
function mustShow<TData extends RowData>(
  column: Column<ListFeatures, TData>,
  shown: Set<string>,
): string | undefined {
  if (column.columnDef.meta?.identifies) return "Always shown: it says what a row is";
  if (column.getIsFiltered()) return "Shown while filtered by it: clear its filter first";
  if (column.getIsSorted()) return "Shown while sorted by it: sort by another column first";
  if (shown.size === 1 && shown.has(column.id)) return "The only column shown";
  return undefined;
}
