import { ClipboardAddon } from "@xterm/addon-clipboard";
import { FitAddon } from "@xterm/addon-fit";
import { Unicode11Addon } from "@xterm/addon-unicode11";
import { WebLinksAddon } from "@xterm/addon-web-links";
import { WebglAddon } from "@xterm/addon-webgl";
import { type ITerminalOptions, type ITheme, Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { ClipboardPaste, Copy, ExternalLink, Skull, TextSelect } from "lucide-react";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import { letterOf } from "../../../../desktop/src/letters";
import { ApiError, type Schemas } from "../../api/client";
import { useTerminalActions, useTerminals } from "../../api/queries";
import { type MenuPlace, useContextMenuTrigger } from "../../components/ContextMenu";
import controls from "../../components/controls.module.css";
import { type RowAction, RowMenu } from "../../components/list/RowMenu";
import { ViewPage } from "../../components/ViewBar";
import type { HephaistosDesktop } from "../../desktop";
import { type Look, useAppliedLook } from "../../look";
import { notify } from "../../notice";
import type { CloseQuestion, Loss, UnshownProps, ViewProps } from "../index";
import { closingText, killable, leftText, signalText, stillRunningText } from "../terminals/status";
import { runningIn } from "../terminals/TerminalDialog";
import { useTitle } from "../title";
import { dropQueries } from "./queries";
import {
  type CloseAnswer,
  type Ending,
  type Gone,
  type Size,
  type StreamState,
  TerminalStream,
} from "./stream";
import styles from "./TerminalView.module.css";

/** The colours tmux takes, as `_COLOUR` in src/hephaistos/core/terminals/tmux_stream.py checks. */
const COLOUR = /^#[0-9a-f]{6}$/i;
/** The sizes the Server takes, in columns and rows (`MIN_CELLS` and `MAX_CELLS` in
 * src/hephaistos/daemon/server/streams.py). */
const MIN_CELLS = 2;
const MAX_CELLS = 1000;
/** The size given while the Panel has none, e.g. hidden behind another tab: the `default-size`
 * of tmux, which a session has with no client. */
const UNSIZED: Size = { columns: 80, rows: 24 };

const STATES: Partial<Record<StreamState, string>> = {
  connecting: "connecting…",
  reconnecting: "reconnecting…",
  refused: "the token was refused; see `hephaistos daemon token`",
};

/** Why it shows nothing, followed by what is left of it, if anything, and a full stop. One
 * closing says what the Terminals View says of it (`closingText`). */
function goneText({ gone, gone_because }: Gone): string {
  switch (gone) {
    case "closed":
      return "This terminal is closed";
    case "closing":
      return "This terminal is closing";
    case "lost":
      return "This terminal is lost: its tmux session ended, e.g. after a restart";
    case "ended":
      return gone_because === "closed"
        ? "This terminal ended, its session closed"
        : "Its program ended, and its last screen was lost";
  }
}

/** The stream shown now, a new one for each attempt, e.g. once restored: how its program ended,
 * or why it shows nothing, as the stream says; and its Terminal as the Terminals listed it as the
 * attempt started (`listedAs`), or as they first came before it said why; null until then. */
interface Run {
  attempt: number;
  ended: Ending | null;
  gone: Gone | null;
  listed: string | null;
}

/** A new stream, which says what there is to show now: one only, however it came to be asked;
 * `listed` is what the Terminals say of its Terminal as it is asked (`listedAs`). */
function askedAgain(run: Run, listed: string | null): Run {
  return run.gone === null ? run : { attempt: run.attempt + 1, ended: null, gone: null, listed };
}

/** What the Terminals say of a Terminal that tells whether its stream may say otherwise now:
 * whether it is there, its status, and when its session started, as a restore starts another;
 * null while they are not known. */
function listedAs(listed: Schemas["TerminalJson"][] | undefined, id: string | undefined) {
  if (listed === undefined) return null;
  const terminal = listed.find((each) => each.id === id);
  return terminal ? `${terminal.status} ${terminal.started_at}` : "gone";
}

/** A theme's value of a variable of `theme.css`, e.g. `--background`. */
function themed(element: Element, name: string): string {
  return getComputedStyle(element).getPropertyValue(name).trim();
}

/** Rows kept above the screen for the history tmux keeps of a pane, as its Screen says: as
 * many, and a tenth more, as tmux drops a tenth of a full history at once. */
export function scrollbackFor(historyLimit: number): number {
  return historyLimit + Math.ceil(historyLimit / 10);
}

/**
 * A colour `#rrggbb` seen through as much as a share of theme.css says, e.g. `25%`, as `#rrggbbaa`,
 * as `color-mix(in srgb, colour share, transparent)` shows it: the one form of a colour seen
 * through that xterm.js takes besides rgba() (`css.toColor`). None for another colour or share,
 * xterm.js keeping its own.
 */
export function seenThrough(colour: string, share: string): string | undefined {
  const percent = share.endsWith("%") ? Number(share.slice(0, -1)) : Number.NaN;
  if (!COLOUR.test(colour) || !(percent >= 0 && percent <= 100)) return undefined;
  const alpha = Math.round((percent / 100) * 255);
  return `${colour}${alpha.toString(16).padStart(2, "0")}`.toLowerCase();
}

/** What a setting of [gui.terminal] says to take the look of the GUI, or of code, as
 * src/hephaistos/core/defaults.toml documents. */
const AUTO = "auto";
/** The 16 colours of a palette, as xterm.js names them, in the order of the setting. */
const PALETTE = [
  "black",
  "red",
  "green",
  "yellow",
  "blue",
  "magenta",
  "cyan",
  "white",
  "brightBlack",
  "brightRed",
  "brightGreen",
  "brightYellow",
  "brightBlue",
  "brightMagenta",
  "brightCyan",
  "brightWhite",
] as const satisfies (keyof ITheme)[];
const CURSORS: ITerminalOptions["cursorStyle"][] = ["block", "bar", "underline"];
/** The line the overview ruler of xterm.js draws along its left edge: hidden, as it is drawn
 * whenever the ruler is there, even without decorations. */
const NO_RULER_LINE = "#00000000";

/** Only the options, or colours, known, as xterm.js would take an undefined one as the value of
 * it. */
function known<Options extends ITerminalOptions | ITheme>(options: Options): Options {
  return Object.fromEntries(
    Object.entries(options).filter(([, value]) => value !== undefined),
  ) as Options;
}

/**
 * The look of xterm.js: the settings [gui.terminal] the App gives (`Look.terminal`), each left to
 * xterm.js until known. A font `auto` and a size 0 are those of code, colours `auto` those of the
 * theme shown, as the page shows them (theme.css holds those of code until `gui.code.*` are
 * known); a family or size the page does not give is left out, keeping the one before.
 */
function lookOf(element: Element, look: Look): ITerminalOptions & { theme: ITheme } {
  const set = look.terminal;
  const number = (name: string) => {
    const value = set[name];
    return typeof value === "number" ? value : undefined;
  };
  const flag = (name: string) => {
    const value = set[name];
    return typeof value === "boolean" ? value : undefined;
  };
  const chosen = (name: string) => {
    const value = set[name];
    return typeof value === "string" && value !== AUTO ? value : undefined;
  };
  const ofScheme = (name: string) => chosen(`${name}_${look.scheme}`);
  const family = chosen("font") ?? themed(element, "--font-mono");
  const size = number("size") || Number.parseFloat(themed(element, "--code-size"));
  const cursor = CURSORS.find((each) => each === set.cursor);
  const colours = (ofScheme("palette") ?? chosen("palette_light"))?.split(/\s+/) ?? [];
  const background = ofScheme("background") ?? themed(element, "--background");
  const foreground = ofScheme("foreground") ?? themed(element, "--text");
  const options = known<ITerminalOptions>({
    fontFamily: family || undefined,
    fontSize: size > 0 ? size : undefined,
    fontWeight: number("font_weight"),
    fontWeightBold: number("font_weight_bold"),
    lineHeight: number("line_height"),
    letterSpacing: number("letter_spacing"),
    cursorStyle: cursor,
    cursorBlink: flag("cursor_blink"),
    drawBoldTextInBrightColors: flag("bold_is_bright"),
    minimumContrastRatio: number("minimum_contrast"),
  });
  // The overview ruler only for the width of the scrollbar, that of the other Views: xterm.js 6
  // takes it from the ruler (`Viewport._getChangeOptions`); its line is hidden, and it shows no
  // decorations, as none are added.
  const scrollbar = Number.parseFloat(themed(element, "--scrollbar-size"));
  if (scrollbar > 0) options.overviewRuler = { width: scrollbar };
  // Its thumb as those of the other Views (`--fill-scrollbar-*`), in the text colour of the
  // Terminal, which stands out from its background, not that of the GUI. xterm.js shows it only
  // while the pointer is over the Terminal or it scrolls, so at rest it is as theirs are then.
  const thumb = (share: string) => seenThrough(foreground, themed(element, share));
  const theme = known<ITheme>({
    ...(colours.length === PALETTE.length &&
      Object.fromEntries(PALETTE.map((name, index) => [name, colours[index]]))),
    background,
    foreground,
    cursor: ofScheme("cursor_colour") ?? foreground,
    cursorAccent: background,
    selectionBackground: ofScheme("selection") ?? themed(element, "--terminal-selection"),
    overviewRulerBorder: NO_RULER_LINE,
    scrollbarSliderBackground: thumb("--scrollbar-share-over"),
    scrollbarSliderHoverBackground: thumb("--scrollbar-share-hover"),
    scrollbarSliderActiveBackground: thumb("--scrollbar-share-active"),
  });
  return { ...options, theme };
}

/** Gives the stream the colours programs get when they ask: those of xterm.js. */
function giveColours(stream: TerminalStream, theme: ITheme): void {
  const { foreground, background } = theme;
  if (foreground && background && COLOUR.test(foreground) && COLOUR.test(background)) {
    stream.colours({ foreground, background });
  }
}

function endingText(ending: Ending): string {
  if (ending.exit_signal !== null)
    return `was ${signalText(ending.exit_signal, ending.exit_signal_name)}`;
  return ending.exit_status === null ? "ended" : `exited with status ${ending.exit_status}`;
}

/** Whether a key is one the View takes rather than the program: Ctrl+Shift+W, C or V. */
function ours(event: KeyboardEvent): boolean {
  const letter = letterOf(event); // by its place where the layout's letter is not Latin
  return event.ctrlKey && event.shiftKey && !event.altKey && ["w", "c", "v"].includes(letter ?? "");
}

/** The question before closing Terminal Views whose Terminals run a program, as the Core found
 * right before closing: Close terminal ends it, Keep running closes only the tab, Enter takes
 * Cancel; its text names its buttons, as docs/style.md says of questions. */
const RUNNING: CloseQuestion = {
  title: (lost) =>
    lost.length === 1 ? `Close ${lost[0]?.label}?` : `Close ${lost.length} terminals?`,
  text: (lost) =>
    lost.length === 1
      ? '"Close terminal" ends what is running in it; "Keep running" closes only the tab.'
      : '"Close terminals" ends what is running in them; "Keep running" closes only their tabs.',
  answers: [
    { id: "close", label: "Close terminal", several: "Close terminals" },
    { id: "keep", label: "Keep running", several: "Keep running" },
  ],
  focused: "cancel",
};

/** What became of a close, as the stream says it; `unreachable` where the Daemon could not be
 * reached at all. */
type Closed = CloseAnswer | "unreachable";

/**
 * What became of the ordinary close by the Server, as the stream would say it
 * (docs/design/daemon/server.md#terminals): a Terminal not found closed meanwhile, as asked;
 * refused with 409 as a program runs; `unreachable` where no answer came, e.g. as fetch failed.
 */
async function answerOf(asked: Promise<Schemas["TerminalClosedJson"] | null>): Promise<Closed> {
  try {
    const answer = await asked;
    if (answer?.became === "attached") return { detached: true };
    return { gone: answer?.became === "closing" ? "closing" : "closed", gone_because: null };
  } catch (error) {
    if (!(error instanceof ApiError)) return "unreachable";
    if (error.status === 404) return { gone: "closed", gone_because: null };
    return { refused: { message: error.message, running: runningIn(error) !== null } };
  }
}

/** Whether a close lets its Panel close: its Terminal closed with nothing of it left, or it was
 * left to another client that shows it. One left closing, as programs of it ignored SIGHUP,
 * keeps its Panel, which shows what is left, with Kill, until nothing is, as one closed
 * elsewhere does; one refused for another reason than a program running, e.g. tmux failing, is
 * told. Where the Daemon could not be reached, its Panel closes, saying that its Terminal was
 * left running. */
function closedBy(answer: Closed, nameOf: () => string | undefined): boolean {
  if (answer === "unanswered") return false;
  if (answer === "unreachable") {
    const name = nameOf();
    notify(
      `Could not reach the daemon; ${name ? `terminal ${name}` : "its terminal"} was left running`,
    );
    return true;
  }
  if ("gone" in answer) return answer.gone === "closed";
  if ("detached" in answer) return true;
  if (!answer.refused.running) notify(`Could not close it: ${answer.refused.message}`);
  return false;
}

/**
 * What closing the Panel of a Terminal View loses, as the Core finds it right before closing, by
 * `closeNow`: nothing, where its shell is at its prompt, which closes it then, or another client
 * shows it, which it is left to; else the program running, to ask about. It stays where the close
 * failed, or left its Terminal closing, and `kept` is told then, e.g. to show a View never shown.
 */
function lossOf(
  id: string,
  nameOf: () => string | undefined,
  closeNow: (onlyAtPrompt: boolean) => Promise<Closed>,
  kept: () => void = () => {},
): Loss {
  const closes = (answer: Closed): boolean => {
    const may = closedBy(answer, nameOf);
    if (!may) kept();
    return may;
  };
  return {
    closing: async () => {
      const answer = await closeNow(true);
      if (typeof answer === "object" && "refused" in answer && answer.refused.running) {
        return {
          question: RUNNING,
          key: id,
          label: nameOf() ?? "this terminal",
          detail: answer.refused.message,
          // Keep running closes only its tab, which detaches.
          answer: async (chosen) => chosen !== "close" || closes(await closeNow(false)),
        };
      }
      return closes(answer) ? "closed" : "kept";
    },
  };
}

/**
 * Closes its Terminal over its stream while connected, its client detached first; else, e.g.
 * while it connects again, or shows nothing, by the ordinary close of the Server (`byServer`),
 * only while no client shows it, the stream connecting no more meanwhile, so that it is no such
 * client itself (`apart`); also where the connection went before the answer came.
 */
function closeOver(
  stream: TerminalStream,
  byServer: (onlyAtPrompt: boolean) => Promise<Closed>,
): (onlyAtPrompt: boolean) => Promise<Closed> {
  return async (onlyAtPrompt) => {
    const answer = await stream.close(onlyAtPrompt);
    return answer === "unanswered" ? stream.apart(() => byServer(onlyAtPrompt)) : answer;
  };
}

/** The ordinary close of the Server, only while no client shows the Terminal, as a Terminal
 * View closes its Terminal while not connected. */
function closeByServer(
  actions: ReturnType<typeof useTerminalActions>,
  terminalId: string,
  onlyAtPrompt: boolean,
): Promise<Closed> {
  return answerOf(
    actions.close.mutateAsync({ id: terminalId, force: false, onlyAtPrompt, onlyDetached: true }),
  );
}

/**
 * A Terminal View whose Panel was never shown, e.g. behind another tab of a Layout restored:
 * without a stream, it tells what closing its Panel loses by the ordinary close of the Server,
 * by the same rules as a Terminal View. One kept, e.g. left closing, is shown, so that its View
 * shows why, and what is left, with Kill, until nothing is, then closes its Panel.
 */
export function UnshownTerminalView({ params, setLoss, show }: UnshownProps) {
  const id = typeof params.id === "string" ? params.id : undefined;
  const listed = useTerminals().data;
  const nameNow = useEffectEvent(() => listed?.find((each) => each.id === id)?.name);
  const actions = useTerminalActions();
  const byServer = useEffectEvent((terminalId: string, onlyAtPrompt: boolean) =>
    closeByServer(actions, terminalId, onlyAtPrompt),
  );
  const showNow = useEffectEvent(show);
  useEffect(() => {
    if (id === undefined) return;
    setLoss(lossOf(id, nameNow, (onlyAtPrompt) => byServer(id, onlyAtPrompt), showNow));
    return () => setLoss(null);
  }, [id, setLoss]);
  return null;
}

/** A path as a shell takes it as one word: as it is if plain, else in single quotes. */
export function quoted(path: string): string {
  return /^[\w@%+=:,./-]+$/.test(path) ? path : `'${path.replaceAll("'", "'\\''")}'`;
}

/** The paths of the files dropped: from the `text/uri-list` of a file manager (`file://` only),
 * else, in the Desktop, of the files themselves, e.g. from Nautilus, which gives Chromium no
 * `text/uri-list`. */
export function droppedPaths(
  dropped: Pick<DataTransfer, "getData" | "files">,
  desktop: HephaistosDesktop | undefined,
): string[] {
  const uris = dropped
    .getData("text/uri-list")
    .split(/\r?\n/)
    .filter((line) => line.startsWith("file://"))
    .flatMap(pathOf);
  const paths =
    uris.length > 0 || desktop === undefined
      ? uris
      : Array.from(dropped.files, (file) => desktop.pathForFile(file));
  return paths.filter((path) => path !== "" && !CONTROL.test(path)); // "": a file on no disk
}

/** The path of a `file://` URI, decoded; none for a malformed one, e.g. `file:///tmp/%ZZ`, so
 * that only it is skipped, not the whole drop. */
function pathOf(uri: string): string[] {
  try {
    return [decodeURIComponent(new URL(uri).pathname)];
  } catch {
    return []; // URIError of decodeURIComponent, or TypeError of URL
  }
}

/** Control characters, which a file's name may hold: pasted, they could end the paste and run
 * what follows, e.g. ESC [ 2 0 1 ~ then a CR, so such paths are not pasted. */
// biome-ignore lint/suspicious/noControlCharactersInRegex: what it finds
const CONTROL = /[\u0000-\u001f\u007f-\u009f]/;

/** Opens a link in a new tab of the browser, by Ctrl+click as in other terminals. */
function opened(event: MouseEvent | undefined, uri: string): void {
  if (event && !event.ctrlKey) return;
  window.open(uri, "_blank", "noopener,noreferrer");
}

/** Whether programs may write to the clipboard now: only while this View has focus, its
 * xterm.js in the page that has it, as xterm.js itself counts focus. */
function focused(terminal: Terminal): boolean {
  return (
    document.hasFocus() &&
    terminal.textarea !== undefined &&
    document.activeElement === terminal.textarea
  );
}

/**
 * A Terminal in a Panel, by its ID (`terminal?id=…`): xterm.js shows its stream, which takes its
 * keys. Closing the Panel closes its Terminal (`setLoss`), over its stream while connected, else
 * by the ordinary close of the Server: at its prompt without asking, else asking first; where
 * another client shows it, only the Panel closes; so too where it was never shown
 * (`UnshownTerminalView`). Its Terminal closed otherwise, as its stream says, closes the Panel,
 * e.g. by Ctrl+D in an ended one, which the stream of the Core takes as attached from the CLI.
 */
export function TerminalView({
  params,
  setTitle,
  setTooltip,
  close: closePanel,
  focusWith,
  setLoss,
}: ViewProps) {
  const id = typeof params.id === "string" ? params.id : undefined;
  const listed = useTerminals().data;
  const terminal = listed?.find((each) => each.id === id);
  const actions = useTerminalActions();
  useTitle(setTitle, terminal?.name);
  const box = useRef<HTMLDivElement>(null);
  const [state, setState] = useState<StreamState>("connecting");
  const [run, setRun] = useState<Run>(() => {
    return { attempt: 0, ended: null, gone: null, listed: listedAs(listed, id) };
  });
  const { attempt, ended, gone } = run;
  const shown = useRef<{ terminal: Terminal; restyle: (applied: Look) => void } | null>(null);
  // What the look of xterm.js follows: the theme, the font of code, and [gui.terminal].
  const look = useAppliedLook();
  const [menu, setMenu] = useState<{ at: MenuPlace; groups: RowAction[][] } | null>(null);
  const menuProps = useContextMenuTrigger((at) =>
    setMenu({ at, groups: menuGroups(shown.current?.terminal, hovered.current, notify) }),
  );
  const hovered = useRef<string | null>(null); // the link under the mouse, for the menu
  const showTitle = useEffectEvent((title: string) => setTooltip?.(title || undefined));
  // The focus goes into xterm.js as its Panel becomes active or shown (`useFocusing` of
  // `layout/`, a workaround kept), so that keys typed then go to its program.
  const focusBy = useEffectEvent((terminal: Terminal | undefined) =>
    focusWith?.(terminal && (() => terminal.focus())),
  );

  /** Kills what is left of its Terminal; its stream then says what became of it. */
  function kill(terminalId: string) {
    actions.close.mutate(
      { id: terminalId, force: true, onlyAtPrompt: false },
      { onError: (error) => notify(`Could not kill it: ${error.message}`) },
    );
  }

  function restore(terminalId: string) {
    actions.restore.mutate(terminalId, {
      onSuccess: () => setRun((was) => askedAgain(was, listedAs(listed, id))),
      onError: (error) => notify(`Could not restore it: ${error.message}`), // offered still
    });
  }

  // Why it shows nothing, as its stream says: closed, which closes its Panel, as a terminal
  // emulator closes a tab, or else it stays, saying so; closed as its Panel asked, the Panel
  // closes, or shows another View, as what holds it decides (`setLoss`), but one left closing
  // stays, until its stream, asked again, says it closed.
  const goneNow = useEffectEvent((why: Gone, asked: boolean) => {
    setRun((was) => ({ ...was, gone: why }));
    if (why.gone === "closed" && !asked) closePanel?.();
  });
  const nameNow = useEffectEvent(() => terminal?.name);
  // Closing its Panel closes its Terminal, asking first as needed, over its stream while it is
  // connected, else by the ordinary close of the Server.
  const tellLoss = useEffectEvent((loss: Loss | null) => setLoss?.(loss));
  const byServerNow = useEffectEvent((terminalId: string, onlyAtPrompt: boolean) =>
    closeByServer(actions, terminalId, onlyAtPrompt),
  );
  // Its Terminal changed in the Terminals since its stream was asked, e.g. restored as the GUI
  // opened, from the Terminals View, the CLI or another GUI, killed, or closed: once it shows
  // nothing, its stream is asked again, which says what there is, as after its own Restore; also
  // where they changed before the stream said why, which it may have found before the change.
  // Not known as it was asked, they count as they first come before it says why, else as
  // changed. The Terminals only say when to ask.
  const listedNow = listedAs(listed, id);
  if (gone === null && run.listed === null && listedNow !== null) {
    setRun((was) => ({ ...was, listed: was.listed ?? listedNow }));
  } else if (gone !== null && listedNow !== null && listedNow !== run.listed) {
    setRun((was) => askedAgain(was, listedNow));
  }

  // The theme switched, the font of code, or [gui.terminal]: what follows the GUI is read from the
  // page, which shows it, as the App applied it in layout effects of the commit that changed
  // `look` (`usePageLook`); so not from `look`, which only says when.
  const restyleFor = useEffectEvent((applied: Look) => shown.current?.restyle(applied));
  useEffect(() => restyleFor(look), [look]);
  // The look as the App applies it now, for an xterm.js made anew, e.g. after a restore.
  const lookNow = useEffectEvent((element: Element) => lookOf(element, look));

  useEffect(() => {
    const element = box.current;
    if (id === undefined || element === null || attempt < 0) return;
    let streamState: StreamState = "connecting";
    const styled = lookNow(element);
    const terminal = new Terminal({
      allowProposedApi: true, // for Unicode 11's widths
      ...styled,
      // Links programs mark (OSC 8), http and https only, as plain ones.
      linkHandler: {
        activate: (event, uri) => opened(event, uri),
        hover: (_, uri) => {
          hovered.current = uri;
          element.title = uri; // where it leads, which its text may not say
        },
        leave: () => {
          hovered.current = null;
          element.title = "";
        },
      },
    });
    const fit = new FitAddon();
    terminal.loadAddon(fit);
    terminal.loadAddon(new Unicode11Addon());
    terminal.unicode.activeVersion = "11";
    terminal.open(element);
    try {
      const webgl = new WebglAddon();
      webgl.onContextLoss(() => webgl.dispose()); // e.g. after a suspend: the DOM renderer then
      terminal.loadAddon(webgl);
    } catch {
      // Without WebGL, e.g. in a VM: the DOM renderer of xterm.js.
    }
    // Programs may write to the clipboard (OSC 52) while this View has focus, else nothing, and
    // never read it: before dropQueries, whose handler, registered last, takes the queries first.
    terminal.loadAddon(
      new ClipboardAddon(undefined, {
        readText: () => "",
        writeText: (selection, text) =>
          selection === "c" && focused(terminal)
            ? navigator.clipboard.writeText(text).catch(() => {})
            : undefined,
      }),
    );
    terminal.loadAddon(
      new WebLinksAddon((event, uri) => opened(event, uri), {
        hover: (_, uri) => {
          hovered.current = uri;
        },
        leave: () => {
          hovered.current = null;
        },
      }),
    );
    const queries = dropQueries(terminal);
    // Ctrl+Shift+W closes the Panel, Ctrl+Shift+C copies, Ctrl+Shift+V pastes, by the browser's
    // own paste, which xterm.js takes; all other keys go to the program.
    terminal.attachCustomKeyEventHandler((event) => {
      if (!ours(event)) return true;
      if (event.type === "keydown" && letterOf(event) === "c") {
        event.preventDefault(); // else Chrome's inspector
        const selected = terminal.getSelection();
        if (selected) void navigator.clipboard.writeText(selected);
      }
      return false;
    });
    const titled = terminal.onTitleChange(showTitle);
    // None while hidden, e.g. behind another tab, where FitAddon finds no size (NaN).
    const size = (): Size | undefined => {
      const fits = fit.proposeDimensions();
      const usable =
        fits && fits.cols >= MIN_CELLS && fits.rows >= MIN_CELLS && fits.cols <= MAX_CELLS;
      return usable ? { columns: fits.cols, rows: Math.min(fits.rows, MAX_CELLS) } : undefined;
    };
    const written = (data: Uint8Array) => new Promise<void>((done) => terminal.write(data, done));
    const stream = new TerminalStream(id, size() ?? UNSIZED, {
      screen: async (screen, data) => {
        terminal.options.scrollback = scrollbackFor(screen.history_limit); // before its rows come
        terminal.reset();
        terminal.resize(screen.columns, screen.rows);
        await written(data);
      },
      output: written,
      resized: (to) => terminal.resize(to.columns, to.rows),
      discarded: () => {}, // a Screen follows
      ended: (ending) => setRun((was) => ({ ...was, ended: ending })),
      // Lost: restored by the GUI as it opened, if the saved Layout held it (`restoring.ts`),
      // which the Terminals then tell; else it offers Restore.
      gone: (why, asked) => goneNow(why, asked),
      state: (next) => {
        streamState = next;
        setState(next);
      },
    });
    const byServer = (onlyAtPrompt: boolean) => byServerNow(id, onlyAtPrompt);
    tellLoss(lossOf(id, nameNow, closeOver(stream, byServer)));
    // Typed or clicked in while waiting to connect again: at once, as the user is back, though
    // keys typed meanwhile are lost.
    const wake = () => {
      if (streamState === "reconnecting") stream.reconnectNow();
    };
    const encoder = new TextEncoder();
    const typed = terminal.onData((data) => {
      stream.keys(encoder.encode(data));
      wake();
    });
    const binary = terminal.onBinary((data) => {
      stream.keys(Uint8Array.from(data, (character) => character.charCodeAt(0) & 0xff));
      wake();
    });
    element.addEventListener("pointerdown", wake);
    giveColours(stream, styled.theme);
    stream.start();
    const refit = () => {
      const fits = size();
      if (fits) stream.resize(fits);
    };
    // The look as the App applied it, tmux given the colours again.
    const restyle = (applied: Look) => {
      const next = lookOf(element, applied);
      Object.assign(terminal.options, next); // xterm.js measures its cells again at once
      giveColours(stream, next.theme);
      refit();
    };
    shown.current = { terminal, restyle };
    const resizing = new ResizeObserver(refit);
    resizing.observe(element);
    focusBy(terminal);
    return () => {
      tellLoss(null);
      focusBy(undefined);
      titled.dispose();
      showTitle("");
      shown.current = null;
      resizing.disconnect();
      element.removeEventListener("pointerdown", wake);
      stream.stop();
      typed.dispose();
      binary.dispose();
      queries.dispose();
      terminal.dispose();
    };
  }, [id, attempt]);

  // Of one whose session went otherwise, with its tmux server or by itself, e.g. a shell that
  // exited leaving a job, what is left of it, e.g. python3, in the tone of the note.
  const left =
    terminal && killable(terminal) ? `; ${stillRunningText(terminal.still_running)}` : "";
  // Closing, its screen gone with its session: "closing…", then what is still running in it, as
  // the Core says, until its stream says it closed, which closes its Panel.
  let note = gone === null ? STATES[state] : null;
  if (gone?.gone === "closing") note = terminal ? closingText(terminal) : "closing…";
  else if (gone !== null) note = `${goneText(gone)}${left}.`;
  const said = note || (ended ? `Its program ${endingText(ended)}; Ctrl+D closes it.` : "");
  // What its note offers: Kill for what is left of it, then Restore for one lost. Its Terminal
  // closes with its Panel, so it offers no Close.
  const killing = id !== undefined && terminal !== undefined && killable(terminal);
  return (
    <ViewPage>
      {(said || killing) && (
        // One line, as high with a button as without, so that it does not move the terminal
        // below as Kill comes; its text cut short where too long, whole in its tooltip.
        <div className={styles.note} role="status">
          <span className={styles.said} title={said}>
            {said}
          </span>
          {killing && (
            <button
              type="button"
              className={controls.action}
              title={`${leftText(terminal)}; kill it`}
              onClick={() => kill(id)}
            >
              <Skull aria-hidden="true" />
              Kill processes
            </button>
          )}
          {gone?.gone === "lost" && id && (
            <button type="button" className={controls.action} onClick={() => restore(id)}>
              Restore
            </button>
          )}
        </div>
      )}
      {/* biome-ignore lint/a11y/noStaticElementInteractions: the right-click menu, as in other terminals; its actions are keys too */}
      <div
        {...menuProps}
        ref={box}
        className={styles.terminal}
        onDragOver={(event) => {
          const types = event.dataTransfer.types;
          if (types.includes("text/uri-list") || types.includes("Files")) event.preventDefault();
        }}
        onDrop={(event) => {
          // Files dropped, e.g. from the file manager: their paths, quoted, as typed.
          const types = event.dataTransfer.types;
          if (!types.includes("text/uri-list") && !types.includes("Files")) return;
          event.preventDefault();
          const paths = droppedPaths(event.dataTransfer, window.hephaistosDesktop);
          if (paths.length > 0) shown.current?.terminal.paste(`${paths.map(quoted).join(" ")} `);
          else
            notify(
              "The paths of the dropped files are not available here, or contain control characters",
            );
        }}
      />
      {menu && (
        <RowMenu label="Terminal" at={menu.at} onClose={() => setMenu(null)} groups={menu.groups} />
      )}
    </ViewPage>
  );
}

/** The right-click menu of a Terminal View: copy, paste, select all, and the link clicked on. */
function menuGroups(
  terminal: Terminal | undefined,
  link: string | null,
  failed: (why: string) => void,
): RowAction[][] {
  if (terminal === undefined) return [];
  const editing: RowAction[] = [
    ...(terminal.hasSelection()
      ? [
          {
            id: "copy",
            label: "Copy",
            icon: Copy,
            onAction: () => void navigator.clipboard.writeText(terminal.getSelection()),
          },
        ]
      : []),
    {
      id: "paste",
      label: "Paste",
      icon: ClipboardPaste,
      onAction: () =>
        void navigator.clipboard.readText().then(
          (text) => terminal.paste(text),
          () => failed("Could not read the clipboard; press Ctrl+Shift+V to paste"),
        ),
    },
    { id: "all", label: "Select all", icon: TextSelect, onAction: () => terminal.selectAll() },
  ];
  const linking: RowAction[] = link
    ? [
        {
          id: "link",
          label: "Open link",
          icon: ExternalLink,
          onAction: () => opened(undefined, link),
        },
      ]
    : [];
  return [editing, linking];
}
