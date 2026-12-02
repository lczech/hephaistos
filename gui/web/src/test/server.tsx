// A stand-in for the Server, and the answers it gives.

import {
  defaultScheduler,
  notifyManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import type { ReactNode } from "react";
import { vi } from "vitest";
import type { Schemas } from "../api/client";
import { QUERY_DEFAULTS } from "../api/queries";
import { builtFor } from "../version";
import { delayed, refetching } from "./fuzz";

type Route = (request: Request) => Response | Promise<Response>;

export function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

// Requests no test answered, as `METHOD /path`, until the setup fails the test with them.
const unanswered: string[] = [];

/** Notes a request no test answered, to fail the test it came in, or the next one once ended. */
export function noteUnanswered(method: string, url: string) {
  unanswered.push(`${method} ${new URL(url, location.href).pathname}`);
}

/** The requests no test answered since last asked; they are then forgotten. */
export function takeUnanswered(): string[] {
  return unanswered.splice(0);
}

/**
 * Answers requests by `METHOD /path`, after random delays if fuzzed; returns those asked so far.
 * Any other gets a 404, and fails the test (`takeUnanswered` in the setup).
 */
export function serve(routes: Record<string, Route>): Request[] {
  const requests: Request[] = [];
  vi.stubGlobal("fetch", async (request: Request) => {
    requests.push(request);
    await delayed();
    const route = routes[`${request.method} ${new URL(request.url).pathname}`];
    if (route) return route(request);
    noteUnanswered(request.method, request.url);
    return json({ error: "no such route" }, 404);
  });
  return requests;
}

/** Renders with a fresh query client, which it also returns, to refresh by hand; if fuzzed, its
 * queries are refetched at random moments too. */
export function renderWithQueries(ui: ReactNode) {
  const client = new QueryClient(QUERY_DEFAULTS);
  refetching(client);
  return { ...render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>), client };
}

/**
 * Asks again for every query, the answers still to come, and returns once the View shows that it
 * asks. TanStack Query tells the View on a later task (`setTimeout`, its default scheduler), after
 * `act` ended; told at once instead, within `act`, the View draws the refetch before this returns.
 */
export function askAgain(client: QueryClient): void {
  notifyManager.setScheduler((notify) => notify());
  try {
    act(() => void client.invalidateQueries());
  } finally {
    notifyManager.setScheduler(defaultScheduler);
  }
}

/**
 * A route that fails, saying `message`, and what a View shows while it is asked again, e.g. each
 * time the window gains focus: `askAgain` refetches every query with the answers held back, until
 * `answer` gives them.
 */
export function failing(message: string, status = 500) {
  const failed = () => json({ error: message }, status);
  let held: (() => void)[] | null = null;
  return {
    route: (): Response | Promise<Response> => {
      const waiting = held;
      return waiting === null
        ? failed()
        : new Promise((resolve) => waiting.push(() => resolve(failed())));
    },
    askAgain(client: QueryClient): void {
      held = [];
      askAgain(client);
    },
    async answer(): Promise<void> {
      const waiting = held ?? [];
      held = null;
      await act(async () => {
        for (const resolve of waiting) resolve();
      });
    },
  };
}

export const NOW = Date.parse("2026-10-13T12:00:00Z");

export function secondsAgo(value: number): string {
  return new Date(NOW - value * 1000).toISOString();
}

/** A setting as `/api/config` lists it, applied from its default. */
export function setting(key: string, value: string | number | boolean): Schemas["SettingJson"] {
  const type = typeof value === "number" ? "int" : typeof value === "boolean" ? "bool" : "text";
  return { key, description: "", type, value, source: "default", applied: value };
}

/** The config as `/api/config` gives it, of these settings, read from no file. */
export function config(settings: Schemas["SettingJson"][] = []): Schemas["ConfigJson"] {
  return { host: "laptop", settings, sources: [], other_hosts: [], unknown_variables: [] };
}

export function info(api = builtFor()): Schemas["InfoJson"] {
  return {
    version: "0.1.0 (abc1234)",
    api,
    machine: { id: "01", name: "laptop" },
    home: "/home/me",
  };
}

/** Where hephaistos keeps its files, in the home directory of `info`; sized as `/api/status`
 * gives them, else as `/api/daemon` does. */
export function paths(sized = true): Schemas["HephaistosPathsJson"] {
  const key = "d1c604c9";
  const size = (bytes: number) => (sized ? bytes : null);
  return {
    code: { path: "/home/me/Repos/hephaistos", exists: true, size: null, checkout: true },
    config: { path: "/home/me/.config/hephaistos", exists: true, size: null },
    data: { path: `/home/me/.local/share/hephaistos/${key}`, exists: true, size: size(1_100_000) },
    logs: { path: `/home/me/.local/state/hephaistos/${key}`, exists: true, size: size(844_000) },
    desktop: {
      path: `/home/me/.local/state/hephaistos/${key}/desktop`,
      exists: true,
      size: size(534_000_000),
    },
  };
}

export function daemon(): Schemas["DaemonJson"] {
  return {
    unit: null,
    daemon: {
      running: true,
      under_systemd: true,
      pid: 4242,
      version: "0.1.0 (abc1234)",
      started_at: secondsAgo(7200),
      stopped_at: null,
      last_seen_at: secondsAgo(1),
      ended_without_stopping: false,
    },
    watcher: {
      interval: 60,
      last_pass: {
        finished_at: secondsAgo(20),
        duration: 0.8,
        error: null,
        trigger: "watcher",
        problems: [],
      },
      next_pass_at: new Date(NOW + 40_000).toISOString(),
      stalled: false,
    },
    server: {
      address: "127.0.0.1:8264",
      listening: true,
      error: null,
      requests: 312,
      last_request_at: secondsAgo(2),
      refused: 0,
      live: 1,
    },
    checks: { checked_at: secondsAgo(7200), checks: [] },
    paths: paths(false),
  };
}

/** The setup of this Machine and what runs, as `/api/status` gives them: all well. */
export function status(checks: Schemas["CheckJson"][] = []): Schemas["StatusJson"] {
  return {
    checks: [
      { name: "git", outcome: "ok", text: "2.43.0, /usr/bin/git", fix: null },
      { name: "sqlite", outcome: "ok", text: "3.45.1", fix: null },
      ...checks,
    ],
    about: {
      version: "0.1.0 (abc1234)",
      api: `${builtFor().major}.${builtFor().minor}`,
      schema: 3,
      python: "3.12.3",
      sqlite: "3.45.1",
      git: "2.43.0",
      tmux: "3.4",
      systemd: "systemd 255",
      os: "Ubuntu 24.04.5 LTS",
      kernel: "7.0.0-38-generic",
      desktop: "GNOME on wayland",
      locale: "en_GB.UTF-8",
      time_zone: "Europe/Berlin",
    },
    paths: paths(),
    log: { since: secondsAgo(86_400), warnings: 0, errors: 0 },
    daemon: daemon(),
  };
}

/** An Event as `/api/events` lists it; IDs count up, so later ones are newer. */
export function event(n: number, fields: Partial<Schemas["EventJson"]> = {}): Schemas["EventJson"] {
  const id = `0199e000-0000-7000-8000-${String(n).padStart(12, "0")}`;
  return {
    id,
    recorded_at: secondsAgo(600 - n),
    recorded_by: { id: "0199e000-0000-7000-8000-00000000aaaa", name: "laptop" },
    occurred_at: null,
    priority: 10,
    kind: "clone.committed",
    subject: {
      id: "0199e000-0000-7000-8000-00000000cccc",
      type: "clone",
      name: null,
      path: "/home/me/project",
      chassis: null,
    },
    repository: { id: "0199e000-0000-7000-8000-00000000dddd", name: "project" },
    summary: `Commit number ${n} (abc${n})`,
    details: [],
    payload: {},
    key: null,
    ...fields,
  };
}

const LAPTOP = { id: "0199e000-0000-7000-8000-00000000aaaa", name: "laptop" };

/** A Checkout's State as the API gives it: clean on `main`, up to date with its upstream. */
function checkoutState(path: string) {
  return {
    observed_at: secondsAgo(30),
    observed_by: LAPTOP,
    active_at: null,
    present: true,
    head: "abc1234",
    branch: "main",
    upstream: "origin/main",
    ahead: 0,
    behind: 0,
    staged: 0,
    unstaged: 0,
    untracked: 0,
    unmerged: 0,
    error: null,
    path,
  };
}

/** A Worktree of the Clone at `/home/me/<repository>`, at `<that>/.worktrees/<name>`. */
export function worktree(
  repository: string,
  name: string,
  fields: Partial<Schemas["WorktreeJson"]> = {},
): Schemas["WorktreeJson"] {
  return {
    ...checkoutState(`/home/me/${repository}/.worktrees/${name}`),
    id: `wt-${repository}-${name}`,
    repository: { id: `repo-${repository}`, name: repository },
    clone: { id: `clone-${repository}`, path: `/home/me/${repository}` },
    name,
    lock_reason: null,
    branch: name,
    ...fields,
  };
}

/** A Clone of `repository`, at `/home/me/<repository>`. */
export function clone(
  repository: string,
  fields: Partial<Schemas["CloneJson"]> = {},
): Schemas["CloneJson"] {
  const path = `/home/me/${repository}`;
  return {
    ...checkoutState(path),
    id: `clone-${repository}`,
    repository: { id: `repo-${repository}`, name: repository },
    filesystem: { id: "fs", name: "laptop-local" },
    resolved_path: path,
    created_at: secondsAgo(86_400),
    bare: false,
    branches: ["main"],
    root_commits: ["0000001"],
    remotes: { origin: `git@host:me/${repository}.git` },
    worktrees: [],
    ...fields,
  };
}

/** A Repository named so, with these Clones. */
export function repository(
  name: string,
  clones: Schemas["CloneJson"][] = [],
  fields: Partial<Schemas["RepositoryJson"]> = {},
): Schemas["RepositoryJson"] {
  const times = clones.flatMap((each) => [each, ...each.worktrees]).map((each) => each.active_at);
  return {
    id: `repo-${name}`,
    name,
    created_at: secondsAgo(86_400),
    active_at:
      times
        .filter((at) => at !== null)
        .sort()
        .at(-1) ?? null,
    remotes: [`host/me/${name}`],
    clones,
    ...fields,
  };
}

/** A commit as the API gives it, authored and committed by one person `at` that time, its hash
 * its subject; with no parents, refs or body unless `fields` give them. */
export function commit(
  hash: string,
  at: string,
  fields: Partial<Schemas["CommitJson"]> = {},
): Schemas["CommitJson"] {
  const person = { name: "Lucas", email: "lucas@example.org", at };
  return {
    hash,
    parents: [],
    subject: hash,
    body: "",
    author: person,
    committer: person,
    refs: [],
    renamed_from: null,
    ...fields,
  };
}

/** A change of a file as the API gives it: modified, by one line added. */
export function change(
  path: string,
  fields: Partial<Schemas["ChangeJson"]> = {},
): Schemas["ChangeJson"] {
  return {
    path,
    status: "M",
    orig_path: null,
    added: 1,
    deleted: 0,
    binary: false,
    size: null,
    old_size: null,
    files: null,
    more_files: false,
    ...fields,
  };
}

/** An entry of a Directory, as `/api/files` lists it: a file unless said otherwise. */
export function fileEntry(
  name: string,
  fields: Partial<Schemas["FileEntryJson"]> = {},
): Schemas["FileEntryJson"] {
  return {
    name,
    kind: "file",
    hidden: name.startsWith("."),
    target: null,
    to: null,
    size: null,
    items: null,
    modified: null,
    status: null,
    index: null,
    working_tree: null,
    ignored: null,
    changed: null,
    ...fields,
  };
}
