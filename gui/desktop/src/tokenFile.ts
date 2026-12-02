// Following the token file of the Daemon: a renewed token is a new link to load.

import { basename, dirname } from "node:path";

/** What follows of a watch: its `error` event, as of `fs.FSWatcher` of Node. */
export interface Watcher {
  on: (event: "error", listener: (error: Error) => void) => unknown;
}

/** How the file is watched and read: Node's, or stand-ins; and where a stopped watch is told. */
export interface Watching {
  watch: (directory: string, listener: (event: string, name: string | null) => void) => Watcher;
  read: (path: string) => string | null;
  stopped: (error: Error) => void;
}

/**
 * Calls `changed` once its text changed. Watched by its directory, as a file written anew is
 * another file. Read at once: hephaistos writes it whole before renaming or linking it into place.
 */
export function followToken(
  file: string,
  changed: () => void,
  { watch, read, stopped }: Watching,
): void {
  let last = read(file);
  let watcher: Watcher;
  try {
    watcher = watch(dirname(file), (_event, name) => {
      // Node may give no name (`filename` of `fs.watch`): then the token may have changed too.
      if (name !== null && name !== basename(file)) return;
      const current = read(file);
      if (current === last) return;
      last = current;
      changed();
    });
  } catch (error) {
    // No data directory yet: `hephaistos setup` makes it, and then the Desktop starts anew.
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return;
    // Any other failure to start the watch, e.g. ENOSPC at the limit of inotify watches.
    stopped(error as Error);
    return;
  }
  // Node closed the watch before its `error` event, so the watch ends here.
  watcher.on("error", stopped);
}
