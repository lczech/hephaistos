// Steps for cdp.mjs: the Status View alone, in a seeded Layout: its sections, the icons of the
// tab and of the status bar, and copying "Copy for an issue" to the clipboard, which needs a
// real click for focus and `Browser.grantPermissions` to read it back.
//
// usage: WIDTH=<px> .venv/bin/node scripts/gui_check/cdp.mjs <url> scripts/gui_check/steps_status.mjs <outdir> [light|dark]
//   WIDTH  the width of the window, also in the names of the shots (default 1100)
export default async function (b) {
  await b.go();
  await b.sleep(800);
  await b.eval(
    `localStorage.setItem("hephaistos.layout", JSON.stringify({format: 2, dock: {grid: {root: {type: "branch", data: [{type: "leaf", data: {views: ["0"], activeView: "0", id: "1"}, size: 800}], size: 600}, width: 800, height: 600, orientation: "HORIZONTAL"}, panels: {"0": {id: "0", contentComponent: "view", title: "Status", params: {kind: "status", params: {}}}}}})); location.reload()`,
  );
  await b.sleep(2500);
  await b.shot(`status-${process.env.WIDTH ?? 1100}`);
  const icons = await b.eval(
    `JSON.stringify([...document.querySelectorAll("footer button svg, .dv-tab svg")].map(s => s.getAttribute("class")))`,
  );
  console.log("icons", icons);
  // A real click: a .click() of a script does not focus the page, and the clipboard needs focus.
  await b.send("Browser.grantPermissions", {
    permissions: ["clipboardReadWrite", "clipboardSanitizedWrite"],
  });
  const at = JSON.parse(
    await b.eval(
      `(() => { const e = [...document.querySelectorAll("button")].find(x => x.textContent.includes("Copy for an issue")); e.scrollIntoView(); const r = e.getBoundingClientRect(); return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2}); })()`,
    ),
  );
  for (const type of ["mousePressed", "mouseReleased"]) {
    await b.send("Input.dispatchMouseEvent", {
      type,
      x: at.x,
      y: at.y,
      button: "left",
      clickCount: 1,
    });
  }
  await b.sleep(500);
  console.log("clipboard", await b.eval(`navigator.clipboard.readText()`));
  const said = await b.eval(
    `[...document.querySelectorAll("p")].map(p => p.textContent).filter(t => t.includes("opied")).join(" | ")`,
  );
  console.log("copy", said);
  await b.eval(`[...document.querySelectorAll("h2")].at(-1).scrollIntoView()`);
  await b.sleep(300);
  await b.shot(`status-about-${process.env.WIDTH ?? 1100}`);
}
