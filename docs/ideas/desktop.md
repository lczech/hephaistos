# Ideas: the Desktop and other applications

## Launchers

Later and unnumbered ([roadmap](../plans/roadmap.md)): open a Checkout in the editor, a Terminal emulator or the file manager.
A systemd Daemon started before login lacks `DISPLAY`, `WAYLAND_DISPLAY` and D-Bus: `systemd-run --user`, the environment of the graphical session, or Electron launching on its own Machine.
From the Explorer (user, 2026-11-06: once the Explorer is finished): row menu entries "Open with default app" (`gio open` or `xdg-open`) and "Open terminal here" (the Terminal emulator of the system).
They need a Server endpoint that writes, run in the graphical session, with an `Origin` check ([daemon](daemon.md#the-server)).
The first action that launches anything is grilled on its own.

## The tray

Deferred to Agents and the inbox: show and hide, open in the browser, start or restart the Daemon, quit.
Decide then whether closing keeps it in the tray, and where notifications come from.
The message box for a link the system cannot open ([window](../design/desktop/desktop.md#the-window)) is to join the notifications of the GUI (errors, warnings, the attention of Agents), once those are designed.
Ubuntu needs the AppIndicator extension.
A thin client of the Server API.

## Caches of the Desktop

Seen 2026-11-13: the user data directory of the Desktop (`desktop/` in the state directory) held 510 MB, nearly all of it the HTTP cache of Chromium (374 MB) and the V8 code cache (129 MB).
Each build of the GUI names its assets anew, and the cache keeps every version, so it grows mostly on the Machine of a developer.
Chromium caps these caches by the free disk space, at hundreds of MB; the GUI comes from localhost, so they gain little.
Cap them lower (`--disk-cache-size`), or clear them when the GUI changes (`session.clearCache()`, `clearCodeCaches()`).

## Testing the start-up

The start-up of the Desktop (one instance per `HEPHAISTOS_HOME`, the label in the title, the saved bounds) could be taken apart from Electron, so that it can be tested, as `guard.ts` was (2026-11-16).

## Addresses on the command line

Agreed 2026-10-15: `hephaistos browse <address>` and `hephaistos desktop open <address>`.
