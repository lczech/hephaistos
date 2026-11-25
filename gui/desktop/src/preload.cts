// The preload script of the window: what the Desktop gives its page beyond what a browser does, as
// one object of named functions (`window.hephaistosDesktop`, `exposed.ts`), each added with the
// feature that needs it, never Node or raw IPC. The page gets it by `contextBridge`, in its own
// world. Sandboxed, it runs as one plain script that may require only `electron` ("Process
// Sandboxing" in the docs of Electron), so it is CommonJS and imports no other file of ours but
// types.

import electron = require("electron");

import type { HephaistosDesktop } from "./exposed.js";

const { contextBridge, webUtils } = electron;

const exposed: HephaistosDesktop = {
  // E.g. of a file dropped from Nautilus, which gives Chromium no `text/uri-list`.
  pathForFile: (file) => webUtils.getPathForFile(file),
};

contextBridge.exposeInMainWorld("hephaistosDesktop", exposed);
