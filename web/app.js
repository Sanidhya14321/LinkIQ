// LinkIQ web app (Impeccable "Operate" mode). Vanilla JS modules, no build step. Visual system: DESIGN.md.
import { narrate } from "./narrate.js";
import { renderLanding } from "./landing.js";
import { themeSwitch, mountThemeSwitch, setTheme, THEME_MODES } from "./theme.js";
import { $, $$, api, esc, human, plural, toast, modal, confirmDialog, promptDialog, spinner, skeleton, redacted, tableHtml, codeBlock, copy, ago, when, icon, fmtNum } from "./ui.js";

const S = { me: null, ws: localStorage.getItem("linkiq:ws"), view: localStorage.getItem("linkiq:view") || "home", conv: null, thread: [], convs: [],
            busy: false, style: localStorage.getItem("linkiq:answerStyle") || "text", suggestions: [], wsInfo: null, prefill: "" };
const KIND = { database: ["database", "Database"], dataset: ["layers", "Dataset"], system: ["plug-zap", "System"] };

/** Run an action; on failure show why, run `onError` (to undo a spinner) and send a signed-out person to sign in. */
async function guard(fn, onError) { try { return await fn(); } catch (e) { toast(e.message); onError?.(e); if (e.status === 401) boot(); } }

// ---------------------------------------------------------------- boot
async function boot() {
  const invite = (location.hash.match(/^#invite=(liq_inv_[\w-]+)/) || [])[1];
  if (invite) sessionStorage.setItem("linkiq:invite", invite);
  try { S.me = await api("GET", "/api/me"); } catch { S.me = null; }
  if (!S.me) return renderLanding(location.hash === "#login" ? "login" : "signup", () => { S.view = "home"; boot(); });
  document.body.classList.remove("land");
  const code = sessionStorage.getItem("linkiq:invite");
  if (code) {
    sessionStorage.removeItem("linkiq:invite"); history.replaceState(null, "", location.pathname);
    await guard(async () => { const r = await api("POST", "/api/invites/accept", {code}); toast(`You joined ${r.label} as ${r.role}.`);
      S.ws = r.workspace; S.view = "ask"; S.me = await api("GET", "/api/me"); });
  }
  if (location.hash && /^#(login|signup)$/.test(location.hash)) history.replaceState(null, "", location.pathname);
  const routed = routeView(); if (routed) S.view = routed;
  const ids = S.me.workspaces.map(w => w.id);
  if (!ids.includes(S.ws)) S.ws = ids[0] || null;
  await loadWorkspace();
  render();
}

async function loadWorkspace() {
  S.wsInfo = null; S.suggestions = [];
  if (S.ws) {
    localStorage.setItem("linkiq:ws", S.ws);
    [S.wsInfo, S.convs] = await Promise.all([api("GET", `/api/workspaces/${S.ws}`), api("GET", `/api/conversations?ws=${S.ws}`)]);
    api("GET", `/api/workspaces/${S.ws}/suggestions`).then(s => { S.suggestions = s; if (S.view === "ask" && !S.thread.length) viewAsk(); }).catch(() => {});
  } else S.convs = [];
}

const current = () => S.me.workspaces.find(w => w.id === S.ws);
// Each render gets a ticket; an async view whose data arrives after the person moved on must not overwrite the new page.
S.seq = 0;
const ticket = () => { const mine = S.seq; return () => mine === S.seq; };
// The page lives in the URL (#/data), so Back and Forward move between pages, and a link or reload opens the same page.
const routeView = () => (location.hash.match(/^#\/([a-z]+)$/) || [])[1];
function go(view, {push = true} = {}) {
  S.view = view; localStorage.setItem("linkiq:view", view);
  if (push && location.hash !== `#/${view}`) history.pushState({view}, "", `#/${view}`);
  render(); focusPage();
}
function focusPage() { if (S.view !== "ask") requestAnimationFrame(() => $("#view h1")?.focus({preventScroll: true})); window.scrollTo(0, 0); }
window.addEventListener("popstate", () => { const v = routeView(); if (S.me && v && TITLES[v] && v !== S.view) go(v, {push: false}); });
async function switchTo(ws, view) { S.ws = ws; S.conv = null; S.thread = []; await loadWorkspace(); if (view) S.view = view; render(); }

// ---------------------------------------------------------------- shell
const NAV = [
  [null, [["home", "Overview", "layout-dashboard"]]],
  ["Workspace", [["ask", "Ask", "message-square"], ["search", "Search", "search"], ["data", "Data", "database"], ["tools", "Saved tools", "bookmark"]]],
  ["Build", [["datasets", "Datasets", "layers"]]],
  ["Team", [["team", "Team", "users"], ["activity", "Activity", "activity"]]],
  ["Platform", [["models", "Models", "cpu"], ["ai", "Use in Claude / Cursor", "plug"], ["how", "How it works", "book-open"]]],
];
const TITLES = Object.fromEntries(NAV.flatMap(([, items]) => items.map(([k, l]) => [k, l])));
const NEEDS_WS = new Set(["ask", "search", "data", "tools", "team", "activity"]);

function render() {
  S.seq++;
  const me = S.me, ws = current(), sie = me.sie;
  if (!TITLES[S.view]) S.view = "home";
  if (location.hash !== `#/${S.view}` && !/^#invite=/.test(location.hash)) history.replaceState({view: S.view}, "", `#/${S.view}`);
  document.title = `${TITLES[S.view]}${ws && NEEDS_WS.has(S.view) ? ` · ${ws.label}` : ""} · LinkIQ`;
  const k = ws ? KIND[ws.kind] || KIND.database : null;
  $("#root").innerHTML = `<a class="skip" href="#view">Skip to content</a><div class="shell">
    <aside class="side${S.menu ? " open" : ""}" aria-label="LinkIQ">
      <div class="sidehead"><a class="brand" href="#/home" id="brandlink"><span class="mark" aria-hidden="true"></span>LinkIQ</a>
      <button class="ghost small menubtn" id="menubtn" aria-expanded="${S.menu ? "true" : "false"}" aria-controls="sidebody">${icon(S.menu ? "x" : "menu", 16)}Menu</button></div>
      <div class="sidebody" id="sidebody">
      <button class="primary" id="newconn">${icon("plus", 16)}Connect</button>
      <nav class="nav" aria-label="Main">${NAV.map(([group, items]) => `${group ? `<h4>${group}</h4>` : ""}${items.map(([key, label, ic]) =>
        `<button data-view="${key}" class="${S.view === key ? "on" : ""}" ${S.view === key ? 'aria-current="page"' : ""}>${icon(ic, 16)}${label}</button>`).join("")}`).join("")}</nav>
      ${S.ws ? `<nav class="nav convs" aria-label="Conversations"><h4>Conversations</h4>
        <button data-newconv>${icon("plus", 14)}New conversation</button>
        ${S.convs.slice(0, 12).map(c => `<button data-conv="${c.id}" class="${S.conv === c.id ? "on" : ""}" title="${esc(c.title)}">${c.pinned ? icon("pin", 12) + " " : ""}${esc(c.title)}</button>`).join("")}
      </nav>` : ""}
      <div class="foot">
        <div class="status"><span title="${esc(sie.server)}"><span class="dot ${sie.up ? "ok" : "off"}"></span>SIE ${sie.up ? "on" : "off"}</span>
          <span title="${esc(sie.generation)}"><span class="dot ${sie.generation_up ? "ok" : "off"}"></span>LLM ${sie.generation_up ? "on" : "off"}</span></div>
        <div class="themerow"><span>Theme</span>${themeSwitch()}</div>
        <div class="who"><span>${esc(me.name)}</span><button class="link" id="out">${icon("log-out", 14)} Sign out</button></div>
      </div></div>
    </aside>
    <main id="main">
      <div class="top">
        ${me.workspaces.length ? `<label class="sr-only" for="ws">Workspace</label><select id="ws">${me.workspaces.map(w => `<option value="${w.id}" ${w.id === S.ws ? "selected" : ""}>${esc(w.label)}${w.kind === "dataset" ? " (dataset)" : w.kind === "system" ? " (system)" : ""} · ${w.role}</option>`).join("")}</select>` : ""}
        ${ws ? `<span class="kind">${icon(k[0], 14)}${k[1]} · ${ws.kind === "system" ? `${plural(ws.tools, "tool")} on` : plural(ws.tables, "shared table")}</span>` : ""}
        <div class="grow"></div>
        <span class="crumb">${ws && NEEDS_WS.has(S.view) ? `${esc(ws.label)} ${icon("chevron-right", 12)}` : ""}<b>${TITLES[S.view]}</b></span>
        <button class="ghost small" id="kbtn" title="Jump to anything">${icon("search", 14)}<span class="kbd">${navigator.platform.includes("Mac") ? "⌘" : "Ctrl"} K</span></button>
      </div>
      <div id="view" tabindex="-1"></div>
    </main>
  </div>`;
  $("#out").onclick = () => guard(async () => { await api("POST", "/api/logout"); history.replaceState(null, "", "#login"); boot(); });
  $("#brandlink").onclick = e => { e.preventDefault(); go("home"); };
  $("#newconn").onclick = () => connectDialog();
  $("#kbtn").onclick = palette;
  $("#menubtn").onclick = () => { S.menu = !S.menu; render(); $("#menubtn").focus(); };
  $(".skip").onclick = e => { e.preventDefault(); ($("#view h1") || $("#view")).focus(); };
  mountThemeSwitch($(".side"));
  $("#ws")?.addEventListener("change", e => guard(() => switchTo(e.target.value)));
  $$("[data-view]").forEach(b => b.onclick = () => { S.menu = false; go(b.dataset.view); });
  $$("[data-conv]").forEach(b => b.onclick = () => openConv(b.dataset.conv));
  $("[data-newconv]")?.addEventListener("click", () => { S.conv = null; S.thread = []; go("ask"); });
  if (!S.ws && NEEDS_WS.has(S.view)) return welcome();
  ({home: viewHome, ask: viewAsk, search: viewSearch, data: viewData, datasets: viewDatasets, tools: viewTools, team: viewTeam,
    activity: viewActivity, models: viewModels, ai: viewAI, how: viewHow})[S.view]();
}

function head(title, text, actions = "") {
  return `<div class="pagehead"><div class="grow"><h1 tabindex="-1">${title}</h1>${text ? `<p>${text}</p>` : ""}</div>${actions}</div>`;
}

// ---------------------------------------------------------------- overview and onboarding
function welcome() {
  $("#view").innerHTML = `${head("Connect your first source", "LinkIQ answers from what you connect. Start with a database or with a system your company already runs.")}
    <div class="grid2">
      <div class="card"><h2>${icon("database", 18)} A PostgreSQL database</h2>
        <p class="muted" style="margin:6px 0 14px">Paste a read-only URL. LinkIQ lists the tables the login can read, withholds personal columns and profiles values so “Brazil” finds <code>billing_country</code>.</p>
        <button class="primary" id="go">Connect a database</button></div>
      <div class="card"><h2>${icon("plug-zap", 18)} A company system over HTTPS</h2>
        <p class="muted" style="margin:6px 0 14px">An MCP server or a REST API with an OpenAPI spec. Read-only tools switch on; tools that change data wait for your review.</p>
        <button id="gosys">Connect a system</button></div>
    </div>
    <div class="note small">${icon("info", 16)}<span>Trying it locally? <code>make northwind-db</code> loads Northwind, then connect <code>postgresql://northwind_reader@127.0.0.1:55432/northwind</code>.</span></div>`;
  $("#go").onclick = () => connectDialog("db");
  $("#gosys").onclick = () => connectDialog("sys");
}

async function viewHome() {
  const me = S.me;
  if (!me.workspaces.length) return welcome();
  $("#view").innerHTML = `${head(`Good to see you, ${esc(me.name.split(" ")[0])}`, "Everything you've connected, what to do next, and where you left off.")}${skeleton()}`;
  const fresh = ticket();
  const [convs, toks] = await Promise.all([api("GET", "/api/conversations").catch(() => []), api("GET", "/api/tokens").catch(() => [])]);
  if (!fresh()) return;
  const has = k => me.workspaces.some(w => w.kind === k);
  const steps = [
    [has("database"), "Connect a database", "Personal columns are withheld the moment it connects.", "connect"],
    [convs.length > 0, "Ask a question", "Every answer shows the SQL or tool call behind it.", "ask"],
    [has("system"), "Connect a company system", "An MCP server or a REST API over HTTPS.", "system"],
    [has("dataset"), "Build a dataset", "Join tables across databases, or upload a CSV and prepare it for ML.", "datasets"],
    [toks.length > 0, "Use LinkIQ from Claude or Cursor", "A personal read-only token; the AI sees what you see.", "ai"],
  ];
  const done = steps.filter(s => s[0]).length;
  const byWs = Object.fromEntries(me.workspaces.map(w => [w.id, w]));
  $("#view").innerHTML = `${head(`Good to see you, ${esc(me.name.split(" ")[0])}`, "Everything you've connected, what to do next, and where you left off.",
      `<button class="primary" id="hnew">${icon("plus", 16)}Connect</button>`)}
    <div class="facts">
      <div><b>${me.workspaces.filter(w => w.kind === "database").length}</b><span>databases</span></div>
      <div><b>${me.workspaces.filter(w => w.kind === "system").length}</b><span>systems</span></div>
      <div><b>${me.workspaces.filter(w => w.kind === "dataset").length}</b><span>datasets</span></div>
      <div><b>${convs.length}</b><span>conversations</span></div>
    </div>
    <div class="grid2 golden">
      <div class="card flush"><div class="cardhead"><h2>Sources</h2><p class="muted small">Pick one to ask, or open its data and tools.</p></div>
        <table class="sources"><thead><tr><th>Name</th><th>Kind</th><th class="num">Size</th><th><span class="sr-only">Actions</span></th></tr></thead><tbody>
        ${me.workspaces.map(w => { const k = KIND[w.kind] || KIND.database; return `<tr><td>${esc(w.label)}<div class="xs faint">${w.role}</div></td>
          <td><span class="kind">${icon(k[0], 14)}${k[1]}</span></td><td class="num small">${w.kind === "system" ? plural(w.tools, "tool") : plural(w.tables, "table")}</td>
          <td style="text-align:right;white-space:nowrap"><button class="small" data-hask="${w.id}">${icon("message-square", 14)}Ask</button>
          <button class="small ghost" data-hdata="${w.id}">${w.kind === "system" ? "Tools" : "Data"}</button></td></tr>`; }).join("")}</tbody></table></div>
      <div class="card"><div class="row"><h2 class="grow">Get the most out of LinkIQ</h2><span class="pill ${done === steps.length ? "ok" : ""}">${done} of ${steps.length}</span></div>
        <ul class="checklist" style="margin-top:10px">${steps.map(([ok, t, d, act]) => `<li class="${ok ? "done" : ""}"><span class="tick">${ok ? icon("check", 13) : ""}</span>
          <span class="what grow"><b>${t}</b><span class="small muted">${d}</span></span>${ok ? "" : `<button class="small" data-step="${act}">Start</button>`}</li>`).join("")}</ul></div>
    </div>
    <div class="card"><h2>Recent conversations</h2>
      ${convs.length ? `<table style="margin-top:8px"><tbody>${convs.slice(0, 8).map(c => `<tr><td><button class="link" data-hconv="${c.id}">${esc(c.title)}</button></td>
        <td class="small muted">${esc(byWs[c.workspace]?.label || c.workspace)}</td><td class="small muted num">${plural(c.turns, "question")}</td><td class="small faint">${when(c.updated)}</td></tr>`).join("")}</tbody></table>`
        : `<p class="muted" style="margin-top:6px">No conversations yet. Pick a source above and ask something like “top 5 products by revenue”.</p>`}</div>`;
  $("#hnew").onclick = () => connectDialog();
  $$("[data-hask]").forEach(b => b.onclick = () => guard(() => switchTo(b.dataset.hask, "ask")));
  $$("[data-hdata]").forEach(b => b.onclick = () => guard(() => switchTo(b.dataset.hdata, "data")));
  $$("[data-hconv]").forEach(b => b.onclick = () => openConv(b.dataset.hconv));
  $$("[data-step]").forEach(b => b.onclick = () => ({connect: () => connectDialog("db"), system: () => connectDialog("sys"), ask: () => go("ask"),
    datasets: () => go("datasets"), ai: () => go("ai")})[b.dataset.step]());
}

// ---------------------------------------------------------------- connect
function connectDialog(tab = "db") {
  modal(`<div class="tabs" role="tablist" aria-label="What to connect"><button class="${tab === "db" ? "on" : ""}" data-tab="db" role="tab" aria-selected="${tab === "db"}" aria-controls="pane-db" id="tab-db">${icon("database", 15)}PostgreSQL database</button>
      <button class="${tab === "sys" ? "on" : ""}" data-tab="sys" role="tab" aria-selected="${tab === "sys"}" aria-controls="pane-sys" id="tab-sys">${icon("plug-zap", 15)}Company system (HTTPS)</button></div>
    <div data-pane="sys" role="tabpanel" id="pane-sys" aria-labelledby="tab-sys" ${tab === "sys" ? "" : "hidden"}>${systemForm()}</div>
    <div data-pane="db" role="tabpanel" id="pane-db" aria-labelledby="tab-db" ${tab === "db" ? "" : "hidden"}><h2>Connect a PostgreSQL database</h2>
      <p>LinkIQ reads the schema and keys, withholds personal columns and runs only read-only transactions.</p>
      <form id="cf"><label for="cl">Name</label><input id="cl" name="label" placeholder="Sales warehouse" required autocomplete="off">
      <label for="cu">Connection URL</label><input id="cu" name="url" placeholder="postgresql://reader@host:5432/db" required autocomplete="off" spellcheck="false">
      <p class="hint">${icon("lock", 13)} Use a login that can only read. The URL is encrypted at rest and never shown again.</p>
      <div class="foot"><button class="primary" type="submit">Connect</button><button type="button" data-close>Cancel</button><span id="cs" class="row"></span></div></form></div>`,
    bg => {
      bg.querySelectorAll("[data-tab]").forEach(b => b.onclick = () => {
        bg.querySelectorAll("[data-tab]").forEach(x => { x.classList.toggle("on", x === b); x.setAttribute("aria-selected", String(x === b)); });
        bg.querySelectorAll("[data-pane]").forEach(p => p.hidden = p.dataset.pane !== b.dataset.tab);
        $(`[data-pane="${b.dataset.tab}"] input`, bg)?.focus();
      });
      mountSystemForm(bg);
      $("#cf", bg).onsubmit = e => {
        e.preventDefault();
        const f = Object.fromEntries(new FormData(e.target)), btn = $("#cf button[type=submit]", bg);
        btn.disabled = true; $("#cs", bg).innerHTML = spinner("Reading the schema and checking for personal data…");
        guard(async () => {
          const r = await api("POST", "/api/workspaces", f);
          bg.remove();
          const withheld = Object.values(r.withheld).flat().length;
          toast(`Connected ${r.label}: ${plural(r.tables, "table")}, ${plural(withheld, "personal column")} withheld.`);
          if (r.warning) setTimeout(() => toast(r.warning), 3800);
          S.me = await api("GET", "/api/me"); await switchTo(r.id, "ask");
        }).finally(() => { btn.disabled = false; const s = $("#cs", bg); if (s) s.textContent = ""; });
      };
    });
}

function systemForm() {
  return `<h2>Connect a company system</h2>
    <p>Use the tools it already has: an <b>MCP server</b> (Streamable HTTP) or a <b>REST API</b> with an OpenAPI 3 spec.</p>
    <form id="sysf"><label for="sl">Name</label><input id="sl" name="label" placeholder="Helpdesk" required autocomplete="off">
    <label for="sk">Type</label><select id="sk" name="kind"><option value="mcp">MCP server</option><option value="openapi">REST API (OpenAPI spec)</option></select>
    <label for="su" id="sul">MCP endpoint URL</label><input id="su" name="url" placeholder="https://tools.example.com/mcp" required autocomplete="off" spellcheck="false">
    <div id="sbase" hidden><label for="sb">API base URL <span class="faint">(optional, if the spec doesn't say)</span></label><input id="sb" name="base_url" placeholder="https://api.example.com/v1" spellcheck="false"></div>
    <label for="sa">Authentication</label><select id="sa" name="auth_type"><option value="bearer">Bearer token</option><option value="header">API key header</option><option value="basic">Username and password</option><option value="none">None</option></select>
    <div id="sauth"></div>
    <p class="hint">${icon("shield-check", 13)} HTTPS only, redirects never followed. Credentials are encrypted at rest. Read-only tools switch on; tools that may change data stay off until an owner reviews them.</p>
    <div class="foot"><button class="primary" type="submit">Connect system</button><button type="button" data-close>Cancel</button><span id="ss" class="row"></span></div></form>`;
}

function mountSystemForm(bg) {
  const authFields = {bearer: `<label for="st">Token</label><input id="st" name="token" type="password" autocomplete="off" required>`,
    header: `<div class="row" style="align-items:end"><div class="grow"><label for="sh">Header</label><input id="sh" name="header" value="X-API-Key" required></div>
      <div class="grow"><label for="sv">Value</label><input id="sv" name="value" type="password" autocomplete="off" required></div></div>`,
    basic: `<div class="row" style="align-items:end"><div class="grow"><label for="sn2">Username</label><input id="sn2" name="username" required></div>
      <div class="grow"><label for="sp2">Password</label><input id="sp2" name="password" type="password" autocomplete="off" required></div></div>`, none: ""};
  const sync = () => {
    const openapi = $("#sk", bg).value === "openapi";
    $("#sul", bg).textContent = openapi ? "OpenAPI spec URL (JSON)" : "MCP endpoint URL";
    $("#su", bg).placeholder = openapi ? "https://api.example.com/openapi.json" : "https://tools.example.com/mcp";
    $("#sbase", bg).hidden = !openapi;
    $("#sauth", bg).innerHTML = authFields[$("#sa", bg).value];
  };
  $("#sk", bg).onchange = sync; $("#sa", bg).onchange = sync; sync();
  $("#sysf", bg).onsubmit = e => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target)), btn = $("#sysf button[type=submit]", bg);
    const auth = {type: f.auth_type, token: f.token, header: f.header, value: f.value, username: f.username, password: f.password};
    btn.disabled = true; $("#ss", bg).innerHTML = spinner("Reading the system's tools…");
    guard(async () => {
      const r = await api("POST", "/api/systems", {label: f.label, kind: f.kind, url: f.url, base_url: f.base_url || null, auth});
      bg.remove();
      toast(`Connected ${r.label}: ${plural(r.tools, "tool")}, ${r.enabled} read-only switched on${r.needs_review ? `, ${r.needs_review} waiting for your review` : ""}.`);
      S.me = await api("GET", "/api/me"); await switchTo(r.id, "data");
    }).finally(() => { btn.disabled = false; const s = $("#ss", bg); if (s) s.textContent = ""; });
  };
}

// ---------------------------------------------------------------- command palette
function palette() {
  const items = [
    ...NAV.flatMap(([, it]) => it.map(([k, l, ic]) => ({label: l, hint: "page", ic, run: () => go(k)}))),
    ...S.me.workspaces.map(w => ({label: w.label, hint: (KIND[w.kind] || KIND.database)[1].toLowerCase(), ic: (KIND[w.kind] || KIND.database)[0], run: () => guard(() => switchTo(w.id, "ask"))})),
    ...S.convs.slice(0, 10).map(c => ({label: c.title, hint: "conversation", ic: "history", run: () => openConv(c.id)})),
    {label: "Connect a database", hint: "action", ic: "database", run: () => connectDialog("db")},
    {label: "Connect a company system", hint: "action", ic: "plug-zap", run: () => connectDialog("sys")},
    ...THEME_MODES.map(([k, ic, l]) => ({label: k === "system" ? "Theme: match the system" : `Theme: ${l.toLowerCase()}`, hint: "theme", ic, run: () => setTheme(k)})),
  ];
  modal(`<label class="sr-only" for="pq">Jump to</label><input id="pq" placeholder="Jump to a page, source or conversation…" autocomplete="off" role="combobox" aria-expanded="true" aria-controls="pl" aria-autocomplete="list"><ul id="pl" role="listbox" aria-label="Results"></ul>`, (bg, close) => {
    let sel = 0, shown = items;
    const draw = () => { $("#pl", bg).innerHTML = shown.slice(0, 40).map((it, i) => `<li role="option" id="po${i}" aria-selected="${i === sel}" data-i="${i}" class="${i === sel ? "on" : ""}">${icon(it.ic, 15)}${esc(it.label)}<span class="k">${it.hint}</span></li>`).join("") || `<li class="muted">Nothing matches.</li>`;
      $$("[data-i]", bg).forEach(li => li.onclick = () => { close(); shown[+li.dataset.i].run(); });
      $("#pq", bg).setAttribute("aria-activedescendant", shown.length ? `po${sel}` : ""); $(`#po${sel}`, bg)?.scrollIntoView({block: "nearest"}); };
    $("#pq", bg).oninput = e => { const q = e.target.value.toLowerCase(); const rank = it => { const l = it.label.toLowerCase(); return l.startsWith(q) ? 0 : l.split(/[^a-z0-9]+/).some(w => w.startsWith(q)) ? 1 : l.includes(q) ? 2 : 9; };
      shown = items.map(it => [rank(it), it]).filter(([r]) => r < 9).sort((a, b) => a[0] - b[0]).map(([, it]) => it); sel = 0; draw(); };
    $("#pq", bg).onkeydown = e => {
      if (e.key === "ArrowDown") { sel = Math.min(sel + 1, shown.length - 1); draw(); e.preventDefault(); }
      if (e.key === "ArrowUp") { sel = Math.max(sel - 1, 0); draw(); e.preventDefault(); }
      if (e.key === "Enter" && shown[sel]) { close(); shown[sel].run(); }
    };
    draw();
  }, "palette");
}
document.addEventListener("keydown", e => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k" && S.me) { e.preventDefault(); if (!$(".modal-bg")) palette(); }
  if (e.key === "/" && S.me && S.view === "ask" && document.activeElement?.tagName !== "INPUT" && document.activeElement?.tagName !== "TEXTAREA") { e.preventDefault(); $("#qi")?.focus(); }
});

// ---------------------------------------------------------------- ask
async function openConv(id) {
  await guard(async () => {
    const c = await api("GET", `/api/conversations/${id}`);
    if (c.workspace !== S.ws) { S.ws = c.workspace; await loadWorkspace(); }
    S.conv = id; S.thread = c.turns; go("ask");
  });
}

const PLANNED = {llm: "planned by the small LLM", rules: "planned by rules", memory: "reused a plan that worked", slots: "planned from GLiNER2 slots",
  choice: "your choice", tool: "ran a system tool"};
const KINDLINE = {refusal: ["shield-check", "Refused"], clarify: ["info", "LinkIQ needs one detail"], confirm: ["circle-alert", "Check before it runs"],
  error: ["triangle-alert", "The source couldn't answer"], unlock: ["lock", "Not shared yet"]};

function traceHtml(trace) {
  return `<div class="trace">${trace.map(t => `<div><b>${esc(t.step)}</b><span>${esc(t.how || "")}${t.result ? ` → ${esc(t.result)}` : ""}${
    t.tables ? ` → ${esc(t.tables.join(", "))}` : ""}${t.filters ? ` → ${esc(t.filters.join("; "))}` : ""}${
    t.understood_as ? ` “${esc(t.understood_as)}”` : ""}${t.table ? esc(t.table) : ""}</span><span class="ms">${t.ms != null ? `${t.ms} ms` : ""}</span></div>`).join("")}</div>`;
}

function turnHtml(t, i) {
  let body = "";
  const kind = t.kind;
  if (kind === "pending") return `<div class="q">${esc(t.question)}</div><div class="a"><div class="pending">${spinner()} ${esc(t.message)}</div>${skeleton()}</div>`;
  if (kind === "answer") {
    const asTable = S.style === "table" || (t.rows.length > 1 && t.columns.length > 2);
    const text = t.tool && t.rows.length === 1 && t.columns.length === 1 && typeof t.rows[0][t.columns[0]] === "string" ? t.rows[0][t.columns[0]] : null;
    const sentence = text != null ? `“${t.tool.title}” answered:` : t.tool && t.columns.length > 2
      ? `${plural(t.rows.length, "result")} from “${t.tool.title}”.` : narrate({result: {rows: t.rows}});
    const withheld = Object.entries(t.withheld || {}).flatMap(([tb, cs]) => cs.map(c => `${tb.split(".").pop()}.${c}`));
    body = `${t.routed ? `<div class="understood">${icon("layers", 13)}Answered from <b>${esc(t.routed.label)}</b></div>` : ""}${t.interpreted ? `<div class="understood">${icon("refresh-cw", 13)}Understood as <q>${esc(t.interpreted)}</q></div>` : ""}
      <div class="answer">${redacted(sentence)}${t.capped ? ` <span class="muted small">(first ${t.rows.length} rows)</span>` : ""}</div>
      ${text != null ? `<div class="tooltext">${redacted(text)}</div>` : ""}
      ${text == null && (asTable || t.rows.length > 1) ? `<details ${asTable ? "open" : ""}><summary>${plural(t.rows.length, "row")}</summary>${tableHtml(t.columns, t.rows)}</details>` : ""}
      <div class="evidence">
        ${t.sources.map(s => `<button class="src" data-goto="${esc(s.table)}" title="Open in Data">${icon(t.tool ? "plug-zap" : "table", 12)}${esc(s.table)}${s.rows != null ? ` · ${fmtNum(s.rows)} rows` : ""}</button>`).join("")}
        <span class="sep"></span><span>${PLANNED[t.planner] || "planned by rules"}</span><span class="sep"></span><span class="num">${fmtNum(t.ms)} ms</span>
        ${t._sie?.credits ? `<span class="sep"></span><span class="num" title="${t._sie.calls} Superlinked SIE calls, ${t._sie.credits} credits">$${(t._sie.credits * 0.00001).toFixed(5)}</span>` : ""}
        ${t.masked?.length ? `<span class="sep"></span><span class="redact" title="Emails, phone numbers and similar spans inside these columns are masked">${icon("eye-off", 11)}${plural(t.masked.length, "column")} masked</span>` : ""}
        ${withheld.length ? `<span class="sep"></span><span class="redact" title="${esc(withheld.join(", "))}">${icon("eye-off", 11)}${plural(withheld.length, "personal column")} withheld</span>` : ""}
      </div>
      ${t.tool ? `<details><summary>Tool call that ran</summary>${codeBlock(`${t.call}\n${JSON.stringify(t.tool.arguments, null, 2)}`, {label: "Copy call"})}</details>`
        : `<details><summary>SQL that ran (read-only)</summary>${codeBlock(t.sql, {label: "Copy SQL"})}</details>`}
      <details><summary>How LinkIQ answered</summary>${traceHtml(t.trace)}</details>
      <div class="actions">
        ${roleIn(t.workspace) === "owner" && (!t.tool || t.tool.read_only) ? `<button class="small" data-save="${i}">${icon("bookmark", 14)}Save as a tool</button>` : ""}
        ${t.tool && S.me?.datasets_enabled && S.me?.workspaces.some(w => w.id === t.workspace) ? `<button class="small" data-snap="${i}" title="Save these rows as a dataset table: join it with your databases, ask it, export it">${icon("layers", 14)}Save as dataset</button>` : ""}
        ${t.turn ? `<span class="seg" role="group" aria-label="Export"><button class="small" data-exp="${i}:csv">${icon("download", 14)}CSV</button><button class="small" data-exp="${i}:json">JSON</button><button class="small" data-exp="${i}:md">Report</button></span>`
          : `<button class="small" data-csv="${i}">${icon("download", 14)}Download CSV</button>`}
        ${t.tool ? "" : `<button class="small" data-good="${i}" title="Mark as right: reused for this question and given to the small LLM as an example">${icon(t.helpful ? "circle-check" : "thumbs-up", 14)}${t.helpful ? "Marked helpful" : "Helpful"}</button>
        <button class="small" data-insight="${i}" title="One sentence from the small LLM, shown only if every number in it is in these rows">${icon("sparkle", 14)}Takeaway</button>`}
      </div>
      ${t.insight ? `<div class="insight">${icon("circle-check", 16)}<span>${esc(t.insight)} <span class="small">· every number checked against the rows</span></span></div>` : ""}`;
  } else if (kind === "confirm") {
    body = `<div class="kindline">${icon(KINDLINE.confirm[0], 15)}${KINDLINE.confirm[1]}</div><div class="answer">${esc(t.message)}</div>
      <form data-cf="${i}" class="well">
        <div class="row" style="margin-bottom:10px"><h4 class="grow">${esc(t.tool.title)}</h4><span class="pill ${t.tool.read_only ? "ok" : "warn"}">${t.tool.read_only ? "read-only" : "not marked read-only"}</span></div>
        ${fieldsHtml(t.tool.input_schema, t.arguments, `c${i}`)}
        <div class="actions"><button class="primary" type="submit">${icon("play", 14)}${t.tool.read_only ? "Run" : "Confirm and run"}</button></div></form>
      ${t.alternatives?.length > 1 ? `<p class="small muted" style="margin-top:10px">Other tools: ${t.alternatives.slice(1).map(a => `<button class="link" data-alt="${i}:${esc(a.name)}">${esc(a.title)}</button>`).join(" · ")}</p>` : ""}
      ${t.trace?.length ? `<details><summary>How LinkIQ decided</summary>${traceHtml(t.trace)}</details>` : ""}`;
  } else {
    const kl = KINDLINE[kind] || KINDLINE.clarify;
    body = `<div class="kindline">${icon(kl[0], 15)}${kl[1]}</div>
      ${t.interpreted ? `<div class="understood">${icon("refresh-cw", 13)}Understood as <q>${esc(t.interpreted)}</q></div>` : ""}<div class="answer">${esc(t.message)}</div>
      ${kind === "unlock" ? (t.can_unlock ? `<div class="actions"><button class="primary" data-unlock="${esc(t.table)}">${icon("lock", 14)}Share ${esc(t.table)} and ask again</button></div>` : `<p class="small muted" style="margin-top:8px">Ask an owner of this workspace to share it.</p>`) : ""}
      ${t.sources?.length && !t.sources[0].table ? `<div class="chips" style="margin-top:12px">${t.sources.map(s => `<button data-src="${i}:${esc(s.workspace)}">${icon(s.kind === "system" ? "plug-zap" : "database", 13)}${esc(s.label)}</button>`).join("")}</div>` : ""}
      ${t.choices?.length ? `<div class="chips" style="margin-top:12px">${t.choices.map((c, k) => typeof c === "string"
        ? `<button data-ask="${esc(c)}">${esc(c)}</button>` : `<button data-choice="${i}:${k}">${esc(c.label)}</button>`).join("")}</div>` : ""}
      ${t.trace?.length ? `<details><summary>How LinkIQ decided</summary>${traceHtml(t.trace)}</details>` : ""}`;
  }
  return `<div class="q">${esc(t.question)}</div><div class="a ${kind}">${body}</div>`;
}

function viewAsk() {
  const w = S.wsInfo, empty = !S.thread.length, system = w?.kind === "system";
  const withheld = w ? w.tables.reduce((n, t) => n + t.columns.filter(c => c.withheld).length, 0) : 0;
  const example = system ? (w.tools.find(x => x.enabled)?.title || "what can you answer").replace(/\.$/, "").toLowerCase() : "top 5 genres by revenue";
  $("#view").innerHTML = `<div class="askwrap">
    ${S.conv ? `<div class="threadbar"><button class="small ghost" id="sum">${icon("file-text", 14)}Summarize</button><button class="small ghost" id="pin">${icon("pin", 14)}Pin</button>
      <button class="small ghost" id="ren">${icon("pencil", 14)}Rename</button><button class="small ghost" id="cexp">${icon("download", 14)}Export</button><button class="small ghost danger" id="del">${icon("trash-2", 14)}Delete</button>
      <div class="seg" role="group" aria-label="Answer style"><button data-style="text" class="${S.style === "text" ? "on" : ""}">Text</button><button data-style="table" class="${S.style === "table" ? "on" : ""}">Tables</button></div></div>` : ""}
    ${empty ? `<div class="welcome-ask"><h1>Ask ${esc(w?.label || "your data")}</h1>
      <p>${system ? `Plain English. LinkIQ picks one of ${esc(w.label)}'s ${plural(w.tools.filter(x => x.enabled).length, "enabled tool")}, fills it only with values from your question and shows you the form whenever it would have to guess.`
        : `Plain English. LinkIQ picks from ${plural(w?.tables.length || 0, "shared table")}, writes checked, read-only SQL and shows its work.${withheld ? ` ${plural(withheld, "personal column")} stay withheld.` : ""}`}</p>
      ${S.suggestions.length ? `<div class="chips">${S.suggestions.map(s => `<button data-ask="${esc(s)}">${esc(s)}</button>`).join("")}</div>` : ""}</div>` : ""}
    ${empty ? "" : `<h1 class="sr-only" tabindex="-1">${esc(S.convs.find(c => c.id === S.conv)?.title || `Ask ${w?.label || ""}`)}</h1>`}
    <div class="thread" aria-live="polite">${S.thread.map(turnHtml).join("")}</div>
    <div class="composer"><form id="askf"><label class="sr-only" for="qi">Question</label>
      <input id="qi" placeholder="${S.thread.length && !system ? "Ask a follow-up: “only Brazil”, “by year instead”, “top 5”…" : `e.g. ${esc(example)}`}" autocomplete="off" maxlength="500" value="${esc(S.prefill)}">
      <button class="primary" type="submit" ${S.busy ? "disabled" : ""}>${S.busy ? spinner() : `${icon("send", 15)}Ask`}</button></form>
      <p class="xs faint" style="margin-top:8px;padding-left:4px">${(S.me?.workspaces.length || 0) > 1 ? `<label class="inline"><input type="checkbox" id="every" ${everywhere() ? "checked" : ""}> Ask every source (${S.me.workspaces.length})</label> · ` : ""}${system ? "Tools that may change data always ask you to confirm." : "Read-only. The model never writes SQL."} Press <span class="kbd">/</span> to type.</p></div>
  </div>`;
  S.prefill = "";
  $("#askf").onsubmit = e => { e.preventDefault(); const q = $("#qi").value.trim(); if (q) ask(q); };
  $$("[data-ask]").forEach(b => b.onclick = () => ask(b.dataset.ask));
  $("#every")?.addEventListener("change", e => { localStorage.setItem("linkiq:everywhere", e.target.checked ? "1" : "0"); S.conv = null; S.thread = []; viewAsk(); });
  $$("[data-src]").forEach(b => b.onclick = () => { const [ti, ws] = [+b.dataset.src.split(":")[0], b.dataset.src.split(":").slice(1).join(":")]; ask(S.thread[ti].question, null, ws); });
  $$("[data-save]").forEach(b => b.onclick = () => saveTool(S.thread[+b.dataset.save]));
  $$("[data-csv]").forEach(b => b.onclick = () => downloadRows(S.thread[+b.dataset.csv]));
  $$("[data-exp]").forEach(b => b.onclick = () => { const [ti, fmt] = b.dataset.exp.split(":"); download(`/api/turns/${S.thread[+ti].turn}/export?format=${fmt}`); });
  $$("[data-snap]").forEach(b => b.onclick = () => snapshot(S.thread[+b.dataset.snap]));
  $("#cexp")?.addEventListener("click", () => download(`/api/conversations/${S.conv}/export?format=md`));
  $$("[data-goto]").forEach(b => b.onclick = () => { S.focusTable = b.dataset.goto; go("data"); });
  $$("[data-choice]").forEach(b => b.onclick = () => { const [ti, k] = b.dataset.choice.split(":").map(Number); const t = S.thread[ti]; ask(t.question, t.choices[k].plan); });
  $$("[data-good]").forEach(b => b.onclick = () => guard(async () => {
    const t = S.thread[+b.dataset.good];
    await api("POST", `/api/workspaces/${t.workspace || S.ws}/feedback`, {question: t.interpreted || t.question, plan: t.plan, helpful: true});
    t.helpful = true; toast("Thanks. LinkIQ will reuse this plan and learn from it."); viewAsk();
  }));
  $$("[data-insight]").forEach(b => b.onclick = () => guard(async () => {
    const t = S.thread[+b.dataset.insight]; b.disabled = true; b.innerHTML = spinner("Checking numbers");
    const r = await api("POST", `/api/workspaces/${t.workspace || S.ws}/insight`, {question: t.interpreted || t.question, plan: t.plan});
    if (r.verified) t.insight = r.text; else toast(r.dropped ? `No takeaway: ${r.dropped}` : "No takeaway this time.");
    viewAsk();
  }));
  $$("[data-unlock]").forEach(b => b.onclick = () => guard(async () => {
    const turn = S.thread.find(t => t.table === b.dataset.unlock);
    const r = await api("POST", `/api/workspaces/${S.ws}/unlock`, {table: b.dataset.unlock});
    toast(`Shared ${r.table}${r.withheld.length ? ` (withheld: ${r.withheld.join(", ")})` : ""}.`);
    S.me = await api("GET", "/api/me"); S.wsInfo = await api("GET", `/api/workspaces/${S.ws}`);
    ask(turn.question);
  }));
  $$("[data-cf]").forEach(f => f.onsubmit = e => { e.preventDefault();
    const i = +f.dataset.cf, t = S.thread[i];
    let args; try { args = readFields(f); } catch { return toast("One of the JSON inputs isn't valid JSON."); }
    if (!t.tool.read_only && !confirm(`Run “${t.tool.title}”? It may change data.`)) return;
    const btn = $("button[type=submit]", f); btn.disabled = true; btn.innerHTML = spinner("Running");
    guard(async () => { const r = await runTool(t.tool.name, args, {question: t.question, conversation: S.conv, confirmed: true}); S.thread[i] = r; render(); })
      .finally(() => { if (btn.isConnected) { btn.disabled = false; btn.innerHTML = `${icon("play", 14)}Run`; } });
  });
  $$("[data-alt]").forEach(b => b.onclick = () => {
    const [i, name] = [+b.dataset.alt.split(":")[0], b.dataset.alt.split(":").slice(1).join(":")];
    const tool = S.wsInfo.tools.find(x => x.name === name); if (!tool) return;
    Object.assign(S.thread[i], {tool, arguments: {}, message: `Fill in “${tool.title}” and run it.`}); viewAsk();
  });
  $$("[data-style]").forEach(b => b.onclick = () => { S.style = b.dataset.style; localStorage.setItem("linkiq:answerStyle", S.style); viewAsk(); });
  $("#sum")?.addEventListener("click", summarize);
  $("#pin")?.addEventListener("click", () => guard(async () => { const c = S.convs.find(c => c.id === S.conv); await api("PATCH", `/api/conversations/${S.conv}`, {pinned: !c?.pinned}); await loadWorkspace(); render(); }));
  $("#ren")?.addEventListener("click", async () => { const t = await promptDialog({title: "Rename conversation", label: "Name", value: S.convs.find(c => c.id === S.conv)?.title || ""}); if (t) guard(async () => { await api("PATCH", `/api/conversations/${S.conv}`, {title: t}); await loadWorkspace(); render(); }); });
  $("#del")?.addEventListener("click", async () => { if (await confirmDialog({title: "Delete this conversation?", body: "Its questions and answers are deleted. This can't be undone.", action: "Delete conversation", danger: true})) guard(async () => { await api("DELETE", `/api/conversations/${S.conv}`); S.conv = null; S.thread = []; await loadWorkspace(); render(); }); });
  if (!empty) window.scrollTo(0, document.body.scrollHeight);
  $("#qi").focus();
}

const roleIn = ws => S.me?.workspaces.find(w => w.id === (ws || S.ws))?.role;
const download = (url) => { const a = document.createElement("a"); a.href = url; a.click(); };

const everywhere = () => (S.me?.workspaces.length || 0) > 1 && localStorage.getItem("linkiq:everywhere") === "1";

async function ask(question, choice, source) {
  if (S.busy) return;
  S.busy = true; S.thread.push({question, kind: "pending", message: everywhere() ? "Finding the right source with SIE, then answering…" : S.wsInfo?.kind === "system" ? "Choosing a tool and checking its inputs…" : "Routing with SIE, planning, running read-only…"}); viewAsk();
  try {
    const every = everywhere() && !choice;
    const r = every ? await api("POST", "/api/ask", {question, conversation: S.conv, workspace: source || null})
      : await api("POST", `/api/workspaces/${S.ws}/ask`, {question, conversation: S.conv, choice: choice || null});
    S.thread[S.thread.length - 1] = r;
    const fresh = !S.conv; S.conv = r.conversation || S.conv;
    if (fresh && !every) S.convs = await api("GET", `/api/conversations?ws=${S.ws}`);
  } catch (e) {
    S.thread[S.thread.length - 1] = {question, kind: "error", message: e.message};
  } finally { S.busy = false; render(); }
}

function downloadRows(t) {
  const lines = [t.columns.join(",")].concat(t.rows.map(r => t.columns.map(c => {
    let v = r[c] ?? ""; v = String(v); if (/^[=+\-@]/.test(v)) v = "'" + v;
    return /[",\n]/.test(v) ? `"${v.replace(/"/g, '""')}"` : v; }).join(",")));
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([lines.join("\n")], {type: "text/csv"}));
  a.download = (t.question.replace(/[^a-z0-9]+/gi, "_").slice(0, 40) || "answer") + ".csv"; a.click();
}

function saveTool(t) {
  modal(`<h2>Save as a tool</h2><p>Anyone in this workspace can run it from LinkIQ, Claude or Cursor. It runs exactly this plan, always read-only.</p>
    <form id="sf"><label for="sn">Name</label><input id="sn" name="name" value="${esc(t.question.slice(0, 48).replace(/[^A-Za-z0-9 _-]/g, ""))}" required>
    ${codeBlock(t.sql || `${t.call || ""}\n${JSON.stringify(t.tool?.arguments || {}, null, 2)}`, {label: "Copy"})}<div class="foot"><button class="primary" type="submit">Save tool</button><button type="button" data-close>Cancel</button></div></form>`,
    bg => $("#sf", bg).onsubmit = e => { e.preventDefault(); guard(async () => {
      const plan = t.plan || {system_tool: t.tool.name, arguments: t.tool.arguments || {}};
      const r = await api("POST", `/api/workspaces/${t.workspace || S.ws}/tools`, {name: $("#sn", bg).value, question: t.interpreted || t.question, plan});
      bg.remove(); toast(`Saved “${r.name}”. It's in Saved tools and available over MCP.`); }); });
}

function snapshot(t) {
  modal(`<h2>Save as a dataset</h2><p>LinkIQ runs <b>${esc(t.tool.title)}</b> again with the same inputs and saves the rows as a table. You can then join it with your databases, ask it questions, export it and use it from Claude or Cursor. Personal data stays withheld or masked. Take a new snapshot to refresh it.</p>
    <form id="snf"><label for="snn">Dataset name</label><input id="snn" value="${esc(t.tool.title.replace(/[^A-Za-z0-9 -]/g, "").slice(0, 32))} snapshot" required maxlength="40">
    <div class="foot"><button class="primary" type="submit">Save dataset</button><button type="button" data-close>Cancel</button></div></form>`,
    bg => $("#snf", bg).onsubmit = e => { e.preventDefault(); guard(async () => {
      const r = await api("POST", `/api/workspaces/${t.workspace}/system/snapshot`, {name: $("#snn", bg).value, tool: t.tool.name, arguments: t.tool.arguments || {}});
      bg.remove(); S.me = await api("GET", "/api/me"); toast(`Saved ${r.source.rows} rows as “${r.label}”. It's in Data.`); }); });
}

function summarize() {
  guard(async () => {
    const s = await api("GET", `/api/conversations/${S.conv}/summary`);
    modal(`<h2>${esc(s.title)}</h2><p>${plural(s.questions, "question")} · built from the stored answers, so every number is one LinkIQ actually returned.</p>
      <ol class="steps">${s.points.map(p => `<li><b>${esc(p.question)}</b><br><span class="muted">${redacted(p.found)}</span></li>`).join("")}</ol>
      ${s.tables.length ? `<p class="small muted" style="margin-top:12px">Tables used: ${s.tables.map(esc).join(", ")}</p>` : ""}
      <div class="foot"><button id="cp">${icon("copy", 14)}Copy as text</button><button data-close>Close</button></div>`,
      bg => $("#cp", bg).onclick = () => copy(`${s.title}\n` + s.points.map(p => `- ${p.question}: ${p.found}`).join("\n")));
  });
}

// ---------------------------------------------------------------- search
function viewSearch() {
  if (S.wsInfo?.kind === "system") {
    $("#view").innerHTML = `${head("Search", "")}<div class="card empty"><h2>Search covers databases and datasets</h2>
      <p class="muted">For ${esc(S.wsInfo.label)}, ask in plain English or try its tools directly.</p>
      <div class="actions"><button class="primary" data-view2="ask">${icon("message-square", 14)}Ask ${esc(S.wsInfo.label)}</button><button data-view2="data">Open its tools</button></div></div>`;
    $$("[data-view2]").forEach(b => b.onclick = () => go(b.dataset.view2)); return;
  }
  $("#view").innerHTML = `${head("Search by meaning and exact words", "Every non-personal text column is embedded twice on Superlinked SIE, dense for meaning and sparse for exact names; the rankings are fused, then a cross-encoder reranks the best.")}
    <div class="card"><form id="sf" class="row"><label class="sr-only" for="sq">Search</label><input id="sq" class="grow" placeholder="Try “songs about love”, “AC/DC” or “seafood from Scandinavia”" style="width:auto" autocomplete="off">
    <label class="sr-only" for="smode">Mode</label><select id="smode" style="width:auto"><option value="hybrid">Both (hybrid)</option><option value="dense">Meaning only</option><option value="sparse">Exact words only</option></select>
    <button class="primary" type="submit">${icon("search", 15)}Search</button></form><p id="sst" class="small muted" style="margin-top:10px"></p></div>
    <div id="hits"></div>`;
  api("GET", `/api/workspaces/${S.ws}/search/status`).then(st => { const el = $("#sst"); if (!el) return;
    el.innerHTML = st.state === "ready" ? `${icon("circle-check", 13)} Index ready: ${fmtNum(st.rows)} rows (stored, so restarts are instant).`
      : st.state === "encoding" ? `${spinner()} Building the index in the background: ${fmtNum(st.done)} of ${fmtNum(st.total)} rows…` : ""; }).catch(() => {});
  $("#sf").onsubmit = e => { e.preventDefault(); const q = $("#sq").value.trim(); if (!q) return;
    $("#hits").innerHTML = `<div class="card">${skeleton()}</div>`;
    guard(async () => {
      const r = await api("GET", `/api/workspaces/${S.ws}/search?q=${encodeURIComponent(q)}&mode=${$("#smode").value}`);
      $("#hits").innerHTML = `<div class="card"><p class="small muted" style="margin-bottom:6px">${plural(r.hits.length, "match", "matches")} from ${fmtNum(r.indexed || 0)} indexed rows · ${r.ms} ms · exact words by ${esc(r.lexical || "")}</p>
        ${r.hits.map(h => `<div class="hit"><div class="row"><b class="grow">${redacted(h.text)}</b><span class="pill ${h.matched_by === "both" ? "accent" : ""}">${esc(h.matched_by)}</span><span class="score">${h.score}</span></div>
        <button class="link small" data-goto="${esc(h.table)}" style="margin-top:4px;font-weight:400">${icon("table", 12)} ${esc(h.table)} · ${esc(h.key)} ${esc(h.id)}</button></div>`).join("") || `<p class="muted">No matches. Try fewer words, or switch the mode.</p>`}</div>`;
      $$("[data-goto]").forEach(b => b.onclick = () => { S.focusTable = b.dataset.goto; go("data"); });
    }, () => { $("#hits").innerHTML = ""; });
  };
  $("#sq").focus();
}

// ---------------------------------------------------------------- data
function viewData() {
  const w = S.wsInfo; if (!w) return;
  if (w.kind === "system") return viewSystem();
  const withheld = w.tables.reduce((n, t) => n + t.columns.filter(c => c.withheld).length, 0);
  const rows = w.tables.reduce((n, t) => n + (t.rows || 0), 0);
  $("#view").innerHTML = `${head(esc(w.label), w.kind === "dataset" ? "A dataset LinkIQ built. It's askable like any database." : "What LinkIQ can read here. Personal columns are drawn as redaction marks: they never appear in an answer, export, search or MCP result.",
      `<button class="primary" data-view2="ask">${icon("message-square", 15)}Ask ${esc(w.label)}</button>`)}
    <div class="facts"><div><b>${w.tables.length}</b><span>shared tables</span></div><div><b>${fmtNum(rows)}</b><span>rows</span></div>
      <div><b>${withheld}</b><span>personal columns withheld</span></div><div><b>${w.fks.length}</b><span>links between tables</span></div></div>
    ${w.writable ? `<div class="warn">${icon("triangle-alert", 16)}<span>This login can change data. LinkIQ only runs read-only transactions, but a read-only login is safer.</span></div>` : ""}
    ${w.lineage ? `<div class="note">${icon("git-merge", 16)}<span><b>Lineage:</b> ${esc(w.lineage.kind === "csv" ? "uploaded CSV" : (w.lineage.plan?.inputs || []).map(i => i.source).join(" + "))}</span></div>` : ""}
    ${w.unlockable.length ? `<div class="card"><h2>Not shared yet</h2><p class="muted small" style="margin-top:4px">These tables appeared after you connected. Share one to make it askable; personal columns are found first.</p>
      <div class="actions">${w.unlockable.map(t => `<button data-unlock="${esc(t)}">${icon("lock", 14)}Share ${esc(t)}</button>`).join("")}</div></div>` : ""}
    <div class="row filterbar datafilter"><label class="sr-only" for="df">Filter tables and columns</label>
      <input id="df" type="search" class="grow" placeholder="Filter ${plural(w.tables.length, "table")} by table or column name" autocomplete="off">
      <span class="small muted num" id="dfc" aria-live="polite"></span>
      <span class="legend small muted"><span class="col withheld">${icon("eye-off", 11)}withheld</span> never returned
        <span class="col masked">masked</span> personal details inside are masked</span></div>
    <p class="muted" id="dfnone" hidden>No table or column matches. Clear the filter to see all ${plural(w.tables.length, "table")}.</p>
    ${w.tables.map(t => `<div class="card tablecard" id="t-${esc(t.table)}" data-names="${esc([t.table, ...t.columns.map(c => c.name)].join(" ").toLowerCase())}"><div class="row"><h2 class="grow">${esc(t.table)}</h2><span class="muted small num">${t.rows != null ? plural(t.rows, "row") : ""}</span>
      <button class="small ghost" data-askt="${esc(t.table)}">${icon("message-square", 14)}Ask about it</button>
      <a class="btn small" href="/api/workspaces/${S.ws}/export?table=${encodeURIComponent(t.table)}">${icon("download", 14)}CSV</a></div>
      <div class="cols">${t.columns.map(c => `<span class="col ${c.withheld ? "withheld" : c.masked ? "masked" : ""}" title="${esc(c.type)}${c.withheld ? " · personal, withheld" : c.masked ? " · personal details inside are masked" : ""}">${c.withheld ? icon("eye-off", 11) : ""}${esc(c.name)}${/^(text|character varying|character)$/.test(c.type) ? "" : `<span class="t">${esc(c.type.replace("timestamp without time zone", "timestamp").replace("double precision", "double"))}</span>`}</span>`).join("")}</div></div>`).join("")}
    ${w.role === "owner" ? `<div class="card"><h2>Remove ${esc(w.label)}</h2><p class="small muted" style="margin:4px 0 12px">Removes it from LinkIQ for everyone. ${w.kind === "dataset" ? "The dataset's tables are deleted." : "Your database isn't touched."}</p><button class="danger" id="rm">${icon("trash-2", 14)}Remove ${esc(w.label)}</button></div>` : ""}`;
  $$("[data-view2]").forEach(b => b.onclick = () => go(b.dataset.view2));
  $("#df").oninput = e => {
    const q = e.target.value.trim().toLowerCase(); let n = 0;
    $$(".tablecard").forEach(c => { const hit = !q || c.dataset.names.includes(q); c.hidden = !hit; n += hit;
      $$(".col", c).forEach(x => x.classList.toggle("match", !!q && x.textContent.toLowerCase().includes(q))); });
    $("#dfc").textContent = q ? `${fmtNum(n)} of ${plural(w.tables.length, "table")}` : ""; $("#dfnone").hidden = n > 0;
  };
  $$("[data-askt]").forEach(b => b.onclick = () => { S.prefill = `How many rows are in ${b.dataset.askt.split(".").pop().replace(/_/g, " ")}`; go("ask"); });
  $$("[data-unlock]").forEach(b => b.onclick = () => guard(async () => {
    await api("POST", `/api/workspaces/${S.ws}/unlock`, {table: b.dataset.unlock}); toast(`Shared ${b.dataset.unlock}.`);
    S.me = await api("GET", "/api/me"); await loadWorkspace(); render(); }));
  $("#rm")?.addEventListener("click", async () => { if (await confirmDialog({title: `Remove ${w.label}?`, body: `It is removed from LinkIQ for everyone in the workspace. ${w.kind === "dataset" ? "The dataset's tables are deleted." : w.kind === "system" ? "Stored credentials are deleted; the system isn't touched." : "Your database isn't touched."}`, action: `Remove ${w.label}`, danger: true})) guard(async () => {
    await api("DELETE", `/api/workspaces/${S.ws}`); S.ws = null; S.conv = null; S.thread = []; S.me = await api("GET", "/api/me");
    S.ws = S.me.workspaces[0]?.id || null; await loadWorkspace(); go("home"); }); });
  if (S.focusTable) { const el = document.getElementById(`t-${S.focusTable}`); S.focusTable = null;
    if (el) { el.scrollIntoView({block: "center"}); el.classList.add("focus-flash"); setTimeout(() => el.classList.remove("focus-flash"), 1800); } }
}

// ---------------------------------------------------------------- systems
function fieldsHtml(schema, values = {}, prefix = "f") {
  const props = schema?.properties || {}, req = new Set(schema?.required || []);
  const names = Object.keys(props);
  if (!names.length) return `<p class="small muted">This tool takes no inputs.</p>`;
  return names.map(n => {
    const p = props[n] || {}, v = values[n], id = `${prefix}-${n}`.replace(/[^\w-]/g, "_");
    const lab = `<label for="${id}">${esc(n)}${req.has(n) ? ` <span class="faint">required</span>` : ""}</label>${p.description ? `<p class="hint" style="margin:-2px 0 6px">${esc(p.description)}</p>` : ""}`;
    const type = Array.isArray(p.type) ? p.type.find(t => t !== "null") : p.type;
    if (p.enum) return lab + `<select id="${id}" data-arg="${esc(n)}" data-kind="enum">${req.has(n) ? "" : `<option value=""></option>`}${p.enum.map(o =>
      `<option value="${esc(JSON.stringify(o))}" ${JSON.stringify(o) === JSON.stringify(v) ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
    if (type === "boolean") return lab + `<select id="${id}" data-arg="${esc(n)}" data-kind="boolean"><option value=""></option>
      <option value="true" ${v === true ? "selected" : ""}>true</option><option value="false" ${v === false ? "selected" : ""}>false</option></select>`;
    if (type === "integer" || type === "number") return lab + `<input id="${id}" data-arg="${esc(n)}" data-kind="${type}" type="number" ${type === "number" ? `step="any"` : ""} value="${v ?? ""}">`;
    if (type === "object" || type === "array" || !type && p.properties) return lab + `<textarea id="${id}" data-arg="${esc(n)}" data-kind="json" rows="3" class="mono">${v != null ? esc(JSON.stringify(v, null, 1)) : ""}</textarea>`;
    return lab + `<input id="${id}" data-arg="${esc(n)}" data-kind="string" value="${esc(v ?? "")}">`;
  }).join("");
}

function readFields(el) {
  const out = {};
  el.querySelectorAll("[data-arg]").forEach(f => {
    const raw = f.value.trim(); if (raw === "") return;
    const k = f.dataset.kind;
    out[f.dataset.arg] = k === "enum" ? JSON.parse(raw) : k === "boolean" ? raw === "true" : k === "integer" ? parseInt(raw, 10)
      : k === "number" ? Number(raw) : k === "json" ? JSON.parse(raw) : raw;
  });
  return out;
}

const runTool = (name, args, opts = {}) => api("POST", `/api/workspaces/${S.ws}/system/call`, {tool: name, arguments: args, ...opts});
function resultNotes(r) {
  return `${r.withheld_columns?.length ? `<p class="small muted" style="margin-top:8px">Withheld as personal data: ${r.withheld_columns.map(c => `<span class="redact">${icon("eye-off", 11)}${esc(c)}</span>`).join(" ")}</p>` : ""}${
    r.masked?.length ? `<p class="small muted" style="margin-top:6px">Personal details masked inside: ${r.masked.map(esc).join(", ")}</p>` : ""}`;
}

function viewSystem() {
  const w = S.wsInfo, owner = w.role === "owner", sys = w.system;
  const on = w.tools.filter(t => t.enabled).length, writes = w.tools.filter(t => !t.read_only).length;
  $("#view").innerHTML = `${head(esc(w.label), `${esc(sys.kind === "mcp" ? "MCP server" : "REST API")} at <code>${esc(sys.url)}</code>${sys.base ? ` · base <code>${esc(sys.base)}</code>` : ""} · ${esc(sys.server || "")} · auth: ${esc(sys.auth)}`,
      `${owner ? `<button id="rf">${icon("refresh-cw", 14)}Refresh tools</button>` : ""}<button class="primary" data-view2="ask">${icon("message-square", 15)}Ask ${esc(w.label)}</button>`)}
    <div class="facts"><div><b>${w.tools.length}</b><span>tools offered</span></div><div><b>${on}</b><span>switched on</span></div>
      <div><b>${writes}</b><span>may change data</span></div><div><b>${w.tools.length - writes}</b><span>read-only</span></div></div>
    <div class="note">${icon("shield-check", 16)}<span>LinkIQ picks a tool for each question and fills its inputs only with values from the question; when it would have to guess, it shows you the form. Tools that may change data always need your confirmation and never run from Claude or Cursor.</span></div>
    <div class="section"><h2>Tools</h2></div>
    ${w.tools.map((t, i) => `<div class="card toolcard"><div class="row"><h2 class="grow">${esc(t.title)} <span class="name">${esc(t.name)}</span></h2>
      <span class="pill ${t.read_only ? "ok" : "warn"}">${t.read_only ? "read-only" : "may change data"}</span>
      ${owner ? `<label class="switch" title="${t.enabled ? "On: the team can use it" : "Off"}"><input type="checkbox" data-en="${i}" ${t.enabled ? "checked" : ""} aria-label="Enable ${esc(t.title)}">${t.enabled ? "On" : "Off"}</label>` : `<span class="pill">${t.enabled ? "on" : "off"}</span>`}
      ${t.enabled ? `<button class="small" data-try="${i}">${icon("play", 13)}Try</button>` : ""}</div>
      ${t.description ? `<p class="small muted" style="margin-top:6px;max-width:90ch">${esc(t.description)}</p>` : ""}<div id="try-${i}"></div></div>`).join("")}
    ${owner ? `<div class="card"><h2>Remove ${esc(w.label)}</h2><p class="small muted" style="margin:4px 0 12px">Removes the connection and its stored credentials from LinkIQ. The system isn't touched.</p><button class="danger" id="rm">${icon("trash-2", 14)}Remove ${esc(w.label)}</button></div>` : ""}`;
  $$("[data-view2]").forEach(b => b.onclick = () => go(b.dataset.view2));
  $("#rf")?.addEventListener("click", () => guard(async () => { const r = await api("POST", `/api/workspaces/${S.ws}/system/refresh`);
    toast(`${plural(r.tools.length, "tool")} read again.`); await loadWorkspace(); render(); }));
  $$("[data-en]").forEach(b => b.onchange = () => guard(async () => {
    const t = w.tools[+b.dataset.en];
    let ack = false;
    if (b.checked && !t.read_only) {
      ack = confirm(`“${t.title}” may change data in ${w.label}. Let the team use it? Every call will still need confirmation, and it never runs from Claude or Cursor.`);
      if (!ack) { b.checked = false; return; }
    }
    await api("PATCH", `/api/workspaces/${S.ws}/system/tools`, {name: t.name, enabled: b.checked, acknowledge: ack});
    S.me = await api("GET", "/api/me"); await loadWorkspace(); render();
  }, () => { b.checked = !b.checked; }));
  $$("[data-try]").forEach(b => b.onclick = () => {
    const i = +b.dataset.try, t = w.tools[i], box = $(`#try-${i}`);
    box.innerHTML = `<form data-tf class="subform">${fieldsHtml(t.input_schema, {}, `t${i}`)}<div class="actions"><button class="primary" type="submit">${icon("play", 14)}${t.read_only ? "Run" : "Confirm and run"}</button></div><div data-out></div></form>`;
    $("[data-tf]", box).onsubmit = e => { e.preventDefault(); guard(async () => {
      if (!t.read_only && !confirm(`Run “${t.title}”? It may change data in ${w.label}.`)) return;
      $("[data-out]", box).innerHTML = skeleton();
      const r = await runTool(t.name, readFields(box), {confirmed: !t.read_only});
      const text = r.rows.length === 1 && r.columns.length === 1 && typeof r.rows[0][r.columns[0]] === "string";
      $("[data-out]", box).innerHTML = `<div style="margin-top:12px">${text ? `<div class="tooltext">${redacted(r.rows[0][r.columns[0]])}</div>` : `<p>${esc(narrate({result: {rows: r.rows}}))}</p>${tableHtml(r.columns, r.rows)}`}${resultNotes(r)}
        <p class="xs faint mono" style="margin-top:8px">${esc(r.call)} · ${r.call_ms} ms</p></div>`;
    }); };
  });
  $("#rm")?.addEventListener("click", async () => { if (await confirmDialog({title: `Remove ${w.label}?`, body: `It is removed from LinkIQ for everyone in the workspace. ${w.kind === "dataset" ? "The dataset's tables are deleted." : w.kind === "system" ? "Stored credentials are deleted; the system isn't touched." : "Your database isn't touched."}`, action: `Remove ${w.label}`, danger: true})) guard(async () => {
    await api("DELETE", `/api/workspaces/${S.ws}`); S.conv = null; S.thread = []; S.me = await api("GET", "/api/me");
    S.ws = S.me.workspaces[0]?.id || null; await loadWorkspace(); go("home"); }); });
}

// ---------------------------------------------------------------- datasets
async function viewDatasets() {
  $("#view").innerHTML = `${head("Datasets", "")}<div class="card">${skeleton()}</div>`;
  const fresh = ticket();
  const d = await guard(() => api("GET", "/api/datasets")); if (!d || !fresh()) return;
  if (!d.enabled) { $("#view").innerHTML = `${head("Datasets", "")}<div class="card empty"><h2>Datasets are off</h2><p class="muted">Set <code>LINKIQ_DATASETS_URL</code> to a Postgres database LinkIQ may write to (<code>make dev</code> does this).</p></div>`; return; }
  const src = d.sources;
  const tablesOf = ws => [...new Set(src.filter(s => s.workspace === ws).map(s => s.table))];
  const colsOf = (ws, t) => (src.find(s => s.workspace === ws && s.table === t)?.columns || []);
  const wsOpts = [...new Map(src.map(s => [s.workspace, s.label])).entries()];
  $("#view").innerHTML = `${head("Datasets", "Combine tables, even across databases, or upload a CSV. Personal columns are never copied, and masked text stays masked. Every dataset is askable like a database.")}
    <div class="card flush"><div class="cardhead"><h2>Your datasets</h2></div>
      ${d.datasets.length ? `<table><thead><tr><th>Name</th><th>Built from</th><th class="num">Rows</th><th>ML-ready</th><th><span class="sr-only">Actions</span></th></tr></thead><tbody>
        ${d.datasets.map(x => `<tr><td><b style="font-weight:500">${esc(x.name)}</b></td><td class="small muted">${esc(x.kind === "csv" ? "CSV upload" : (x.plan?.inputs || []).map(i => i.source).join(" + "))}</td>
          <td class="num">${fmtNum(x.rows ?? 0)}</td><td class="small">${(x.prepared || []).map(p => `<span class="pill ok">${esc(p.table.split(".").pop())}</span>`).join(" ") || `<span class="faint">–</span>`}</td>
          <td style="text-align:right;white-space:nowrap"><button class="small" data-open="${x.workspace}">${icon("message-square", 14)}Ask</button> <button class="small" data-prep="${x.workspace}">${icon("sliders-horizontal", 14)}Prepare for ML</button></td></tr>`).join("")}</tbody></table>`
        : `<p class="muted cardpad">None yet. Combine two tables below, or upload a CSV.</p>`}</div>
    <div class="grid2">
      <div class="card"><h2>${icon("git-merge", 17)} Combine two tables</h2><p class="small muted" style="margin:4px 0 6px">Join tables you own, even across databases. LinkIQ suggests the keys and shows how well they match before building.</p>
        <form id="mf">
          <label>Name</label><input name="name" placeholder="Customer value" required>
          ${[0, 1].map(i => `<fieldset class="joinbox"><legend class="small muted">${i ? "Join with" : "Start from"}</legend>
            <div class="row"><select data-w="${i}" style="width:auto" aria-label="Source">${wsOpts.map(([w, l]) => `<option value="${w}">${esc(l)}</option>`).join("")}</select>
            <select data-t="${i}" class="grow" style="width:auto" aria-label="Table"></select></div>
            <label>Columns ${i ? `<span class="faint">(or summarise below)</span>` : ""}</label><select data-c="${i}" multiple size="4"></select>
            ${i ? `<label>Summarise per key <span class="faint">(optional)</span></label><div class="row"><select data-agg style="width:auto" aria-label="Summary"><option value="">keep rows</option><option>sum</option><option>avg</option><option>count</option><option>max</option></select><select data-aggc class="grow" style="width:auto" aria-label="Column"></select></div>
            <label>Match on</label><div class="row"><select data-lk class="grow" style="width:auto" aria-label="Left key"></select><span class="muted">=</span><select data-rk class="grow" style="width:auto" aria-label="Right key"></select></div>` : ""}
            </fieldset>`).join("")}
          <div class="actions" style="margin-top:14px"><button type="button" id="pv">${icon("table", 14)}Preview</button><button class="primary" type="submit" disabled id="mk">Build dataset</button></div>
          <div id="mres"></div></form></div>
      <div class="card"><h2>${icon("file-up", 17)} Upload a CSV</h2><p class="small muted" style="margin:4px 0 6px">Types are inferred; NA, null, ? and blanks count as missing. Up to 20 MB.</p>
        <form id="uf"><label>Name</label><input name="name" placeholder="Penguins" required>
          <label>File</label><input type="file" id="file" accept=".csv,text/csv" required>
          <label>Key column <span class="faint">(optional)</span></label><input name="key" placeholder="id">
          <div class="actions" style="margin-top:14px"><button class="primary" type="submit">${icon("file-up", 14)}Upload</button></div><div id="ures"></div></form></div>
    </div>`;
  $$("[data-open]").forEach(b => b.onclick = () => guard(() => switchTo(b.dataset.open, "ask")));
  $$("[data-prep]").forEach(b => b.onclick = () => prepDialog(b.dataset.prep, d.datasets.find(x => x.workspace === b.dataset.prep)));
  const fill = i => {
    const ws = $(`[data-w="${i}"]`).value, tSel = $(`[data-t="${i}"]`);
    if (!tSel.options.length || tSel.dataset.ws !== ws) { tSel.innerHTML = tablesOf(ws).map(t => `<option>${esc(t)}</option>`).join(""); tSel.dataset.ws = ws; }
    const cols = colsOf(ws, tSel.value).map(c => c.name || c);
    $(`[data-c="${i}"]`).innerHTML = cols.map(c => `<option ${i === 0 ? "selected" : ""}>${esc(c)}</option>`).join("");
    if (i === 1) {
      $("[data-aggc]").innerHTML = `<option value="">rows</option>` + cols.map(c => `<option>${esc(c)}</option>`).join("");
      $("[data-rk]").innerHTML = cols.map(c => `<option>${esc(c)}</option>`).join("");
    }
    const left = colsOf($(`[data-w="0"]`).value, $(`[data-t="0"]`).value).map(c => c.name || c);
    const right = colsOf($(`[data-w="1"]`).value, $(`[data-t="1"]`).value).map(c => c.name || c);
    $("[data-lk]").innerHTML = left.map(c => `<option>${esc(c)}</option>`).join("");
    const shared = left.find(c => right.includes(c) && /_id$|^id$|code|country|name/.test(c)) || left.find(c => right.includes(c));
    if (shared) { $("[data-lk]").value = shared; $("[data-rk]").value = shared; }
    $("#mk").disabled = true;
  };
  [0, 1].forEach(i => { $(`[data-w="${i}"]`).onchange = () => { $(`[data-t="${i}"]`).dataset.ws = ""; fill(i); }; $(`[data-t="${i}"]`).onchange = () => fill(i); });
  if (src.length) { fill(0); fill(1); }
  const spec = () => {
    const f = $("#mf"), pick = i => [...$(`[data-c="${i}"]`).selectedOptions].map(o => o.value);
    const right = {alias: "b", workspace: $(`[data-w="1"]`).value, table: $(`[data-t="1"]`).value,
                   join: {how: "left", on: [{left: `a.${$("[data-lk]").value}`, right: $("[data-rk]").value}]}};
    const agg = $("[data-agg]").value;
    if (agg) right.aggregate = {group_by: [$("[data-rk]").value], metrics: [{op: agg, column: agg === "count" ? null : $("[data-aggc]").value || null,
      as: `${agg}_${agg === "count" ? "rows" : $("[data-aggc]").value}`.toLowerCase()}]};
    else right.columns = [...new Set([$("[data-rk]").value, ...pick(1)])];
    return {name: f.name.value, inputs: [{alias: "a", workspace: $(`[data-w="0"]`).value, table: $(`[data-t="0"]`).value, columns: pick(0)}, right]};
  };
  $("#pv").onclick = () => guard(async () => {
    $("#mres").innerHTML = `<p class="row small muted" style="margin-top:10px">${spinner("Previewing…")}</p>`;
    const p = await api("POST", "/api/datasets/preview", spec());
    const j = p.joins?.[0];
    $("#mres").innerHTML = `<div class="${j && j.matched < j.total ? "warn" : "okbox"}">${fmtNum(p.row_count)} rows · ${p.plan.columns.length} columns${j ? ` · ${fmtNum(j.matched)} of ${fmtNum(j.total)} rows matched` : ""}${j?.repeated_keys ? ` · ${fmtNum(j.repeated_keys)} keys repeat (up to ×${j.max_repeat}), so rows multiply. Summarise the right side to avoid that.` : ""}</div>
      <p class="small muted">Columns: ${p.plan.columns.map(esc).join(", ")}</p>`;
    $("#mk").disabled = false;
  }, () => { $("#mres").innerHTML = ""; });
  $("#mf").onsubmit = e => { e.preventDefault(); guard(async () => {
    $("#mres").innerHTML = `<p class="row small muted" style="margin-top:10px">${spinner("Building…")}</p>`;
    const r = await api("POST", "/api/datasets", spec());
    toast(`Built ${r.label || r.workspace}. It's askable now.`); S.me = await api("GET", "/api/me"); viewDatasets(); }, () => { $("#mres").innerHTML = ""; }); };
  $("#uf").onsubmit = e => { e.preventDefault(); const file = $("#file").files[0]; if (!file) return;
    guard(async () => {
      $("#ures").innerHTML = `<p class="row small muted" style="margin-top:10px">${spinner("Importing…")}</p>`;
      const text = await file.text();
      const r = await api("POST", "/api/datasets/csv", {name: e.target.name.value, key: e.target.key.value || null, text});
      $("#ures").innerHTML = `<div class="okbox">Imported ${fmtNum(r.rows ?? r.dataset?.rows ?? 0)} rows. Next: ask it a question, or prepare it for ML.</div>`;
      S.me = await api("GET", "/api/me"); setTimeout(viewDatasets, 1500);
    }, () => { $("#ures").innerHTML = ""; }); };
}

function prepDialog(ws, ds) {
  const table = ds.table?.includes(".") ? ds.table : `${ds.schema}.${ds.table}`;
  modal(`<h2>Prepare ${esc(ds.name)} for ML</h2><p>LinkIQ profiles every column and proposes a recipe: drop, impute, clip outliers, scale, one-hot, date parts, text embeddings and a train/test split. Statistics are fitted on the train rows only. Nothing changes until you apply it.</p>
    <label for="tg">Predict (target)</label><select id="tg"><option value="">(none, just clean)</option></select>
    <div id="rc" style="margin-top:14px">${skeleton()}</div>
    <div class="foot"><button class="primary" id="ap" disabled>Apply recipe</button><button data-close>Close</button></div>`, async bg => {
    const load = async target => guard(async () => {
      const r = await api("POST", `/api/datasets/${ws}/recipe`, {table, target: target || null});
      const sel = $("#tg", bg);
      if (sel.options.length === 1) sel.innerHTML += (r.targets || r.columns.filter(c => c.action !== "drop" && c.action !== "keep_key").map(c => c.name))
        .map(c => `<option>${esc(c.name || c)}</option>`).join("");
      $("#rc", bg).innerHTML = tableHtml([
        {key: "name", label: "Column", render: c => `<td class="mono small">${esc(c.name)}</td>`},
        {key: "action", label: "Action", render: c => `<td><span class="pill ${c.action === "drop" ? "" : "accent"}">${esc(human(c.action))}</span></td>`},
        {key: "why", label: "Why", sort: false, render: c => `<td class="small muted">${esc(c.why || c.reason || "")}</td>`}], r.columns, {pageSize: 10});
      $("#ap", bg).disabled = false; $("#ap", bg).onclick = () => guard(async () => {
        $("#ap", bg).disabled = true; $("#ap", bg).innerHTML = spinner("Applying");
        const out = await api("POST", `/api/datasets/${ws}/prepare`, {recipe: r});
        $("#rc", bg).innerHTML = `<div class="okbox">Wrote ${esc(out.table)}: ${fmtNum(out.rows_after ?? 0)} rows (${fmtNum(out.train ?? 0)} train / ${fmtNum(out.test ?? 0)} test), ${plural(out.features?.length || 0, "feature")}.</div>
          <div class="actions"><a class="btn" href="/api/workspaces/${ws}/export?table=${encodeURIComponent(out.table)}">${icon("download", 14)}Download CSV</a>
          <a class="btn" href="/api/datasets/${ws}/recipe.py?table=${encodeURIComponent(out.table)}">${icon("code", 14)}Python recipe</a></div>`;
        $("#ap", bg).innerHTML = "Applied";
      });
    });
    $("#tg", bg).onchange = e => load(e.target.value);
    load("");
  });
}

// ---------------------------------------------------------------- tools, team, activity
async function viewTools() {
  const fresh = ticket();
  const tools = await guard(() => api("GET", `/api/workspaces/${S.ws}/tools`)); if (!tools || !fresh()) return;
  $("#view").innerHTML = `${head("Saved tools", "Questions an owner saved for the team. Each runs a fixed, checked plan, always read-only; Claude and Cursor see them over MCP too.")}
    ${tools.map(t => `<div class="card"><div class="row"><h2 class="grow">${esc(t.name)}</h2><button data-run="${t.slug}">${icon("play", 14)}Run</button>
      <button class="ghost" data-askq="${esc(t.question)}">${icon("message-square", 14)}Open in Ask</button>
      ${S.wsInfo.role === "owner" ? `<button class="ghost danger" data-del="${t.slug}" aria-label="Remove ${esc(t.name)}">${icon("trash-2", 14)}</button>` : ""}</div>
      <p class="small muted" style="margin-top:4px">“${esc(t.question)}” · saved by ${esc(t.author || "someone")}</p><div id="out-${t.slug}"></div></div>`).join("")
      || `<div class="card empty"><h2>No saved tools yet</h2><p class="muted">After an answer you trust, choose <b>Save as a tool</b>. The team, Claude and Cursor can then run exactly that plan.</p>
      <div class="actions"><button class="primary" data-view2="ask">${icon("message-square", 14)}Ask a question</button></div></div>`}`;
  $$("[data-view2]").forEach(b => b.onclick = () => go(b.dataset.view2));
  $$("[data-askq]").forEach(b => b.onclick = () => { S.prefill = b.dataset.askq; go("ask"); });
  $$("[data-run]").forEach(b => b.onclick = () => guard(async () => {
    $(`#out-${b.dataset.run}`).innerHTML = skeleton();
    const r = await api("POST", `/api/workspaces/${S.ws}/tools/${b.dataset.run}/run`);
    $(`#out-${b.dataset.run}`).innerHTML = `<p style="margin:12px 0 4px">${redacted(narrate({result: {rows: r.rows}}))}</p>${tableHtml(r.columns, r.rows)}`; }));
  $$("[data-del]").forEach(b => b.onclick = async () => { if (await confirmDialog({title: "Remove this saved tool?", body: "The team, Claude and Cursor can no longer run it. Answers already given are kept.", action: "Remove tool", danger: true})) guard(async () => { await api("DELETE", `/api/workspaces/${S.ws}/tools/${b.dataset.del}`); viewTools(); }); });
}

function viewTeam() {
  const w = S.wsInfo;
  if (w.role !== "owner") { $("#view").innerHTML = `${head("Team", "")}<div class="card"><p>You're an analyst in ${esc(w.label)}: you can ask, search and export. Owners manage the team.</p></div>`; return; }
  $("#view").innerHTML = `${head(`Team of ${esc(w.label)}`, "Owners connect, share tables, build datasets and invite. Analysts ask, search and export. Personal columns stay withheld for everyone.")}
    <div class="card"><h2>Invite someone</h2>
    <form id="inv" class="row" style="margin-top:12px"><label class="sr-only" for="ie">Email</label><input id="ie" name="email" type="email" placeholder="colleague@company.com" required class="grow" style="width:auto">
    <label class="sr-only" for="ir">Role</label><select id="ir" name="role" style="width:auto"><option value="analyst">Analyst: ask, search, export</option><option value="owner">Owner: also connect, share, build, invite</option></select>
    <button class="primary" type="submit">${icon("mail", 14)}Create invite link</button></form>
    <p class="hint">LinkIQ makes a one-time link. Send it yourself: it works only when that person signs in with that email.</p><div id="invlink"></div></div>
    <div class="card flush"><table><thead><tr><th>Person</th><th>Role</th><th>Rows they see</th><th>Status</th><th><span class="sr-only">Actions</span></th></tr></thead><tbody>
    ${w.members.map(m => `<tr><td>${esc(m.name || m.email)}<div class="xs faint">${esc(m.email)}</div></td><td>${m.role}</td>
      <td class="small">${m.role === "owner" ? "All" : `${m.scope ? JSON.parse(m.scope).map(r => `${esc(r.table.split(".").pop())}.${esc(r.column)} in ${esc(r.values.join(", "))}`).join("; ") : "All"} <button class="link" data-scope="${esc(m.email)}">${m.scope ? "Change" : "Limit"}</button>`}</td>
      <td>${m.status === "active" ? `<span class="pill ok">Active</span>` : `<span class="pill warn">Invited (link not used yet)</span>`}</td><td style="text-align:right">${m.email !== S.me.email ? `<button class="small ghost danger" data-rmm="${esc(m.email)}">Remove</button>` : ""}</td></tr>`).join("")}</tbody></table></div>`;
  $("#inv").onsubmit = e => { e.preventDefault(); guard(async () => { const f = Object.fromEntries(new FormData(e.target));
    const r = await api("POST", `/api/workspaces/${S.ws}/members`, f);
    if (r.code) {
      const link = `${location.origin}/#invite=${r.code}`;
      await loadWorkspace(); render();
      $("#invlink").innerHTML = `<div class="okbox">Send this link to ${esc(r.email)}. It's shown once and works only for that email.${codeBlock(link, {id: "il", label: "Copy link"})}<div class="actions"><button id="cpl">${icon("copy", 14)}Copy link</button></div></div>`;
      $("#cpl").onclick = () => copy(link);
    } else { toast(`${f.email} is now ${r.role}.`); await loadWorkspace(); render(); } }); };
  $$("[data-scope]").forEach(b => b.onclick = () => scopeModal(b.dataset.scope));
  $$("[data-rmm]").forEach(b => b.onclick = async () => { if (!await confirmDialog({title: `Remove ${b.dataset.rmm}?`, body: "They lose access to this workspace straight away. You can invite them again later.", action: "Remove person", danger: true})) return; guard(async () => {
    await api("DELETE", `/api/workspaces/${S.ws}/members/${encodeURIComponent(b.dataset.rmm)}`); await loadWorkspace(); render(); }); });
}

function scopeModal(email) {
  const w = S.wsInfo, m = w.members.find(x => x.email === email), cur = m?.scope ? JSON.parse(m.scope)[0] : null;
  const opts = w.tables.flatMap(t => t.columns.filter(c => !c.withheld).map(c => `${t.table}|${c.name}`));
  modal(`<h2>Limit the rows ${esc(m?.name || email)} sees</h2><p>Every answer, saved tool and AI-tool call will only read rows where this column has one of these values, including totals from related tables. Search and export are turned off for them.</p>
    <form id="scf"><label for="scc">Column</label><select id="scc" name="col">${opts.map(o => `<option ${cur && o === `${cur.table}|${cur.column}` ? "selected" : ""}>${esc(o.replace("|", " · "))}</option>`).join("")}</select>
    <label for="scv">Allowed values (comma-separated)</label><input id="scv" name="values" value="${esc(cur?.values.join(", ") || "")}" placeholder="France, Belgium">
    <div class="foot"><button class="primary" type="submit">Save rule</button><button type="button" id="scx">Remove limit</button><button type="button" data-close>Cancel</button></div></form>`,
    bg => {
      const save = rules => guard(async () => { await api("PUT", `/api/workspaces/${S.ws}/members/${encodeURIComponent(email)}/scope`, {rules}); bg.remove(); await loadWorkspace(); render(); toast("Access rule saved."); });
      $("#scx", bg).onclick = () => save([]);
      $("#scf", bg).onsubmit = e => { e.preventDefault(); const [table, column] = $("#scc", bg).value.split(" · ");
        const values = $("#scv", bg).value.split(",").map(v => v.trim()).filter(Boolean);
        if (values.length) save([{table, column, values}]); };
    });
}

async function viewActivity() {
  $("#view").innerHTML = `${head("Activity", "")}<div class="card">${skeleton()}</div>`;
  const fresh = ticket();
  const rows = await guard(() => api("GET", `/api/workspaces/${S.ws}/activity`)); if (!rows || !fresh()) return;
  const groups = S.wsInfo.role === "owner" ? await api("GET", `/api/workspaces/${S.ws}/insights`).catch(() => null) : null;
  if (!fresh()) return;
  $("#view").innerHTML = `${head("Activity", S.wsInfo.role === "owner" ? "Everything anyone did in this workspace. Questions from Claude or Cursor say “via token”." : "What you did in this workspace.")}
    ${groups?.groups?.length ? `<div class="card flush"><div class="cardhead"><h2>What people ask</h2>
    <p class="small muted" style="margin-top:4px">${groups.questions} questions grouped by meaning (SIE encode). A low answered share means people need something LinkIQ can't plan yet: share a table or save a tool.</p></div>
    <table><thead><tr><th>Group</th><th class="num">Asked</th><th class="num">Answered</th><th>Examples</th></tr></thead><tbody>
    ${groups.groups.map(g => `<tr><td>${esc(g.label)}</td><td class="num">${g.count}</td><td class="num">${g.answered}/${g.count}</td><td class="small muted">${g.examples.map(esc).join(" · ")}</td></tr>`).join("")}
    </tbody></table></div>` : ""}<div class="card flush"><div class="cardhead row filterbar">
      <label class="sr-only" for="af">Filter activity</label><input id="af" type="search" class="grow" placeholder="Filter by person, action or question" autocomplete="off">
      <label class="sr-only" for="ao">Outcome</label><select id="ao" style="width:auto"><option value="">Any outcome</option>${[...new Set(rows.map(r => r.outcome))].map(o => `<option>${esc(o)}</option>`).join("")}</select>
      <span class="small muted num" id="ac" aria-live="polite"></span></div><div id="atable"></div></div>`;
  const act = rows.map(r => { const d = JSON.parse(r.detail || "{}");
    return {...r, text: `${d.question || d.query || d.table || d.email || d.name || d.tool || ""}${d.via === "token" ? " · via token" : ""}${d.ms ? ` · ${d.ms} ms` : ""}`}; });
  const cols = [
    {key: "created", label: "When", num: false, value: r => r.created, render: r => `<td class="small muted nowrap">${when(r.created)}</td>`},
    {key: "actor", label: "Who", render: r => `<td>${esc(r.actor || "–")}</td>`},
    {key: "action", label: "What", render: r => `<td><span class="mono small">${esc(r.action)}</span> ${r.outcome !== "ok" ? `<span class="pill">${esc(r.outcome)}</span>` : ""}</td>`},
    {key: "text", label: "Detail", render: r => `<td class="small muted">${esc(r.text)}</td>`},
  ];
  const draw = () => {
    const q = $("#af").value.trim().toLowerCase(), o = $("#ao").value;
    const shown = act.filter(r => (!o || r.outcome === o) && (!q || `${r.actor} ${r.action} ${r.text}`.toLowerCase().includes(q)));
    $("#ac").textContent = shown.length === act.length ? plural(act.length, "event") : `${fmtNum(shown.length)} of ${plural(act.length, "event")}`;
    $("#atable").innerHTML = tableHtml(cols, shown, {flush: true, empty: q || o ? "Nothing matches the filter." : "No activity yet."});
  };
  $("#af").oninput = draw; $("#ao").onchange = draw; draw();
}

// ---------------------------------------------------------------- models, AI clients, how it works
async function viewModels() {
  $("#view").innerHTML = `${head("Models on Superlinked SIE", "")}<div class="card">${skeleton()}</div>`;
  const fresh = ticket();
  const [m, c] = await guard(() => Promise.all([api("GET", "/api/models"), api("GET", "/api/costs")])) || []; if (!m || !fresh()) return;
  const lat = m.latency || {};
  $("#view").innerHTML = `${head("Models on Superlinked SIE", `${m.mode === "cloud" ? "Every model runs on Superlinked SIE Cloud: nothing is downloaded." : "Every model LinkIQ uses runs on your machine."} Server ${m.up ? "up" : "down"} · generation ${m.generation_up ? "up" : "down"} · ${m.available} models available, ${m.loaded.length} loaded.`,
      `<button class="primary" id="warm">${icon("zap", 14)}Warm up every model</button>`)}<p id="wres" class="small muted" style="margin:-8px 0 14px"></p>
    <div class="card flush"><table><thead><tr><th>Role</th><th>Model</th><th>Used for</th></tr></thead><tbody>
    ${m.roles.map(r => `<tr><td>${esc(r.role)}</td><td class="mono small">${esc(r.model)}</td><td class="small">${esc(r.use)}</td></tr>`).join("")}</tbody></table></div>
    <div class="card flush"><div class="cardhead"><h2>Latency since start</h2></div><table><thead><tr><th>Call</th><th class="num">Count</th><th class="num">p50</th><th class="num">p95</th></tr></thead><tbody>
    ${Object.entries(lat).map(([k, v]) => `<tr><td>${esc(k)}</td><td class="num">${v.calls}</td><td class="num">${v.p50} ms</td><td class="num">${v.p95} ms</td></tr>`).join("") || `<tr><td colspan="4" class="muted">No calls yet.</td></tr>`}</tbody></table></div>
    ${c ? `<div class="card flush"><div class="cardhead"><h2>Cost since start</h2><span class="small muted">${c.mode === "cloud" ? `SIE Cloud${c.balance ? ` · balance $${c.balance.available_usd}` : ""}` : "Local models: no per-call cost"}</span></div><table><thead><tr><th>Feature</th><th class="num">Calls</th><th class="num">Credits</th><th class="num">Cost</th><th class="num">Per call</th></tr></thead><tbody>
    ${Object.entries(c.by_feature).map(([k, v]) => `<tr><td>${esc(k)}</td><td class="num">${v.calls}</td><td class="num">${fmtNum(v.credits)}</td><td class="num">$${v.usd.toFixed(4)}</td><td class="num">$${v.usd_per_call.toFixed(6)}</td></tr>`).join("") || `<tr><td colspan="5" class="muted">No calls yet.</td></tr>`}
    <tr><td><b>Total</b></td><td class="num">${c.calls}</td><td class="num">${fmtNum(c.credits)}</td><td class="num">$${c.usd.toFixed(4)}</td><td></td></tr></tbody></table></div>` : ""}`;
  $("#warm").onclick = () => guard(async () => { $("#warm").disabled = true; $("#wres").innerHTML = spinner("Loading models…");
    const r = await api("POST", "/api/models/warm");
    $("#wres").textContent = Object.entries(r).map(([k, v]) => `${k} ${typeof v === "number" ? v + " ms" : v}`).join(" · "); $("#warm").disabled = false; });
}

async function viewAI() {
  const fresh = ticket();
  const toks = await guard(() => api("GET", "/api/tokens")) || [];
  if (!fresh()) return;
  const cfg = tok => JSON.stringify({mcpServers: {linkiq: {command: "/ABSOLUTE/PATH/TO/LinkIQ/.venv/bin/python", args: ["-m", "linkiq.mcp_server"],
    env: {LINKIQ_URL: location.origin, LINKIQ_TOKEN: tok}}}}, null, 2);
  $("#view").innerHTML = `${head("Use LinkIQ from Claude or Cursor", "An MCP server with thirteen fixed tools, plus one per table, saved question and system tool, and a personal token that can only read: the AI sees exactly what you can see, runs only read-only system tools, and every question is in Activity.",
      `<button class="primary" id="mk">${icon("key-round", 14)}Create a token</button>`)}
    <div id="tk"></div>
    <div class="card"><h2>The tools Claude and Cursor get</h2>
      <div class="cols">${["workspaces", "describe", "ask", "search", "find_columns", "match_values", "suggest_questions", "saved_tools", "run_saved_tool", "system_tools", "call_system_tool", "ask_anything", "refresh_tools"].map(n => `<span class="col">${n}</span>`).join("")}</div></div>
    <div class="card flush"><div class="cardhead"><h2>Your tokens</h2></div>${toks.length ? `<table><tbody>${toks.map(t => `<tr><td>${icon("key-round", 14)} ${esc(t.label)}</td><td class="small muted">created ${when(t.created)}</td><td style="text-align:right"><button class="small ghost danger" data-rv="${t.id}">Revoke</button></td></tr>`).join("")}</tbody></table>` : `<p class="muted small cardpad">None yet.</p>`}</div>`;
  $("#mk").onclick = () => guard(async () => {
    const r = await api("POST", "/api/tokens", {label: "MCP client"});
    $("#tk").innerHTML = `<div class="card"><div class="okbox">Copy it now: it's shown once. It can read and ask; it can't change anything.</div>
      <p class="small">Add this to Claude Desktop (<code>claude_desktop_config.json</code>) or Cursor (<code>.cursor/mcp.json</code>):</p>${codeBlock(cfg(r.token), {id: "cfg", label: "Copy config"})}
      <p class="small" style="margin-top:10px">Claude Code: <code>claude mcp add linkiq -e LINKIQ_URL=${esc(location.origin)} -e LINKIQ_TOKEN=… -- .venv/bin/python -m linkiq.mcp_server</code></p>
      <div class="actions"><button id="cp">${icon("copy", 14)}Copy config</button></div></div>`;
    $("#cp").onclick = () => copy($("#cfg").textContent);
  });
  $$("[data-rv]").forEach(b => b.onclick = async () => { if (await confirmDialog({title: "Revoke this token?", body: "Claude, Cursor or anything else using it stops working at once. This can't be undone; create a new token if you need one.", action: "Revoke token", danger: true}))
    guard(async () => { await api("DELETE", `/api/tokens/${b.dataset.rv}`); viewAI(); }); });
}

function viewHow() {
  const s = S.me.sie;
  $("#view").innerHTML = `${head("How LinkIQ answers", "Cheapest step first; most questions never reach the LLM. The model never writes SQL: it fills a plan, and LinkIQ checks it against your schema and writes the SQL itself.")}
    <div class="card"><ol class="steps">
      <li><b>Guard.</b> Requests to change data or reveal personal data are refused by rule; GLiClass on SIE catches odd phrasings.</li>
      <li><b>Follow-ups.</b> “only Brazil”, “by year instead”, “top 5” are expanded from your last answer, and you see how it was understood.</li>
      <li><b>Memory.</b> The same question with the same values reuses a plan that worked; verified plans become examples for the LLM.</li>
      <li><b>Route.</b> MiniLM embeddings (SIE <code>encode</code>) shortlist tables; a cross-encoder (SIE <code>score</code>) reranks them.</li>
      <li><b>Filters.</b> Values profiled at connect time are matched in your question; GLiNER (SIE <code>extract</code>) spans are matched by meaning.</li>
      <li><b>Plan.</b> Rules read measure, grouping, time grain and top-N. GLiNER2 reads wordy questions. Only then does a small Qwen model on SIE fill a plan, for the shortlisted tables only.</li>
      <li><b>Check and run.</b> Shared tables only, personal columns refused, joins along your foreign keys, no double counting, values bound, a READ ONLY transaction with a timeout and a row cap.</li>
      <li><b>Systems.</b> For a connected MCP server or REST API, SIE ranks its tools, the LLM fills one tool's inputs, and LinkIQ runs it only if the inputs fit the schema and every value comes from your question.</li>
    </ol></div>
    <div class="card flush"><div class="cardhead"><h2>Models on Superlinked SIE</h2></div><table><tbody>
      ${Object.entries(s.models).map(([k, v]) => `<tr><td>${esc(k)}</td><td class="mono small">${esc(v)}</td></tr>`).join("")}
      <tr><td>SIE server</td><td class="mono small">${esc(s.server)} · ${s.up ? "up" : "down"}</td></tr>
      <tr><td>Generation</td><td class="mono small">${esc(s.generation)} · ${s.generation_up ? "up" : "down"}</td></tr></tbody></table></div>
    ${s.up ? "" : `<div class="warn">${icon("triangle-alert", 16)}<span>SIE is down, so LinkIQ is using keyword routing and rules only. Start it with <code>make sie</code>.</span></div>`}`;
}

boot();
