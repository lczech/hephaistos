# Desktop

How the Desktop loads the GUI, what its window allows, and what it installs ([ADR 002](../../decisions/002-technology-stack.md)).
Its code is in two places: `src/hephaistos/desktop/` starts it and installs what it needs; `gui/desktop/` is Electron's main process around `gui/web/`.

## Loading the GUI

The Desktop loads the GUI from this Machine's Server through `hephaistos daemon token --url`, as a browser would.
It never loads a copy of its own, so the token, the Content-Security-Policy and the Server's checks apply unchanged ([Server](../daemon/server.md)).
When the Server cannot be reached, it starts the installed Daemon through systemd, saying why meanwhile, and gives its Server 10 s to listen.
A load of the Server that fails, e.g. a reload once the Daemon stopped, starts over the same way, but not sooner than 5 s after the GUI last loaded, so that a page that keeps failing starts no hephaistos process after another.
Meanwhile it says why; an attempt already under way, e.g. after a renewed token, goes on instead.
It counts these times by the monotonic clock (`performance.now`), so that setting the wall clock, e.g. by NTP, lengthens or shortens none.
It follows a renewed token by watching its file, through its directory (`fs.watch` of Node), as a token written anew is another file.
It reads the token again for a change of that file, and for one of no name given, which Node documents as possible.
It reads it at once: hephaistos puts it in place only written whole ([token](../daemon/server.md#token)).
An error of the watch, after which Node has closed it, goes to the log of the Desktop: a renewed token then takes effect once the Desktop starts again.

## The window

The page stays on the Server, whether it navigates or a response redirects it (`will-navigate` and `will-redirect` of Electron); other web pages open in the browser.
A link that the system cannot open there (`shell.openExternal` of Electron rejects, e.g. with no browser set) is shown in a message box of the window, an error naming the link and the reason Electron gives (`dialog.showMessageBox`), and goes to the log of the Desktop.
Neither shows the credentials of the link or a `token` of its query or fragment: the link is parsed by `URL` and shown redacted wherever it appears, or as "a link that could not be read" where `URL` cannot read it (`gui/shared/redaction.ts`, [logs](../core/logs.md#secrets)).
The page gets no Node, and is refused permission requests, except two for the page of its own Server: writing to the clipboard, for copying, e.g. About in the Status View, and reading it, for Paste in the right-click menu of the Terminal View.
Its one preload script (`src/preload.cts`) gives the page what the Desktop adds, as one object of named functions, `window.hephaistosDesktop` (`src/exposed.ts`), by `contextBridge` of Electron, each added with the feature that needs it, never Node or raw IPC.
So far it holds `pathForFile`, the path of a file by `webUtils.getPathForFile` of Electron, for files dropped onto a Terminal View ([Terminal](../gui/views.md#terminal)).
The page stays sandboxed: such a preload runs as one plain script that may require only `electron` ("Process Sandboxing" in the docs of Electron), so it is CommonJS, built to `dist/preload.cjs`, and imports no other file of ours.
It runs in the main frame of the window only, whose page stays on the Server, or is the waiting page of the Desktop; the window opens no other window and attaches no webview.
It has no menu (`Menu.setApplicationMenu(null)`), which also drops the accelerators of the default menu of Electron, so its keys are only those that follow (`keyAction`).
The window keeps one key for each of its commands, the same in every View: reload Ctrl+Shift+R, quit Ctrl+Shift+Q, developer tools Ctrl+Shift+I, full screen F11, zoom Ctrl+= or Ctrl++ (with Shift where + needs it), Ctrl+- and Ctrl+0 (`src/rules.ts`).
All others reach the page, Ctrl+R, F5 and Ctrl+Q too, e.g. for the reverse search of bash in a Terminal View; elsewhere they do nothing.
It takes their letters as the page does ([keys](../gui/interaction.md#keys)): the one typed, or, where that is not Latin, the one at the place of the key.
It takes Ctrl+0 by the place of 0 on the top row too (`Digit0`), where the layout types another character there, e.g. à on AZERTY and é on a Czech layout; =, + and - have keys there that type them, so they are taken as typed.
It has no title bar from the system: the GUI draws its own ([looks](../gui/looks.md#the-title-bar)), and Chromium the window buttons over its right end (Electron's `titleBarOverlay`, `src/titleBar.ts`).
The buttons take the page's theme colour as it changes, their symbols light or dark against it.
One Desktop runs per `HEPHAISTOS_HOME`, with its profile in the state directory.
`HEPHAISTOS_DESKTOP_LABEL`, if set, follows "hephaistos" in the window's title, e.g. a worktree's name.

## Installing

`desktop install` writes its desktop entry and icon, named as Electron's app ID, so that the dock shows them for its window.
As for the systemd unit for the Daemon ([Installing](../daemon/daemon.md#installing)), an entry with another command belongs to another installation: `install` and `uninstall` replace or remove it only if the user agrees, or with `--yes`.
Ubuntu lets only programs with an AppArmor profile use Chromium's sandbox.
So `desktop install` also writes a profile for Electron's binary and, if the user agrees, installs it with `sudo -k`.
It names Electron's binary with symlinks resolved, as AppArmor matches programs: a link to it, e.g. from a worktree, is covered too.
The profile counts as installed when its rules match, whatever its comments say.
