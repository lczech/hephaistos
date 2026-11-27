import { type RefObject, useLayoutEffect, useState } from "react";

/** The height of an element as drawn, following it as it changes, while `follow`; 0 until
 * measured. */
export function useHeight(ref: RefObject<HTMLElement | null>, follow = true): number {
  const [height, setHeight] = useState(0);
  useLayoutEffect(() => {
    const element = ref.current;
    if (element === null || !follow) return;
    setHeight(element.getBoundingClientRect().height);
    const observer = new ResizeObserver(([entry]) => {
      if (entry) setHeight(entry.contentRect.height);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref, follow]);
  return height;
}
