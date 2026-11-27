# GUI checks

Scripts for checking the GUI where it shows: in headless Chrome and in the Desktop, against a scratch Daemon.
Each script says in its first lines what it does, and its arguments and environment.
Run them from the root of the checkout, outside Claude Code's sandbox, with the Node of the venv (`.venv/bin/node`), which has the WebSocket they use.

## Which check for what

- Logic and rendering in jsdom: Vitest, as usual.
- What only a browser lays out: browser tests (`*.browser.test.tsx`, in Chromium, Firefox and WebKit), `uv run npm --prefix gui exec -- vitest run --root gui --project browser [filter] [--browser.name=chromium]`.
  For a measurement, a throwaway `*.browser.test.tsx` that prints it (`--silent=false`) is quicker than steps for `cdp.mjs`.
- How a View looks and behaves in the real app: headless Chrome against a scratch Daemon, `cdp.mjs`.
- The window of the Desktop and its keys: `desktop.mjs`.
- Before and after a change to styles: `steps_tour.mjs`.
- After upgrading `@pierre/diffs`: `steps_flicker.mjs`, which should show one `scrollHeight` across positions.
- After a change to components or hooks: `compiled_caches.cjs`, below.
- For the user to look at the GUI of a worktree: `scripts/worktree_gui.sh` ([how](../../docs/development.md#a-worktrees-gui)).

## A scratch home

`scripts/scratch_daemon.sh` runs a Daemon of this checkout on a scratch `HEPHAISTOS_HOME`, on port 8299, its Watcher passing only on request.
A branch with another schema needs a scratch home of its own, as does a second session: `SCRATCH_HOME=<home> SCRATCH_PORT=8297 scripts/scratch_daemon.sh start`.
After migrating its database (`scripts/migrate_db.py`), restart it: one that runs keeps the old schema hash.

Register repositories in it with the hephaistos of this checkout:

```sh
export HEPHAISTOS_HOME=<home>
.venv/bin/hephaistos clone register <path> --repo <name> --yes  # or `scan <directory>`
.venv/bin/hephaistos clone list --json                           # the IDs of the Clones, for CLONE
```

Register clones made for checking, e.g. by `git clone` into a directory of their own, with pushing disabled, never checkouts where other sessions work.
Config files for the scratch home go in `<home>/`.
A broken config file stops a Daemon from starting, so break one only after it started.

## Headless Chrome

Build the GUI first (`uv run npm --prefix gui run build`): the Server serves `gui/web/dist/`.
The URL of the GUI, with its token, is `HEPHAISTOS_HOME=<home> .venv/bin/hephaistos daemon token --url`.

```sh
.venv/bin/node scripts/gui_check/cdp.mjs "$url" scripts/gui_check/steps_align.mjs <outdir> dark
```

The steps of a check are a module whose default export takes the browser; `steps_*.mjs` are examples to copy: `steps_align.mjs` measures icons against the capitals of their text, `steps_status.mjs` reads the clipboard.
A Vite dev server started inside the sandbox cannot be reached from a Chrome outside it.

Pitfalls:

- `go()` to a URL that differs only after `#`, as in `#token=`, does not reload: use `eval("location.reload()")`.
- `localStorage.clear()` drops the token: remove only `hephaistos.layout`. A Layout can be seeded with `localStorage.setItem` and a reload, as `steps_tour.mjs` does.
- `.click()` of a script does not focus: drive pickers and focus by real input (`Input.dispatchMouseEvent`, `Input.dispatchKeyEvent`, `Input.insertText`).
  The clipboard needs that focus, and `Browser.grantPermissions` to read it back, as in `steps_status.mjs`.

## The Desktop

`HEPHAISTOS_HOME=<home> .venv/bin/node scripts/gui_check/desktop.mjs <steps.mjs> <outdir>` runs Electron headless, with the environment that `desktop open` sets.
The key events of the DevTools protocol skip `before-input-event`: `windowKey` sends a key as the window receives it.
The AppArmor profile of VS Code allows user namespaces; `aa-exec -p unconfined -- …` reproduces the case of the launcher.

## Before and after

`steps_tour.mjs` shoots every View in pairs, in two lines, with hovers, menus and a picker.
Run it before and after a change to styles, into two directories, and compare the shots with `compare -metric AE -fuzz 3%` of ImageMagick, plus crops side by side (`montage`); times and the working tree differ between runs anyway.

`compiled_caches.cjs` compares the memo caches of the React Compiler per function with HEAD.
The compiler can memoize nothing without a word, e.g. for an object passed to a function it does not know, which only `compiled.test.tsx` catches, for the Views it lists.
