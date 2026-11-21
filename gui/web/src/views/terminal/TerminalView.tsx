import { FitAddon } from "@xterm/addon-fit";
import { Unicode11Addon } from "@xterm/addon-unicode11";
import { WebglAddon } from "@xterm/addon-webgl";
import { type ITheme, Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { Skull, SquarePower } from "lucide-react";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import { useTerminalActions, useTerminals } from "../../api/queries";
import controls from "../../components/controls.module.css";
import { IconButton } from "../../components/IconButton";
import { BarGroup, ViewBar, ViewPage } from "../../components/ViewBar";
import { useColorScheme } from "../../theme";
import { useNow } from "../../useNow";
import type { ViewProps } from "../index";
import { useRestoredWithLayout } from "../opening";
import { KILL_AFTER, statusOf } from "../terminals/status";
import { type Asked, TerminalDialog } from "../terminals/TerminalDialog";
import { useTitle } from "../title";
import { dropQueries } from "./queries";
import { type Ending, type Gone, type Size, type StreamState, TerminalStream } from "./stream";
import styles from "./TerminalView.module.css";

/** Rows kept above the screen: those of tmux's history (`terminals.history`), and a tenth more,
 * as tmux drops a tenth of a full one at once. */
const SCROLLBACK = 11_000;
const COLOUR = /^#[0-9a-f]{6}$/i;

const STATES: Partial<Record<StreamState, string>> = {
  connecting: "connecting…",
  reconnecting: "reconnecting…",
  refused: "the token was refused; see `hephaistos daemon token`",
};

const GONE: Record<Gone, string> = {
  closed: "This terminal is closed.",
  lost: "This terminal is lost: its session went, e.g. with a restart.",
  screen: "Its program ended, and its last screen went with tmux.",
};

/** A theme's value of a variable of `theme.css`, e.g. `--background`. */
function themed(element: Element, name: string): string {
  return getComputedStyle(element).getPropertyValue(name).trim();
}

/** The colours of xterm.js in the theme shown. */
function colours(element: Element): ITheme {
  return {
    background: themed(element, "--background"),
    foreground: themed(element, "--text"),
    cursor: themed(element, "--text"),
    cursorAccent: themed(element, "--background"),
    selectionBackground: "rgba(128, 128, 128, 0.35)", // in either theme
  };
}

/** Gives the stream the colours programs get when they ask: those of the theme. */
function giveColours(stream: TerminalStream, theme: ITheme): void {
  const { foreground, background } = theme;
  if (foreground && background && COLOUR.test(foreground) && COLOUR.test(background)) {
    stream.colours({ foreground, background });
  }
}

function endingText(ending: Ending): string {
  if (ending.signal !== null) return `ended by signal ${ending.signal}`;
  return ending.status === null ? "ended" : `ended with status ${ending.status}`;
}

/**
 * A Terminal in a Panel, by its ID (`terminal?id=…`): xterm.js shows its stream, which takes its
 * keys. Closing the Panel only detaches; Ctrl+D in an ended one closes it, as attached from the CLI.
 */
export function TerminalView({ params, setTitle }: ViewProps) {
  const id = typeof params.id === "string" ? params.id : undefined;
  const terminal = useTerminals().data?.find((each) => each.id === id);
  const actions = useTerminalActions();
  useTitle(setTitle, terminal?.name);
  const box = useRef<HTMLDivElement>(null);
  const [state, setState] = useState<StreamState>("connecting");
  const [ended, setEnded] = useState<Ending | null>(null);
  const [gone, setGone] = useState<Gone | null>(null);
  const [attempt, setAttempt] = useState(0); // a new stream, e.g. once restored
  const [failed, setFailed] = useState<string | null>(null);
  const shown = useRef<{ terminal: Terminal; stream: TerminalStream } | null>(null);
  const scheme = useColorScheme();
  const [asked, setAsked] = useState<Asked | null>(null);
  const [closing, setClosing] = useState<number | null>(null); // when a close was asked for
  const now = useNow(closing === null ? 60_000 : 1_000);
  const restoredWithLayout = useRestoredWithLayout();
  const restoredOnce = useRef(false);

  function close(terminalId: string, force = false) {
    if (!force) setClosing(Date.now());
    actions.close.mutate(
      { id: terminalId, force },
      {
        onError: (error) => setFailed(`Could not ${force ? "kill" : "close"} it: ${error.message}`),
      },
    );
  }

  function restore(terminalId: string) {
    actions.restore.mutate(terminalId, {
      onSuccess: () => {
        setGone(null);
        setEnded(null);
        setFailed(null);
        setAttempt((was) => was + 1);
      },
      onError: (error) => setFailed(`Could not restore it: ${error.message}`),
    });
  }

  const closeEnded = useEffectEvent((terminalId: string) => close(terminalId));
  // Lost: restored at once if the saved Layout held this View as the GUI opened, and only then.
  const showGone = useEffectEvent((why: Gone) => {
    if (why === "lost" && id && restoredWithLayout && !restoredOnce.current) {
      restoredOnce.current = true;
      restore(id);
      return;
    }
    setGone(why);
  });

  // The theme switched: its colours, once the page shows them (after this effect).
  useEffect(() => {
    if (!scheme) return;
    const frame = requestAnimationFrame(() => {
      const element = box.current;
      if (element === null || shown.current === null) return;
      const theme = colours(element);
      shown.current.terminal.options.theme = theme;
      giveColours(shown.current.stream, theme);
    });
    return () => cancelAnimationFrame(frame);
  }, [scheme]);

  useEffect(() => {
    const element = box.current;
    if (id === undefined || element === null || attempt < 0) return;
    const shownEnded = { current: false };
    const terminal = new Terminal({
      allowProposedApi: true, // for Unicode 11's widths
      fontFamily: themed(element, "--font-mono") || "monospace",
      fontSize: Number.parseFloat(themed(element, "--code-size")) || 13,
      scrollback: SCROLLBACK,
      theme: colours(element),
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
      // Without WebGL, e.g. in a VM: xterm.js's own DOM renderer.
    }
    const queries = dropQueries(terminal);
    // None while hidden, e.g. behind another tab, where FitAddon finds no size (NaN).
    const size = (): Size | undefined => {
      const fits = fit.proposeDimensions();
      const usable = fits && fits.cols >= 2 && fits.rows >= 2 && fits.cols <= 1000;
      return usable ? { columns: fits.cols, rows: Math.min(fits.rows, 1000) } : undefined;
    };
    const written = (data: Uint8Array) => new Promise<void>((done) => terminal.write(data, done));
    const stream = new TerminalStream(id, size() ?? { columns: 80, rows: 24 }, {
      screen: async (screen, data) => {
        terminal.reset();
        terminal.resize(screen.columns, screen.rows);
        await written(data);
      },
      output: written,
      resized: (to) => terminal.resize(to.columns, to.rows),
      dropped: () => {}, // a Screen follows
      ended: (ending) => {
        shownEnded.current = true;
        setEnded(ending);
      },
      gone: showGone,
      state: setState,
    });
    const encoder = new TextEncoder();
    const typed = terminal.onData((data) => {
      if (shownEnded.current && data === "\x04") closeEnded(id);
      else stream.keys(encoder.encode(data));
    });
    const binary = terminal.onBinary((data) =>
      stream.keys(Uint8Array.from(data, (character) => character.charCodeAt(0) & 0xff)),
    );
    giveColours(stream, colours(element));
    stream.start();
    shown.current = { terminal, stream };
    const again = () => document.visibilityState === "visible" && stream.reconnectNow();
    window.addEventListener("focus", again);
    document.addEventListener("visibilitychange", again);
    const resizing = new ResizeObserver(() => {
      const fits = size();
      if (fits) stream.resize(fits);
    });
    resizing.observe(element);
    return () => {
      shown.current = null;
      window.removeEventListener("focus", again);
      document.removeEventListener("visibilitychange", again);
      resizing.disconnect();
      stream.stop();
      typed.dispose();
      binary.dispose();
      queries.dispose();
      terminal.dispose();
    };
  }, [id, attempt]);

  const note = failed ?? (gone ? GONE[gone] : STATES[state]);
  const overdue = closing !== null && now - closing >= KILL_AFTER && terminal?.status === "open";
  const running = terminal !== undefined && statusOf(terminal) === "running";
  return (
    <ViewPage>
      {id && terminal && terminal.status === "open" && (
        <ViewBar>
          <BarGroup>
            {overdue ? (
              <IconButton
                icon={Skull}
                label="Kill"
                title="Still open after closing: kill it"
                onClick={() => close(id, true)}
              />
            ) : (
              <IconButton
                icon={SquarePower}
                label="Close terminal"
                onClick={() =>
                  running
                    ? setAsked({
                        kind: "close",
                        name: terminal.name,
                        program: terminal.program,
                        onDone: () => close(id),
                      })
                    : close(id)
                }
              />
            )}
          </BarGroup>
        </ViewBar>
      )}
      {(note || ended) && (
        <div className={styles.note} role="status">
          {note ?? (ended && `Its program ${endingText(ended)}; Ctrl+D closes it.`)}
          {gone === "lost" && id && (
            <button type="button" className={controls.action} onClick={() => restore(id)}>
              Restore
            </button>
          )}
        </div>
      )}
      <div ref={box} className={styles.terminal} />
      {asked && <TerminalDialog asked={asked} onClose={() => setAsked(null)} />}
    </ViewPage>
  );
}
