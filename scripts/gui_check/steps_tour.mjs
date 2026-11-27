// Steps for cdp.mjs: a tour of every View, two side by side per shot, then in two lines, then
// with menus and pickers open and things hovered, for comparing the look before and after a
// change to styles.
//
// usage: CLONE=<id> .venv/bin/node scripts/gui_check/cdp.mjs <url> scripts/gui_check/steps_tour.mjs <outdir> [light|dark]
//   CLONE  the ID of a Clone of the scratch home, for the History, Changes and Diff Views
//          (`HEPHAISTOS_HOME=<home> hephaistos clone list --json`)
const clone = process.env.CLONE;
const panel = (id, kind, params = {}) => ({
  id,
  contentComponent: "view",
  title: id,
  params: { kind, params },
});
const layout = (a, b) => ({
  format: 2,
  dock: {
    grid: {
      root: {
        type: "branch",
        size: 800,
        data: [
          { type: "leaf", data: { views: ["a"], activeView: "a", id: "1" }, size: 700 },
          { type: "leaf", data: { views: ["b"], activeView: "b", id: "2" }, size: 700 },
        ],
      },
      width: 1400,
      height: 800,
      orientation: "HORIZONTAL",
    },
    panels: { a: panel("a", ...a), b: panel("b", ...b) },
    activeGroup: "1",
  },
});
const pairs = {
  lists: [["repositories"], ["events"]],
  history: [
    ["history", { clone }],
    ["changes", { clone }],
  ],
  diff: [["diff", { clone, from: "HEAD", to: "working-tree" }], ["log"]],
  settings: [["config"], ["daemon"]],
  db: [["db"], ["db", { table: "events" }]],
};
const centre = (selector) =>
  `(() => { const e = document.querySelector(${JSON.stringify(selector)}); if (!e) return null; const r = e.getBoundingClientRect(); return { x: r.left + Math.min(10, r.width / 2), y: r.top + r.height / 2 }; })()`;
export default async function (b) {
  if (!clone) throw new Error("set CLONE to the ID of a Clone of the scratch home");
  await b.send("Emulation.setDeviceMetricsOverride", {
    width: 1400,
    height: 800,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await b.go();
  const mouse = async (type, at, button = "none") =>
    at && b.send("Input.dispatchMouseEvent", { type, x: at.x, y: at.y, button, clickCount: 1 });
  const show = async (name, lines = false) => {
    await b.eval(
      `Object.keys(localStorage).filter((k) => k.startsWith("hephaistos.lists.")).forEach((k) => localStorage.removeItem(k))`,
    );
    if (lines)
      for (const kind of ["repositories", "events", "history", "changes", "log"])
        await b.eval(`localStorage.setItem("hephaistos.lists.${kind}.layout", '"lines"')`);
    await b.eval(
      `localStorage.setItem("hephaistos.layout", ${JSON.stringify(JSON.stringify(layout(...pairs[name])))})`,
    );
    await b.eval(`location.reload()`);
    await b.sleep(3500);
    await mouse("mouseMoved", { x: 1399, y: 799 });
  };
  for (const name of Object.keys(pairs)) {
    await show(name);
    await b.shot(name);
  }
  for (const name of ["lists", "history", "diff"]) {
    await show(name, true);
    await b.shot(`${name}-lines`);
  }
  // Hovered: a row, a bar button, a View link.
  await show("lists");
  await mouse("mouseMoved", await b.eval(centre('ol [data-column="branch"]')));
  await b.sleep(300);
  await b.shot("hover-row");
  await mouse("mouseMoved", await b.eval(centre('[aria-label^="Events of"]')));
  await b.sleep(300);
  await b.shot("hover-link");
  // Menus: "+", a filter, the header's; a picker.
  await mouse(
    "mousePressed",
    await b.eval(centre('[aria-label="Open a View"], [aria-label^="Open"]')),
    "left",
  );
  await mouse(
    "mouseReleased",
    await b.eval(centre('[aria-label="Open a View"], [aria-label^="Open"]')),
    "left",
  );
  await b.sleep(400);
  await mouse("mouseMoved", await b.eval(centre("[role=menuitem]:nth-child(2)")));
  await b.sleep(300);
  await b.shot("menu-plus");
  await b.send("Input.dispatchKeyEvent", {
    type: "keyDown",
    key: "Escape",
    code: "Escape",
    windowsVirtualKeyCode: 27,
  });
  await b.sleep(300);
  await b.eval(`document.querySelector('[aria-label="Filter by kind"]').click()`);
  await b.sleep(500);
  await mouse("mouseMoved", await b.eval(centre("[role=dialog] li label")));
  await b.sleep(300);
  await b.shot("menu-filter");
  await b.send("Input.dispatchKeyEvent", {
    type: "keyDown",
    key: "Escape",
    code: "Escape",
    windowsVirtualKeyCode: 27,
  });
  await b.sleep(300);
  const kind = await b.eval(centre('[data-column="kind"]'));
  await mouse("mousePressed", kind, "right");
  await mouse("mouseReleased", kind, "right");
  await b.sleep(400);
  await mouse("mouseMoved", await b.eval(centre("[role=menuitemcheckbox]:nth-child(2)")));
  await b.sleep(300);
  await b.shot("menu-header");
  await b.send("Input.dispatchKeyEvent", {
    type: "keyDown",
    key: "Escape",
    code: "Escape",
    windowsVirtualKeyCode: 27,
  });
  await show("history");
  await b.eval(
    `document.querySelector('[aria-label="Compare from"], [aria-label^="Compare from"]')?.click()`,
  );
  await b.sleep(800);
  await mouse(
    "mouseMoved",
    await b.eval(
      centre("[role=dialog] [role=row]:nth-child(3), [role=dialog] [role=option]:nth-child(3)"),
    ),
  );
  await b.sleep(300);
  await b.shot("picker");
}
