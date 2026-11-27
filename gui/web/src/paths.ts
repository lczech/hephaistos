/** A path as the CLI shows it: under the home directory as `~/…`. */
export function shortPath(path: string, home: string | undefined): string {
  if (!home || home === "/" || !within(path, home)) return path;
  return `~${path.slice(home.length)}`;
}

/** Whether `path` is `directory` or below it. */
export function within(path: string, directory: string): boolean {
  return directory === "/" || path === directory || path.startsWith(`${directory}/`);
}

/** The last part of a path, as `basename` gives it: `rows.ts`, `new` of `src/new/`, `/` of `/`. */
export function basename(path: string): string {
  const trimmed = path.replace(/\/+$/, "");
  if (trimmed === "") return path === "" ? "" : "/";
  return trimmed.slice(trimmed.lastIndexOf("/") + 1);
}

/** A path's directory, with its `/`, and its name: `src/`, `main.py`; a directory's own name ends
 * in `/`. */
export function pathParts(path: string): [string, string] {
  const cut = path.lastIndexOf("/", path.length - 2) + 1;
  return [path.slice(0, cut), path.slice(cut)];
}
