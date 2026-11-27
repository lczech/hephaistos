// What a real browser drew, for tests in one: where an element is, and what highlights mark.

/** Where an element is drawn; it must be there. */
export function box(element: Element | null | undefined): DOMRect {
  if (!element) throw new Error("not shown");
  return element.getBoundingClientRect();
}

/** The text of what a highlight of the page marks, e.g. the matches of Find. */
export function marked(name: string): string[] {
  return [...(CSS.highlights.get(name) ?? [])].map((range) => (range as Range).toString());
}
