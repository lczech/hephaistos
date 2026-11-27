// Compares the memo caches that the React Compiler gives each function with those at HEAD, for
// the files given: a function whose cache shrank or vanished may have lost its memoization
// silently, e.g. by an object passed to a function the compiler does not know.
//
// usage: .venv/bin/node scripts/gui_check/compiled_caches.cjs <file.tsx>...
//   <file.tsx>  files of the GUI, relative to the current directory, e.g. all changed ones:
//               $(git diff --name-only HEAD -- "gui/web/src/*.tsx")
// Prints one line per function whose cache size differs: `<file>: <function> <before> -> <now>`.
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const files = process.argv.slice(2);
if (files.length === 0) {
  console.error("usage: compiled_caches.cjs <file.tsx>...");
  process.exit(2);
}
const gui = path.join(__dirname, "../../gui");
const babel = require(require.resolve("@babel/core", { paths: [gui] }));
const compiler = require.resolve("babel-plugin-react-compiler", { paths: [gui] });

/** The size of the cache of each function the compiler memoized, by name. */
function caches(code, filename) {
  const out = babel.transformSync(code, {
    filename,
    babelrc: false,
    configFile: false,
    parserOpts: { plugins: ["typescript", "jsx"] },
    plugins: [[compiler, { panicThreshold: "none" }]],
  });
  const found = {};
  for (const m of out.code.matchAll(/function (\w+)\([^)]*\) \{\n\s*const \$ = _c\((\d+)\)/g))
    found[m[1]] = Number(m[2]);
  return found;
}

for (const file of files) {
  const now = caches(fs.readFileSync(file, "utf8"), file);
  let before = {};
  try {
    before = caches(
      execFileSync("git", ["show", `HEAD:./${file}`], { encoding: "utf8", stdio: "pipe" }),
      file,
    );
  } catch {} // a new file
  for (const name of new Set([...Object.keys(before), ...Object.keys(now)])) {
    if (before[name] !== now[name])
      console.log(`${file}: ${name} ${before[name] ?? "-"} -> ${now[name] ?? "-"}`);
  }
}
