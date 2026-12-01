// Following the token file of the Daemon: a renewed token is a new link to load.

import { basename, dirname } from "node:path";

/** How the file is watched and read: Node's, or stand-ins. */
export interface Watching {
  watch: (directory: string, listener: (event: string, name: string | null) => void) => unknown;
  read: (path: string) => string | null;
}

/**
 * Calls `changed` once its text changed. Watched by its directory, as a file written anew is
 * another file. Read at once: hephaistos writes it whole before renaming or linking it into place.
 */
export function followToken(file: string, changed: () => void, { watch, read }: Watching): void {
  let last = read(file);
  try {
    watch(dirname(file), (_event, name) => {
      // Node may give no name (`filename` of `fs.watch`): then the token may have changed too.
      if (name !== null && name !== basename(file)) return;
      const current = read(file);
      if (current === last) return;
      last = current;
      changed();
    });
  } catch {
    // No data directory yet: `hephaistos setup` makes it, and then the Desktop starts anew.
  }
}
