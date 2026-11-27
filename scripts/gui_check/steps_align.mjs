// Steps for cdp.mjs: how far each kind of icon sits from the middle of the capitals of the text
// beside it, in px (0 is centred): in the Repositories View (forge, events, chevron), a tab,
// the status bar, a sort button, an event kind and a filter. The default Layout of a scratch
// home with a Repository whose remote is on a forge shows them all.
//
// usage: .venv/bin/node scripts/gui_check/cdp.mjs <url> scripts/gui_check/steps_align.mjs <outdir> [light|dark]
const measure = `(() => {
  const ctx = document.createElement("canvas").getContext("2d");
  // How far an icon's centre is below the middle of the capitals of the text beside it (px).
  function offset(textEl, svg) {
    if (!textEl || !svg) return "missing";
    const node = [...textEl.childNodes].find((n) => n.nodeType === 3 && n.textContent.trim()) ?? textEl.firstChild;
    const range = document.createRange(); range.selectNodeContents(node);
    const box = range.getClientRects()[0];
    const style = getComputedStyle(textEl);
    ctx.font = style.font;
    const m = ctx.measureText("H");
    const baseline = box.top + m.fontBoundingBoxAscent;
    const capMid = baseline - m.actualBoundingBoxAscent / 2;
    const r = svg.getBoundingClientRect();
    return (r.top + r.height / 2 - capMid).toFixed(2) + " (icon " + r.height.toFixed(1) + "px, font " + style.fontSize + ")";
  }
  const repo = [...document.querySelectorAll('li:not([data-depth])')].find((li) => li.querySelector('[data-column="remote"] svg'));
  const out = {
    forge: offset(repo.querySelector('[data-column="name"] span'), repo.querySelector('[data-column="remote"] svg')),
    events: offset(repo.querySelector('[data-column="name"] span'), repo.querySelector('[data-column="events"] svg')),
    chevron: offset(repo.querySelector('[data-column="name"] span'), repo.querySelector('[data-column="square"] svg')),
    tab: offset([...document.querySelectorAll('.dv-default-tab-content')][0], document.querySelector('.dv-tab svg')),
    status: offset([...document.querySelectorAll('footer span')].at(-1), document.querySelector('footer button svg')),
    sort: offset([...document.querySelectorAll('button')].find(b => b.textContent.startsWith('active')), [...document.querySelectorAll('button')].find(b => b.textContent.startsWith('active'))?.querySelector('svg')),
  };
  const ev = [...document.querySelectorAll('li [data-column="kind"]')][0];
  out.eventKindIcon = offset(ev?.querySelector('span') ?? ev, ev?.querySelector('svg'));
  const funnelHead = [...document.querySelectorAll('[data-filterable] svg')][1];
  out.funnel = offset(funnelHead?.closest('[data-column]')?.querySelector('span'), funnelHead);
  return JSON.stringify(out, null, 1);
})()`;
export default async function (b) {
  await b.go();
  await b.sleep(1800);
  b.log(await b.eval(measure));
}
