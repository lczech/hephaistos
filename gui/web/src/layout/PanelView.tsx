import type { IDockviewPanelProps } from "dockview-react";
import { useEffect, useRef, useState } from "react";
import { Boundary } from "../components/Boundary";
import { viewComponent } from "../views";
import { type Address, asAddress, type Params } from "../views/address";
import { KeyTargetContext, type NoteKeyTarget } from "../views/keys";
import { type Opening, OpenViewContext } from "../views/opening";
import { noteKeyTarget, noteTyped, openView, PREVIEW, shownCount } from "./dock";
import { useFocusing } from "./focusing";
import styles from "./layout.module.css";
import { setTooltip } from "./tooltips";
import { useSideButtons } from "./visits";

/**
 * A Panel's content: the View its parameters name, kept from failing the other Panels. Built once
 * its tab is first shown, so a View never looked at costs nothing, e.g. a Diff asks for no files;
 * from then on kept, drawn while hidden (dockview's `always`): its scroll positions stay, and it
 * shows again at once, e.g. all of a Diff's lines. Another View shown in it, e.g. a preview
 * replaced, is built anew (`showIn`); a View changing itself is kept. Drawn over its Group, not
 * in it, it is known by its Panel, never by where its elements are: where keys go in it, and its
 * Group, for the mouse's side buttons. As it becomes active or shown, the focus goes into its View,
 * where its View says (`focusWith`), by `useFocusing`, a workaround kept.
 */
export function PanelView({ api, containerApi, params }: IDockviewPanelProps) {
  const [shown, setShown] = useState(api.isVisible);
  useEffect(() => {
    if (shown) return;
    if (api.isVisible) return setShown(true);
    const visible = api.onDidVisibilityChange(({ isVisible }) => {
      if (isVisible) setShown(true);
    });
    return () => visible.dispose();
  }, [api, shown]);
  const address = asAddress(params);
  const name = address?.kind;
  // Changing a preview keeps it. dockview merges what is given, leaving out what is undefined.
  const setParams = (changed: Params, typed = false) => {
    noteTyped({ api }, typed);
    api.updateParameters({ kind: name, params: changed, [PREVIEW]: undefined });
  };
  const setFragment = (changed: Params, typed = false) => {
    noteTyped({ api }, typed);
    const fragment = Object.keys(changed).length > 0 ? changed : undefined;
    api.updateParameters({ fragment, [PREVIEW]: undefined });
  };
  const endTyping = () => noteTyped({ api }, false);
  const setTitle = (title: string) => api.setTitle(title);
  const setTabTooltip = (text: string | undefined) => setTooltip(api.id, text);
  useEffect(() => () => setTooltip(api.id, undefined), [api.id]);
  const open = (other: Address, opening?: Opening) =>
    openView(containerApi, other, opening, api.group);
  const noteTarget: NoteKeyTarget = (target, element) => noteKeyTarget(api.id, target, element);
  const sideButtons = useSideButtons(() => api.group);
  const content = useRef<HTMLDivElement>(null);
  const focusWith = useFocusing(api, content);
  const View = address && viewComponent(address.kind);
  if (!shown) return null;
  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: the mouse's side buttons; Alt+←/→ by keyboard
    <div ref={content} className={styles.panel} onMouseUp={sideButtons}>
      {address && View ? (
        <Boundary key={shownCount({ api })}>
          <OpenViewContext value={open}>
            <KeyTargetContext value={noteTarget}>
              <View
                params={address.params}
                setParams={setParams}
                fragment={address.fragment ?? {}}
                setFragment={setFragment}
                endTyping={endTyping}
                setTitle={setTitle}
                setTooltip={setTabTooltip}
                close={() => api.close()}
                focusWith={focusWith}
              />
            </KeyTargetContext>
          </OpenViewContext>
        </Boundary>
      ) : (
        <p className={styles.gone}>This view no longer exists; close its tab.</p>
      )}
    </div>
  );
}
