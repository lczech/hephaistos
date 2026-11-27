// Steps for cdp.mjs: whether the virtualized rows of Pierre keep changing while the scroll
// position of a Diff stays, near its end (rows flickered so with `gui.code.size = 10`, when
// Pierre took a wrong line height); run it after upgrading `@pierre/diffs`. It logs, per pause,
// the distinct states of scrollTop/scrollHeight/rows drawn over a second, and how often they
// changed: one scrollHeight across positions is right.
//
// usage: CLONE=<id> FILE=<path> .venv/bin/node scripts/gui_check/cdp.mjs <url> scripts/gui_check/steps_flicker.mjs <outdir>
//   CLONE    the ID of a Clone of the scratch home (`hephaistos clone list --json`)
//   FILE     a path in it, of a file with a long diff
//   FROM/TO  the revisions compared (default those of the Diff View)
//   OFFSETS  pixels above the end to pause at, comma-separated (default 0,100,…,1000)
//   SETTLE   milliseconds to wait at each pause before sampling (default 600)
//   SAMPLE   milliseconds to sample for (default 1000)
//   DPR      the device pixel ratio (default 1)
//   SHOTS    if set, a screenshot at each pause, named NAME-<offset> (default NAME flicker)
const layout = (params) => ({
  format: 2,
  dock: {
    grid: {
      root: {
        type: "branch",
        size: 800,
        data: [{ type: "leaf", data: { views: ["d"], activeView: "d", id: "1" }, size: 1400 }],
      },
      width: 1400,
      height: 760,
      orientation: "HORIZONTAL",
    },
    panels: {
      d: { id: "d", contentComponent: "view", title: "Diff", params: { kind: "diff", params } },
    },
    activeGroup: "1",
  },
});
// Per frame for a second: scrollTop, scrollHeight, and how many rows Pierre has drawn; the
// distinct states seen, and how often they changed.
const sample = `new Promise((resolve) => {
  const s = document.querySelector("[class*=_diff_]");
  const rows = () => [...document.querySelectorAll("diffs-container")].reduce((n, c) => n + (c.shadowRoot?.querySelectorAll("[data-line]").length ?? 0), 0);
  const seen = [];
  const frame = (t0) => (t) => {
    seen.push([Math.round(s.scrollTop), s.scrollHeight, rows()].join("/"));
    if (t - t0 < ${Number(process.env.SAMPLE ?? 1000)}) requestAnimationFrame(frame(t0)); else {
      let changes = 0; for (let i = 1; i < seen.length; i++) if (seen[i] !== seen[i - 1]) changes++;
      resolve(JSON.stringify({ frames: seen.length, changes, states: [...new Set(seen)].slice(0, 8) }));
    }
  };
  requestAnimationFrame((t) => frame(t)(t));
})`;
export default async function (b) {
  if (!process.env.CLONE || !process.env.FILE) throw new Error("set CLONE and FILE");
  const name = process.env.NAME ?? "flicker";
  await b.send("Emulation.setDeviceMetricsOverride", {
    width: 1400,
    height: 800,
    deviceScaleFactor: Number(process.env.DPR ?? 1),
    mobile: false,
  });
  await b.go();
  const params = {
    clone: process.env.CLONE,
    path: process.env.FILE,
    ...(process.env.FROM && { from: process.env.FROM }),
    ...(process.env.TO && { to: process.env.TO }),
  };
  await b.eval(
    `localStorage.setItem("hephaistos.layout", ${JSON.stringify(JSON.stringify(layout(params)))})`,
  );
  await b.eval(`location.reload()`);
  await b.sleep(4000);
  b.log(
    "tag " +
      (await b.eval(
        `[...document.querySelectorAll("*")].filter((e) => e.shadowRoot).map((e) => e.tagName).slice(0, 3).join()`,
      )),
  );
  for (const offset of (process.env.OFFSETS ?? "0,100,200,300,400,500,600,800,1000")
    .split(",")
    .map(Number)) {
    await b.eval(
      `(() => { const s = document.querySelector("[class*=_diff_]"); s.scrollTop = s.scrollHeight - s.clientHeight - ${offset}; })()`,
    );
    await b.sleep(Number(process.env.SETTLE ?? 600));
    b.log(`end-${offset} ${await b.eval(sample)}`);
    if (process.env.SHOTS) await b.shot(`${name}-${offset}`);
  }
}
