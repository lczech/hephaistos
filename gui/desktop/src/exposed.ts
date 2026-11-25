// What the preload script gives the page (`preload.cts`), as both see it: one object of named
// functions, `window.hephaistosDesktop`; the GUI declares it there (`gui/web/src/desktop.ts`).

/** The functions of the Desktop for its page. */
export interface HephaistosDesktop {
  /** The path of a file, e.g. one dropped; "" for one not on disk, e.g. made by the page. */
  pathForFile(file: File): string;
}
