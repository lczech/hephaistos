// Words and numbers in what users read: capitals, counts, lists and IDs.

/** The text with a capital first letter: `uncommitted changes` → `Uncommitted changes`. */
export function capitalised(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** What went wrong, as an error thrown or a promise rejected says it. */
export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** A number as the GUI writes it, its thousands apart: `1,234`. */
export function numberText(n: number): string {
  return n.toLocaleString("en");
}

/** A number, with a + where there are more than it counts, as of a list cut short: `12+`. */
export function atLeast(n: number, more: boolean): string {
  return `${numberText(n)}${more ? "+" : ""}`;
}

/** The noun for a number of things, singular for one alone: `file`, `files`. */
export function plural(n: number, noun: string, more = false): string {
  return n === 1 && !more ? noun : `${noun}s`;
}

/** A number of things: `1 file`, `1,234 files`; `12+ files` where there are more. */
export function counted(n: number, noun: string, more = false): string {
  return `${atLeast(n, more)} ${plural(n, noun, more)}`;
}

/**
 * That a list leaves out what has names that are not UTF-8, as the Server does: it would ask for
 * them again by names with those bytes replaced, which may be others. `3 files not shown: their
 * names are not UTF-8`.
 */
export function skippedText(n: number, noun: string): string {
  return skippedOfText([[n, noun]]);
}

/** How many of a kind a list leaves out, and the noun for one, and for more if not with `s`. */
export type Skipped = readonly [n: number, one: string, many?: string];

/**
 * As `skippedText`, of several kinds, those of none left out: `1 branch and 2 tags not shown:
 * their names are not UTF-8`. `of` is what is not UTF-8 where not the name, for one and for more.
 */
export function skippedOfText(
  kinds: Skipped[],
  of: readonly [string, string] = ["name", "names"],
): string {
  const shown = kinds.filter(([n]) => n > 0);
  const total = shown.reduce((sum, [n]) => sum + n, 0);
  const nouns = shown.map(
    ([n, one, many = `${one}s`]) => `${numberText(n)} ${n === 1 ? one : many}`,
  );
  const whose = total === 1 ? `its ${of[0]} is` : `their ${of[1]} are`;
  return `${listText(nouns)} not shown: ${whose} not UTF-8`;
}

/** The words of a search: what is typed, apart at spaces. */
export function searchWords(search: string | undefined): string[] {
  return search?.split(/\s+/).filter(Boolean) ?? [];
}

/** What the Core escapes in names and paths (`escaped` in src/hephaistos/core/utils/text.py):
 * control characters, bytes that are not UTF-8, which it keeps as lone surrogates, and line and
 * paragraph separators. */
const UNPRINTABLE = /[\p{Cc}\p{Cs}\p{Zl}\p{Zp}]/gu;
const SEPARATORS = /[\p{Zl}\p{Zp}]/u;
const NAMED: Record<string, string> = { "\t": "\\t", "\n": "\\n", "\r": "\\r" };
const SURROGATE_ESCAPE = 0xdc00; // plus a byte that is not UTF-8, 0x80 to 0xff, as Python keeps it

function hex(value: number, digits: number): string {
  return value.toString(16).padStart(digits, "0");
}

/** A name or path safe to show on one line, as the Core escapes it: `a\tb`, `\x01`, `\xff`,
 * `\u2028`; nothing else changes. */
export function escaped(text: string): string {
  return text.replace(UNPRINTABLE, (character) => {
    const code = character.codePointAt(0) ?? 0;
    const byte = code - SURROGATE_ESCAPE;
    if (byte >= 0x80 && byte <= 0xff) return `\\x${hex(byte, 2)}`;
    if (SEPARATORS.test(character)) return `\\u${hex(code, 4)}`;
    return NAMED[character] ?? `\\x${hex(code, 2)}`;
  });
}

/** A program as messages name it, as the Core does (`program_text` in
 * src/hephaistos/core/utils/text.py): in single quotes, escaped, `'vim'`. A program named in
 * what users read goes in single quotes, through this helper. */
export function programText(program: string): string {
  return `'${escaped(program)}'`;
}

/** Words in a sentence: `a`, `a and b`, `a, b and c`. */
export function listText(words: string[]): string {
  return words.length > 1
    ? `${words.slice(0, -1).join(", ")} and ${words.at(-1)}`
    : (words[0] ?? "");
}

/** The end of an ID, as the CLI shows it in lists: `deadbeef`. */
export function shortId(id: string): string {
  return id.replaceAll("-", "").slice(-8);
}

/** Something by its name, else its short ID: a Machine, a Repository. */
export function nameOrId({ name, id }: { name: string | null; id: string }): string {
  return name ?? shortId(id);
}

/**
 * A size in bytes, as its amount and unit: `512`, `B`; `3.4`, `kB`; `12`, `kB`; `1.2`, `MB`. In
 * the unit its rounded amount stays below 1000 in: 999,600 bytes are `1.0` `MB`, not `1000` `kB`.
 */
export function sizeParts(bytes: number): [string, string] {
  if (bytes < 1000) return [`${bytes}`, "B"];
  const units: [number, string][] = [
    [1e3, "kB"],
    [1e6, "MB"],
  ];
  for (const [size, unit] of units) {
    if (Math.round(bytes / size) < 1000) return [amount(bytes / size), unit];
  }
  return [amount(bytes / 1e9), "GB"];
}

/** One decimal below 10 (as rounded: 9.96 is `10`), else whole: `3.4`, `12`. */
function amount(value: number): string {
  const tenth = value.toFixed(1);
  return Number(tenth) < 10 ? tenth : `${Math.round(value)}`;
}

/** A size in bytes, as `512 B`, `3.4 kB`, `12 kB`, `1.2 MB`: as the CLI's `size_text`. */
export function sizeText(bytes: number): string {
  return sizeParts(bytes).join(" ");
}
