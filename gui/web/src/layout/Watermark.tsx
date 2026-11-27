import type { DockviewApi, IWatermarkPanelProps } from "dockview-react";
import { useSyncExternalStore } from "react";
import { TextIcon } from "../components/TextIcon";
import { viewIconClass } from "../views/families";
import { AT_HAND, KINDS } from "../views/kinds";
import { openView } from "./dock";
import styles from "./layout.module.css";
import { useSideButtons } from "./visits";

/** How many Groups there are, following them as they come and go. */
function useGroupCount(api: DockviewApi): number {
  const subscribe = (changed: () => void) => {
    const added = api.onDidAddGroup(changed);
    const removed = api.onDidRemoveGroup(changed);
    return () => {
      added.dispose();
      removed.dispose();
    };
  };
  return useSyncExternalStore(subscribe, () => api.groups.length);
}

/**
 * What an empty Group shows, its watermark as dockview names it: Views at hand to open in it, and,
 * unless it is the last, closing it.
 */
export function Watermark({ containerApi, group }: IWatermarkPanelProps) {
  const groups = useGroupCount(containerApi);
  const sideButtons = useSideButtons(() => group);
  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: the mouse's side buttons; Alt+←/→ by keyboard
    <div className={styles.watermark} onMouseUp={sideButtons}>
      <p>Open a view:</p>
      <ul className={styles.views}>
        {AT_HAND.map((kind) => {
          const { name, icon } = KINDS[kind];
          return (
            <li key={kind}>
              <button
                type="button"
                className={styles.choice}
                onClick={() => openView(containerApi, { kind, params: {} }, {}, group)}
              >
                <TextIcon icon={icon} className={viewIconClass(kind)} />
                {name}
              </button>
            </li>
          );
        })}
      </ul>
      {group && groups > 1 && (
        <button type="button" className={styles.close} onClick={() => group.api.close()}>
          Close this group
        </button>
      )}
    </div>
  );
}
