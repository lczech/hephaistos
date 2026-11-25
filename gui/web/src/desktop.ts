// What the Desktop gives the page beyond what a browser does, by its preload script. A browser has
// none, so the page asks whether it is there.

import type { HephaistosDesktop } from "../../desktop/src/exposed";

export type { HephaistosDesktop };

declare global {
  interface Window {
    hephaistosDesktop?: HephaistosDesktop;
  }
}
