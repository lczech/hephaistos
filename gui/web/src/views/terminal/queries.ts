// tmux answers the queries of programs itself, as their terminal, also while no View is attached;
// they reach the View too, in the output. A second answer would reach the program as typed input,
// e.g. junk at a prompt, so xterm.js answers none of them (docs/plans/terminal-view.md).

import type { IDisposable, Terminal } from "@xterm/xterm";

/** The window reports of `CSI … t` that answer; others act on the window, which xterm.js has none. */
const REPORTS = new Set([11, 13, 14, 15, 16, 18, 19, 20, 21, 22, 23]);

/** Keeps xterm.js from answering queries; returns what undoes it. */
export function dropQueries(terminal: Terminal): IDisposable {
  const parser = terminal.parser;
  const dropped = () => true; // handled: xterm.js's own handler does not run
  const handlers = [
    parser.registerCsiHandler({ final: "c" }, dropped), // DA1
    parser.registerCsiHandler({ prefix: ">", final: "c" }, dropped), // DA2
    parser.registerCsiHandler({ prefix: "=", final: "c" }, dropped), // DA3
    parser.registerCsiHandler({ final: "n" }, dropped), // DSR, CPR
    parser.registerCsiHandler({ prefix: "?", final: "n" }, dropped), // DECDSR
    parser.registerCsiHandler({ intermediates: "$", final: "p" }, dropped), // DECRQM
    parser.registerCsiHandler({ prefix: "?", intermediates: "$", final: "p" }, dropped),
    parser.registerCsiHandler({ prefix: ">", final: "q" }, dropped), // XTVERSION
    parser.registerCsiHandler({ final: "t" }, (params) => REPORTS.has(Number(params[0]))),
    parser.registerDcsHandler({ intermediates: "$", final: "q" }, dropped), // DECRQSS
    // Colours asked for (`?`), which tmux answers; colours set pass. The clipboard is never read.
    ...[4, 10, 11, 12, 52].map((code) =>
      parser.registerOscHandler(code, (data) => data.split(";").includes("?")),
    ),
  ];
  return {
    dispose: () => {
      for (const handler of handlers) handler.dispose();
    },
  };
}
