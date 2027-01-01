// Shared header for every page: brand, version, this month's 3DFP requests left, and the page tabs.
// A page puts <div id="top" data-tab="slots|spools|sync|labels|spool-labels|tags|rfid|orca|measure"></div> where the header goes and loads this file.
(() => {
  // In the Android app the RFID page takes the place of Tags, and OrcaSlicer and Measure are left out: they're for the computer.
  const inApp = !!(window.Android && window.Android.rfid);
  const TABS = [["slots", "/", "Slots"], ["spools", "/spools", "Spools"], ["sync", "/link", "3DFP"], ["labels", "/labels", "Slot Labels"],
    ["spool-labels", "/labels/spools", "Spool Labels"],
    ...(inApp ? [["rfid", "/rfid", "RFID"]] : [["tags", "/tags", "Tags"], ["orca", "/orca", "OrcaSlicer"], ["measure", "/measure", "Measure"]])];
  const css = `
#top{margin:0 0 14px}
#top .tb-bar{display:flex;align-items:center;justify-content:space-between;gap:10px}
#top .tb-brand{display:flex;align-items:center;gap:10px;color:inherit;text-decoration:none;font-size:26px;font-weight:700}
#top .tb-brand img{width:36px;height:36px}#top .tb-brand em{font-style:normal;color:var(--hot)}
#top .tb-meta{display:flex;flex-direction:column;align-items:flex-end;gap:3px;font-size:12px;color:var(--dim);text-align:right}
#top .quota{border:1px solid var(--line);border-radius:999px;padding:2px 9px;white-space:nowrap}
#top .quota b{color:var(--fg);font-weight:600}
#top .quota.ok{border-color:#4ade80;color:#4ade80}#top .quota.ok b{color:#4ade80}
#top .quota.low{border-color:#facc15;color:#facc15}#top .quota.low b{color:#facc15}
#top .quota.out{border-color:var(--bad);color:var(--bad)}#top .quota.out b{color:var(--bad)}
#top .tb-meta a{color:var(--acc)}
#top nav{display:flex;gap:4px;margin-top:12px;border-bottom:1px solid var(--line);overflow-x:auto;overflow-y:hidden;scrollbar-width:none}
#top nav::-webkit-scrollbar{display:none}
#top nav a{padding:9px 11px;color:var(--dim);text-decoration:none;font-size:15px;font-weight:600;white-space:nowrap;
  border-bottom:3px solid transparent}
#top nav a:hover{color:var(--fg)}
@media (max-width:400px){#top .tb-brand{font-size:22px;gap:8px}#top .tb-brand img{width:30px;height:30px}
  #top .tb-meta{font-size:11px}#top nav{gap:0;justify-content:space-between}#top nav a{padding:9px 6px;font-size:14px}}
#top nav a[aria-current=page]{color:var(--acc);border-bottom-color:var(--acc)}`;
  // A page left open after its sign-in ran out: go and sign in, then come back here.
  const plainFetch = window.fetch;
  window.fetch = async (...args) => {
    const r = await plainFetch(...args);
    if (r.status === 401) location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search);
    return r;
  };
  const top = document.getElementById("top");
  if (!top) return;
  const style = document.createElement("style");
  style.textContent = css;
  document.head.append(style);
  const here = top.dataset.tab;
  top.innerHTML =
    `<div class="tb-bar"><a class="tb-brand" href="/"><img src="/static/icons/icon-192.png" alt=""><span>Spool<em>Switch</em></span></a>` +
    `<div class="tb-meta"><span class="quota" id="topQuota" hidden></span><span><a href="/account">Account</a> · <span id="topVer"></span></span></div></div>` +
    `<nav>${TABS.map(([k, href, t]) => `<a href="${href}"${k === here ? ' aria-current="page"' : ""}>${t}</a>`).join("")}</nav>`;

  const nav = top.querySelector("nav"), cur = nav.querySelector("[aria-current]");
  if (cur) nav.scrollLeft = cur.offsetLeft + cur.offsetWidth - nav.offsetLeft - nav.clientWidth;   // on a phone, bring the tab into view

  async function refresh() {
    try {
      const m = await (await fetch("/api/meta", { cache: "no-store" })).json();
      document.getElementById("topVer").textContent = "v" + m.version;
      const q = m.tdfp && m.tdfp.quota, el = document.getElementById("topQuota");
      if (!m.tdfp.enabled || !q) { el.hidden = true; return; }
      el.hidden = false;
      // green; yellow from 200 left; red from 10% left
      el.className = "quota " + (q.remaining <= q.limit * 0.1 ? "out" : q.remaining <= 200 ? "low" : "ok");
      el.innerHTML = `3DFP API <b>${q.remaining}</b> / ${q.limit} left`;
      el.title = q.reset_since ? "Reset on the 1st; no request made this month yet"
        : `${q.used} used this month (resets on the 1st, 00:00 UTC). Last seen ${new Date(q.at * 1000).toLocaleString()}`;
    } catch (e) { /* header extras are optional */ }
  }
  refresh();
  setInterval(refresh, 60000);
})();
