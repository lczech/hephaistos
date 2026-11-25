import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import ts from "typescript";
import { describe, expect, it, vi } from "vitest";

/** The preload script run as a sandboxed renderer runs it: one plain script, whose `require`
 * gives only `electron`, here the parts it uses, with what it was asked. */
function preloaded() {
  const source = readFileSync(new URL("preload.cts", import.meta.url), "utf8");
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2023 },
  });
  const exposed: [string, unknown][] = [];
  const getPathForFile = vi.fn(() => "/home/me/a b.txt");
  const electron = {
    contextBridge: { exposeInMainWorld: (key: string, api: unknown) => exposed.push([key, api]) },
    webUtils: { getPathForFile },
  };
  const required: string[] = [];
  const require = (name: string) => {
    required.push(name);
    if (name !== "electron") throw new Error(`module not found: ${name}`);
    return electron;
  };
  runInNewContext(outputText, { require, exports: {}, module: { exports: {} } });
  return { exposed, required, getPathForFile };
}

describe("the preload script", () => {
  it("requires only electron, as a sandboxed preload can", () => {
    expect(preloaded().required).toEqual(["electron"]);
  });

  it("gives the page one object of named functions", () => {
    const { exposed } = preloaded();
    expect(exposed.map(([key]) => key)).toEqual(["hephaistosDesktop"]);
    const api = exposed[0]?.[1] as Record<string, unknown>;
    expect(Object.keys(api)).toEqual(["pathForFile"]);
    expect(Object.values(api).every((value) => typeof value === "function")).toBe(true);
  });

  it("gives the path of a file by Electron", () => {
    const { exposed, getPathForFile } = preloaded();
    const api = exposed[0]?.[1] as { pathForFile: (file: unknown) => string };
    const file = {};
    expect(api.pathForFile(file)).toBe("/home/me/a b.txt");
    expect(getPathForFile).toHaveBeenCalledWith(file);
  });
});
