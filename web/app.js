// LinkIQ web app (Impeccable "Operate" mode). Vanilla JS modules, no build step. Visual system: DESIGN.md.
import { narrate } from "./narrate.js";
import { contours } from "./assembly.js";
import { motionControl } from "./story.js";
import { greeting, quickAsk, startHere, setMenu, syncMotion, mountWaves } from "./workspace.js";
import { renderLanding } from "./landing.js";
import { guideHtml, mountGuide } from "./guide.js";
import { viewKnowledge as knowledgePage, viewResults as resultsPage } from "./knowledge.js";
import { viewPolicies as policiesPage } from "./policies.js";
import { viewApprovals } from "./approvals.js";
import { parseCommand } from "./commands.js";
import { graphCard, wireGraph } from "./knowledge.js";
import { themeSwitch, mountThemeSwitch, setTheme, THEME_MODES } from "./theme.js";
import { barChart, donutChart, emptyChart, lineChart, resultChart } from "./charts.js";
import { $, $$, api, esc, human, plural, toast, modal, confirmDialog, promptDialog, spinner, skeleton, redacted, tableHtml, actionsCell, listPager, pagerHtml, turnPage, codeBlock, copy, ago, when, icon, fmtNum } from "./ui.js";

const S = { me: null, ws: localStorage.getItem("linkiq:ws"), view: localStorage.getItem("linkiq:view") || "home", conv: null, thread: [], convs: [],
            busy: false, askSeq: 0, threadVersion: 0, askFocus: false, announce: "", style: localStorage.getItem("linkiq:answerStyle") || "text", suggestions: [], wsInfo: null, prefill: "" };
const hostedDemo = !!$("meta[name=linkiq-demo]");
const KIND = { database: ["database", "Database"], dataset: ["layers", "Dataset"], system: ["plug-zap", "System"] };

/** Run an action; on failure show why and run `onError` (to undo a spinner). A signed-out person is sent to sign in by the
 *  "linkiq:signedout" listener below. The form or button that started it is disabled meanwhile, so it can't run twice.
 *  shortcut: reads document.activeElement (Safari doesn't focus clicked buttons), pass the element in if that matters. */
let guardDepth = 0;
async function guard(fn, onError) {
  // A guard started inside another (a view reloading after a save) runs plainly: the outer one holds the form.
  const el = guardDepth ? null : document.activeElement, form = el?.closest?.("form"), holder = form || (el?.tagName === "BUTTON" ? el : null);
  if (holder?.getAttribute("aria-busy") === "true") return;
  const btns = (form ? $$("button[type=submit], button:not([type])", form) : holder ? [holder] : []).filter(b => !b.disabled);
  holder?.setAttribute("aria-busy", "true");
  btns.forEach(b => { b.disabled = true; });
  guardDepth++;
  try { return await fn(); } catch (e) { if (e.code !== "signed_out") toast(e.message); onError?.(e); }
  finally { guardDepth--; holder?.removeAttribute("aria-busy"); btns.forEach(b => { b.disabled = false; }); }
}
let signingOut = false;
window.addEventListener("linkiq:signedout", () => {
  if (signingOut || !S.me) return; signingOut = true;
  S.me = null; toast("Your session ended. Sign in again.");
  history.replaceState(null, "", "#login"); boot().finally(() => { signingOut = false; });
});
window.addEventListener("offline", () => toast("You're offline. LinkIQ will work again when the connection is back."));
window.addEventListener("online", () => toast("Back online."));

// ---------------------------------------------------------------- boot
async function boot() {
  const invite = (location.hash.match(/^#invite=(liq_(?:inv|org|ally|key)_[\w-]+)/) || [])[1];
  if (invite) sessionStorage.setItem("linkiq:invite", invite);
  try { S.me = await api("GET", "/api/me"); } catch (e) { S.me = null; if (e.status !== 401) return bootError(e.message); }
  if (!S.me) return renderLanding(() => { clearThread(); S.view = "home"; S.prefill = ""; boot(); });
  document.body.classList.remove("land");
  const code = sessionStorage.getItem("linkiq:invite");
  if (code) {
    sessionStorage.removeItem("linkiq:invite"); history.replaceState(null, "", location.pathname);
    await guard(async () => { const r = await api("POST", "/api/invites/accept", {code}); toast(`You joined ${r.label} as ${r.role}.`);
      if (r.kind) S.view = "org"; else { S.ws = r.workspace; S.view = "ask"; }  // F25: an org or alliance link
      S.me = await api("GET", "/api/me"); });
  }
  if (location.hash && /^#(login|signup)$/.test(location.hash)) history.replaceState(null, "", location.pathname);
  const routed = routeView(); if (routed) S.view = routed;
  const ids = S.me.workspaces.map(w => w.id);
  if (!ids.includes(S.ws)) {
    const inSpace = S.me.workspaces.find(w => spaceOf(w).id === localStorage.getItem("linkiq:space"));
    S.ws = (inSpace || spaces()[0]?.sources[0])?.id || null;  // Personal first, then organizations, then shared
  }
  S.space = spaceOf(S.me.workspaces.find(w => w.id === S.ws)).id;
  try { await loadWorkspace(); } catch (e) { toast(e.message); S.wsInfo = null; S.convs = []; }
  render();
}

/** Not signed out, just unreachable or failing: say so instead of showing the sign-in page. */
function bootError(message) {
  document.body.classList.remove("land");
  $("#root").innerHTML = `<main class="empty" role="alert"><h1>LinkIQ couldn't load</h1><p class="muted">${esc(message)}</p>
    <div class="actions"><button class="primary" id="boot-retry">Try again</button></div></main>`;
  $("#boot-retry").onclick = () => { $("#root").innerHTML = `<p class="muted bootmsg">${spinner("Loading LinkIQ…")}</p>`; boot(); };
  $("#boot-retry").focus();
}

async function loadWorkspace() {
  S.wsInfo = null; S.suggestions = [];
  if (S.ws) {
    localStorage.setItem("linkiq:ws", S.ws);
    const ws = S.ws;
    [S.wsInfo, S.convs] = await Promise.all([api("GET", `/api/workspaces/${ws}`), api("GET", `/api/conversations?ws=${ws}`)]);
    api("GET", `/api/workspaces/${ws}/suggestions?detail=true`).then(s => {
      if (S.ws !== ws) return;
      S.suggestions = s.questions; S.checked = new Set(s.checked);
      if (S.view === "ask" && !S.thread.length) fillSuggestions();
    }).catch(() => {});
  } else S.convs = [];
}

const current = () => S.me.workspaces.find(w => w.id === S.ws);
// Invalidate in-flight answers when the person opens another conversation or source. The response is already stored
// server-side, but it must never be written into a thread that now belongs to a different context.
function clearThread() { S.askSeq++; S.threadVersion++; S.busy = false; S.conv = null; S.thread = []; }
// Each render gets a ticket; an async view whose data arrives after the person moved on must not overwrite the new page.
S.seq = 0;
const ticket = () => { const mine = S.seq; return () => mine === S.seq; };
// The page lives in the URL (#/data), so Back and Forward move between pages, and a link or reload opens the same page.
const routeView = () => ({how: "guide"})[(location.hash.match(/^#\/([a-z]+)$/) || [])[1]] || (location.hash.match(/^#\/([a-z]+)$/) || [])[1];
function go(view, {push = true} = {}) {
  S.view = view; localStorage.setItem("linkiq:view", view);
  if (view === "ask") S.askFocus = true;
  if (push && location.hash !== `#/${view}`) history.pushState({view}, "", `#/${view}`);
  render(); focusPage();
}
function focusPage() { if (S.view !== "ask") requestAnimationFrame(() => $("#view h1")?.focus({preventScroll: true})); window.scrollTo(0, 0); }
window.addEventListener("popstate", () => { const v = routeView(); if (S.me && v && TITLES[v] && v !== S.view) go(v, {push: false}); });
// The signed-out page handles login, signup and history changes in its own account dialog.
async function switchTo(ws, view) { S.ws = ws; clearThread();
  if (ws) { S.space = spaceOf(S.me.workspaces.find(w => w.id === ws)).id; localStorage.setItem("linkiq:space", S.space); } await loadWorkspace(); if (view) { S.view = view; if (view === "ask") S.askFocus = true; } render();
  requestAnimationFrame(() => { if (view) { if (view !== "ask") $("#view h1")?.focus({preventScroll: true}); } else $("#ws")?.focus({preventScroll: true}); }); }

// ---------------------------------------------------------------- shell
// Three levels, named consistently everywhere: a workspace (Personal, an organization, or what partners share with
// you) holds sources (databases, datasets, systems); a source has pages. The sidebar picks the workspace, the top bar
// the source, the navigation the page.
const NAV = [  // grouped by what a person is doing; every group name is distinct from its items
  [null, [["ask", "Ask LinkIQ", "message-square"], ["home", "Overview", "layout-dashboard"], ["convs", "Conversations", "history"]]],
  ["Data", [["data", "Sources", "database"], ["datasets", "Datasets", "layers"], ["knowledge", "Connections", "link"], ["policies", "Policies", "file-text"], ["search", "Search", "search"]]],
  ["Automate", [["tools", "Tools", "wrench"], ["approvals", "Approvals", "shield-check"]]],
  ["Insights", [["analytics", "Analytics", "chart-column"], ["quality", "Quality", "circle-check"], ["results", "Results", "flag"]]],
  ["Admin", [["team", "Members", "users"], ["org", "Organization", "boxes"], ["activity", "Activity", "activity"], ["models", "Models", "cpu"], ["ai", "Claude & Cursor", "plug"]]],
];
// Nav groups fold like dropdowns. The group holding the open page is always open; the rest remember their state.
const NAV_CLOSED = "linkiq:nav:closed";
const navClosed = () => {
  try { return new Set(JSON.parse(localStorage.getItem(NAV_CLOSED) || '["Admin"]')); }
  catch { return new Set(); }
};
const navOpen = (group, items) => !group || items.some(([k]) => k === S.view) || !navClosed().has(group);
function toggleNav(group) {
  const closed = navClosed(), items = NAV.find(([g]) => g === group)?.[1] || [];
  if (navOpen(group, items) && !items.some(([k]) => k === S.view)) closed.add(group); else closed.delete(group);
  localStorage.setItem(NAV_CLOSED, JSON.stringify([...closed]));
  const btn = document.querySelector(`[data-navgroup="${CSS.escape(group)}"]`), open = !closed.has(group) || items.some(([k]) => k === S.view);
  if (btn) { btn.setAttribute("aria-expanded", open); btn.parentElement.classList.toggle("open", open); btn.parentElement.classList.toggle("revealed",open); document.getElementById(btn.getAttribute("aria-controls")).hidden = !open; }
}
const TITLES = {...Object.fromEntries(NAV.flatMap(([, items]) => items.map(([k, l]) => [k, l]))), guide: "Guide"};  // Guide lives in the footer
const NEEDS_WS = new Set(["ask", "search", "data", "analytics", "quality", "tools", "team", "activity"]);
const SPACE_ORDER = id => id === "personal" ? 0 : id === "shared" ? 2 : 1;
const spaceOf = w => w?.space || {id: "personal", label: "Personal"};
/** Workspaces the person can open, each with its sources, in a stable order: Personal, organizations, shared. */
function spaces() {
  const out = new Map();
  for (const w of S.me.workspaces) { const s = spaceOf(w); if (!out.has(s.id)) out.set(s.id, {...s, sources: []}); out.get(s.id).sources.push(w); }
  return [...out.values()].sort((a, b) => SPACE_ORDER(a.id) - SPACE_ORDER(b.id) || a.label.localeCompare(b.label));
}
const currentSpace = () => spaces().find(s => s.id === S.space) || spaces()[0] || {id: "personal", label: "Personal", sources: []};
const KIND_GROUP = {database: "Databases", dataset: "Datasets", system: "Systems"};
const DAY = 86400;
/** Today / Yesterday / Previous 7 days / Previous 30 days / Older, for a unix time. */
function dayBucket(t) {
  const start = new Date(); start.setHours(0, 0, 0, 0); const d = start.getTime() / 1000;
  return t >= d ? "Today" : t >= d - DAY ? "Yesterday" : t >= d - 7 * DAY ? "Previous 7 days" : t >= d - 30 * DAY ? "Previous 30 days" : "Older";
}

// Ask redraws its whole thread; this is what a redraw must keep: which evidence the person opened, where they were, and
// whether they were reading the newest answer (only then does the page follow a new one).
const threadState = () => ({open: $$(".thread details").map(d => d.open), y: scrollY,
  atEnd: innerHeight + scrollY >= document.documentElement.scrollHeight - 120});

function render() {
  S.seq++;
  S.askPrev = S.view === "ask" && $(".thread") ? threadState() : null;
  const me = S.me, ws = current(), sie = me.sie;
  if (!TITLES[S.view]) S.view = "home";
  if (location.hash !== `#/${S.view}` && !/^#invite=/.test(location.hash)) history.replaceState({view: S.view}, "", `#/${S.view}`);
  document.title = `${TITLES[S.view]}${ws && NEEDS_WS.has(S.view) ? ` · ${ws.label}` : ""} · LinkIQ`;
  const k = ws ? KIND[ws.kind] || KIND.database : null;
  const all = spaces(), sp = currentSpace(), inSpace = sp.sources;
  const count = key => key === "data" ? inSpace.length : key === "approvals" ? me.approvals || 0 : 0;
  $("#root").innerHTML = `<a class="skip" href="#view">Skip to content</a><div class="shell" data-view-name="${S.view}">
    <aside class="side" aria-label="LinkIQ">
      <div class="sidehead"><a class="brand" href="#/home" id="brandlink"><span class="mark" aria-hidden="true"></span>LinkIQ</a>
      <button class="ghost small menubtn" id="menubtn" aria-expanded="false" aria-controls="sidebody">${icon("menu", 18)}Menu</button></div>
      <div class="sidebody" id="sidebody">
      <div class="spacepick">
        <label for="wsp" class="sr-only">Workspace</label>
        <div class="spacesel"><span class="spaceicon" aria-hidden="true">${icon(sp.id === "personal" ? "users" : sp.id === "shared" ? "link" : "boxes", 14)}</span>
          <select id="wsp" ${all.length > 1 ? "" : "disabled"}>${all.map(s => `<option value="${esc(s.id)}" ${s.id === sp.id ? "selected" : ""}>${esc(s.label)} · ${plural(s.sources.length, "source")}</option>`).join("") || `<option>Personal</option>`}</select></div>
      </div>
      <button id="newconn">${icon("plus", 15)} Connect a source</button>
      <div class="nav-scroll"><nav class="nav" aria-label="Main">${NAV.map(([group, items]) => {
        const open = navOpen(group, items), id = `ng-${(group || "main").toLowerCase()}`;
        return `<div class="navgroup${open ? " open" : ""}">${group ? `<button class="navtoggle" data-navgroup="${esc(group)}" aria-expanded="${open}" aria-controls="${id}"><span>${group}</span>${icon("chevron-down", 14)}</button>` : ""}
        <div class="navitems" id="${id}" ${open ? "" : "hidden"}>${items.map(([key, label, ic]) =>
        `<button data-view="${key}" class="${S.view === key ? "on" : ""}" ${S.view === key ? 'aria-current="page"' : ""}>${icon(ic, 16)}<span>${label}</span>${count(key) ? `<span class="count">${fmtNum(count(key))}</span>` : ""}</button>`).join("")}</div></div>`; }).join("")}</nav>
      ${S.ws ? convNavHtml(ws) : ""}</div>
      <div class="foot">
        <div class="status"><span title="Superlinked SIE models (search, routing, personal data): ${esc(sie.server)}"><span class="dot ${sie.up ? "ok" : "off"}"></span>SIE ${sie.up ? "on" : "off"}</span>
          <span title="The small language model on Superlinked SIE, used only when the rules can't answer: ${esc(sie.generation)}"><span class="dot ${sie.generation_up ? "ok" : "off"}"></span>Language model ${sie.generation_up ? "on" : "off"}</span></div>
        <div class="themerow"><button class="link" data-view="guide">${icon("book-open", 14)} Guide</button><span class="grow"></span>${motionControl}${themeSwitch()}</div>
        <div class="who"><span class="avatar" aria-hidden="true">${esc((me.name || "?").trim().charAt(0).toUpperCase())}</span><span class="grow whoname">${esc(me.name)}</span><button class="link" id="out">Sign out</button></div>
      </div></div>
    </aside>
    <main id="main">
      <div class="top">
        <nav class="crumbs" aria-label="You are in"><span class="crumb-space">${esc(sp.label)}</span>${icon("chevron-right", 12)}
        ${inSpace.length ? `<span class="srcpick"><label for="ws">Source</label><select id="ws">${Object.entries(KIND_GROUP).map(([kind, group]) => {
          const list = inSpace.filter(w => w.kind === kind);
          return list.length ? `<optgroup label="${group}">${list.map(w => `<option value="${w.id}" ${w.id === S.ws ? "selected" : ""}>${esc(w.label)}</option>`).join("")}</optgroup>` : "";
        }).join("")}</select></span>
        ${ws ? `<span class="kind">${icon(k[0], 14)}${k[1]} · ${ws.kind === "system" ? `${plural(ws.tools, "tool")} on` : plural(ws.tables, "table")}${ws.role !== "owner" ? ` · ${ws.role}` : ""}</span>` : ""}`
        : `<span class="muted small">No sources yet</span>`}</nav>
        <div class="grow"></div>
        <span class="crumb"><b>${TITLES[S.view]}</b></span>
        <button class="ghost small" id="kbtn" title="Quick find" aria-keyshortcuts="Control+k Meta+k">${icon("search", 16)}<span class="find-label">Quick find</span><span class="kbd">${navigator.platform.includes("Mac") ? "⌘" : "Ctrl"} K</span></button>
      </div>
      <div id="view" tabindex="-1"></div>
    </main>
  </div>`;
  $("#out").onclick = () => guard(async () => { await api("POST", "/api/logout"); history.replaceState(null, "", "#login"); boot(); });
  $("#brandlink").onclick = e => { e.preventDefault(); go("home"); };
  $("#newconn").onclick = () => connectDialog();
  $("#kbtn").onclick = palette;
  $("#menubtn").onclick = () => setMenu(!$(".side").classList.contains("open"),true);
  syncMotion();
  requestAnimationFrame(()=> {
    const list = $(".nav-scroll"), active = $(".nav button[data-view].on");
    if (active && list && list.clientHeight) {
      const d = active.getBoundingClientRect().bottom - list.getBoundingClientRect().bottom;
      if (d>0) list.scrollTop += d+8;
    }
  });
  $(".skip").onclick = e => { e.preventDefault(); ($("#view h1") || $("#view")).focus(); };
  mountThemeSwitch($(".side"));
  $("#ws")?.addEventListener("change", e => guard(() => switchTo(e.target.value)));
  $("#wsp")?.addEventListener("change", e => {
    const next = spaces().find(s => s.id === e.target.value); if (!next) return;
    const keep = next.sources.find(w => w.id === S.ws) || next.sources[0];
    guard(async () => { await switchTo(keep.id); requestAnimationFrame(() => $("#wsp")?.focus({preventScroll: true})); toast(`Switched to ${next.label}.`); });
  });
  $$(".side [data-view]").forEach(b => b.onclick = () => { go(b.dataset.view); });
  $$(".side [data-navgroup]").forEach(b => b.onclick = () => toggleNav(b.dataset.navgroup));
  // The conversation list is redrawn on its own (refreshConvs), so its buttons are handled by delegation.
  $(".side").addEventListener("click", e => {
    const c = e.target.closest("[data-conv]"), n = e.target.closest("[data-newconv]"), a = e.target.closest("[data-view-all]");
    if (c) { openConv(c.dataset.conv); }
    if (n) { clearThread(); go("ask"); }
    if (a) { go("convs"); }
  });
  if (!S.ws && NEEDS_WS.has(S.view)) return welcome();
  // A view whose data can't be read shows why and a retry, never a skeleton that spins forever.
  const fresh = ticket(), title = TITLES[S.view];
  const fail = e => { if (fresh() && e?.code !== "signed_out") { console.error(e); loadError(title, e?.message || "Something went wrong.", render); } };
  try { Promise.resolve(({home: viewHome, ask: viewAsk, convs: viewConversations, search: viewSearch, data: viewSources, analytics: viewAnalytics, quality: viewQuality, datasets: viewDatasets, tools: viewTools, team: viewTeam,
    activity: viewActivity, org: viewOrg, knowledge: () => knowledgePage({head, guard, ticket, loading}), policies: () => policiesPage({head, guard, ticket, loading}), results: () => resultsPage({head, guard, ticket, loading}),
    approvals: () => viewApprovals({head, guard, ticket, loading, sources: S.me.workspaces, onCount: n => { if (S.me.approvals !== n) { S.me.approvals = n; render(); } }}), models: viewModels, ai: viewAI, guide: viewGuide})[S.view]()).catch(fail); } catch (e) { fail(e); }
}

/** The sidebar's recent conversations for the current source: pinned first, then the latest few, then a link to all. */
function convNavHtml(ws) {
  const pinned = S.convs.filter(c => c.pinned).slice(0, 4), recent = S.convs.filter(c => !c.pinned).slice(0, Math.max(0, 6 - pinned.length));
  const item = c => `<button data-conv="${c.id}" class="convitem${S.conv === c.id ? " on" : ""}" title="${esc(c.title)}" ${S.conv === c.id ? 'aria-current="true"' : ""}>
    ${icon(c.pinned ? "pin" : "message-square", 13)}<span class="ct">${esc(c.title)}</span><span class="cm">${ago(c.updated).replace(" ago", "")}</span></button>`;
  return `<nav class="nav convs" aria-label="Recent conversations"><div class="convhead"><h4>Recent in ${esc(ws?.label || "this source")}</h4>
    <button class="ghost small icon-only" data-newconv title="New conversation" aria-label="New conversation">${icon("plus", 14)}</button></div>
    ${pinned.length ? `<span class="convgroup">Pinned</span>${pinned.map(item).join("")}` : ""}
    ${recent.length ? `${pinned.length ? `<span class="convgroup">Recent</span>` : ""}${recent.map(item).join("")}` : pinned.length ? "" : `<p class="convempty">No conversations yet. Ask a question to start one.</p>`}
    ${S.convs.length ? `<button class="convall" data-view-all>All conversations</button>` : ""}</nav>`;
}

function head(title, text, actions = "") {
  return `<div class="pagehead"><div class="grow"><h1 tabindex="-1">${title}</h1>${text ? `<p>${text}</p>` : ""}</div>${actions}</div>`;
}

/** A page's loading state: its heading and a skeleton. A page reloading itself after an action (a save, a pause, a new
 *  period) keeps what it shows until the new data arrives, so it never collapses and jumps back to the top. */
function loading(title, text = "", actions = "") {
  const v = $("#view"); if (v.dataset.page === S.view) return;
  v.dataset.page = S.view; v.innerHTML = `${head(title, text, actions)}<div class="card">${skeleton()}</div>`;
}

/** Delegated events on a section, so buttons in paged or redrawn table rows keep working. Bind to an element the view
 *  creates fresh on every draw, never to #view itself, or reloads would stack listeners. */
const on = (root, type, sel, fn) => root?.addEventListener(type, e => { const t = e.target.closest(sel); if (t && root.contains(t)) fn(t, e); });

function loadError(title, message, retry) {
  $("#view").innerHTML = `${head(title, "")}<div class="card empty"><h2>Couldn't load this page</h2>
    <p class="muted">${esc(message)}</p>
    <div class="actions"><button class="primary" id="view-retry">Try again</button></div></div>`;
  $("#view-retry").onclick = retry;
}

// ---------------------------------------------------------------- overview and onboarding
function welcome() {
  $("#view").innerHTML = startHere(S.me,hostedDemo);
  mountWaves();
  for (const point of $$(".sample-sheet .week-point")) point.onclick = () => {
    const select = point.getAttribute("aria-pressed") !== "true";
    $$(".sample-sheet .week-point").forEach(p=>p.setAttribute("aria-pressed",String(select && p===point)));
  };
  $("#go").onclick = () => connectDialog("db");
  $("#gosys").onclick = () => connectDialog("sys");
  if ($("#gofile")) $("#gofile").onclick = () => connectDialog("file");
  $("#loadsample").onclick = async ({currentTarget: button}) => {
    const status = $("#sample-status");
    button.disabled = true;
    status.innerHTML = spinner("Preparing your sample workspace…");
    await guard(async () => {
      const file = await fetch("/static/sample-sales.sqlite").catch(() => null);
      if (!file?.ok) throw new Error("Could not load the sample. Please try again.");
      const r = await api("POST", "/api/sqlite", {
        label: "Sample sales", filename: "sample-sales.sqlite", content: await fileB64(await file.blob())
      });
      if (!button.isConnected) return;
      S.me = await api("GET", "/api/me");
      S.prefill = "Total revenue by region";
      await switchTo(r.id, "ask");
    }, () => { button.disabled = false; status.textContent = ""; });
  };
  $("#golite").onclick = () => connectDialog("lite");
}

async function viewHome() {
  const me = S.me, sp = currentSpace(), mine = sp.sources;
  if (!me.workspaces.length) return welcome();
  $("#view").innerHTML = `${greeting(me.name)}${skeleton()}`;
  const fresh = ticket();
  const [allConvs, toks] = await Promise.all([api("GET", "/api/conversations").catch(() => []), api("GET", "/api/tokens").catch(() => [])]);
  if (!fresh()) return;
  const convs = allConvs.filter(c => mine.some(w => w.id === c.workspace));
  const has = k => mine.some(w => w.kind === k);
  const steps = [
    [has("database"), "Connect a database", "Personal columns are withheld the moment it connects.", "connect"],
    [convs.length > 0, "Ask a question", "Every answer shows the SQL or tool call behind it.", "ask"],
    [has("system"), "Connect a company system", "An MCP server or a REST API over HTTPS.", "system"],
    ...(me.datasets_enabled ? [[has("dataset"), "Build a dataset", "Join tables across databases or upload a CSV.", "datasets"]] : []),
    [toks.length > 0, "Use LinkIQ from Claude or Cursor", "A personal read-only token; the AI sees what you see.", "ai"],
  ];
  const done = steps.filter(s => s[0]).length;
  const byWs = Object.fromEntries(me.workspaces.map(w => [w.id, w]));
  // Chat first: one question box, things to try, sources as chips by kind, recent conversations. Numbers live in Analytics.
  const groups = [["database", "Databases"], ["dataset", "Datasets"], ["system", "APIs & MCP"]].map(([k, title]) => [title, k, mine.filter(w => w.kind === k)]).filter(g => g[2].length);
  const tries = ["show the source map", "policy: how much compensation do I get for a delayed flight?", "what sources do I have", "show costs", "list my saved tools"];
  $("#view").innerHTML = `<div class="desk-home chatfirst">
    ${greeting(me.name)}
    ${quickAsk(current(),everywhere())}
    <div class="home-tries" aria-label="Things to try"><span class="small muted">Try</span>${tries.map(q => `<button class="chip" data-htry="${esc(q)}">${esc(q)}</button>`).join("")}</div>
    <div class="desk-columns">
      <section class="desk-sources">
        <div class="desk-title"><h2>Your sources</h2><button id="hnew" class="small">${icon("plus",15)}Connect</button></div>
        ${groups.map(([title, k, list]) => `<div class="home-group"><h3>${icon((KIND[k] || KIND.database)[0], 14)}${title} <span class="faint">${list.length}</span></h3>
          <div class="home-chips">${list.map(w => `<button data-hask="${w.id}" title="Ask ${esc(w.label)}">${esc(w.label)}</button>`).join("")}</div></div>`).join("") || `<p class="quiet-copy">No sources connected yet.</p>`}
      </section>
      <section class="desk-recent">
        <div class="desk-title"><h2>Pick up where you left off</h2>${convs.length ? `<button class="link small" data-hall>All ${fmtNum(convs.length)} ${icon("arrow-right",14)}</button>` : ""}</div>
        ${convs.length ? convs.slice(0,5).map(c=>`<button class="desk-conv" data-hconv="${c.id}">
          ${icon(c.pinned?"pin":"message-square",16)}
          <span class="cv-name">${esc(c.title)}<small>${esc(byWs[c.workspace]?.label || c.workspace)}</small></span>
          <time>${when(c.updated)}</time>${icon("chevron-right",15)}</button>`).join("") :
          `<p class="quiet-copy">Your questions will appear here so you can pick up where you left off.</p>`}
        ${done < steps.length ? `<details class="desk-steps" open>
          <summary><span>Getting started</span><span class="step-total">${done} of ${steps.length}</span>${icon("chevron-down",16)}</summary>
          <ul class="checklist">${steps.map(([ok,t,d,act])=>`<li class="${ok?"done":""}"><span class="tick">${ok ? icon("check",13) : ""}</span>
            <span class="what grow"><b>${t}</b>${ok ? "" : `<span class="small muted">${d}</span>`}</span>
            ${ok ? '<span class="sr-only">Done</span>' : `<button class="ghost small" aria-label="${t}" data-step="${act}">${icon("arrow-right",16)}</button>`}</li>`).join("")}</ul>
        </details>` : ""}
      </section>
    </div></div>`;
  mountWaves();
  $("#quick-ask").onsubmit = e => {
    e.preventDefault();
    const question = $("#home-question").value.trim();
    if (!question) { $("#home-question").focus(); return; }
    clearThread(); S.prefill=""; go("ask"); ask(question);
  };
  $("#hnew").onclick = () => connectDialog();
  $("#view").onclick = e => {
    const hask = e.target.closest("[data-hask]"), data = e.target.closest("[data-hdata]"), conv = e.target.closest("[data-hconv]"), step = e.target.closest("[data-step]");
    if (hask) guard(() => switchTo(hask.dataset.hask, "ask"));
    if (data) guard(() => switchTo(data.dataset.hdata, "data"));
    if (conv) openConv(conv.dataset.hconv);
    if (e.target.closest("[data-hall]")) go("convs");
    const tr = e.target.closest("[data-htry]"); if (tr) { clearThread(); S.prefill = ""; go("ask"); ask(tr.dataset.htry); }
    if (step) ({connect: () => connectDialog("db"), system: () => connectDialog("sys"), ask: () => go("ask"),
      datasets: () => go("datasets"), ai: () => go("ai")})[step.dataset.step]?.();
  };
}

// ---------------------------------------------------------------- connect
function connectDialog(tab = "db") {
  modal(`<div class="tabs" role="tablist" aria-label="What to connect"><button class="${tab === "db" ? "on" : ""}" data-tab="db" role="tab" aria-selected="${tab === "db"}" aria-controls="pane-db" id="tab-db">PostgreSQL database</button>
      <button class="${tab === "lite" ? "on" : ""}" data-tab="lite" role="tab" aria-selected="${tab === "lite"}" aria-controls="pane-lite" id="tab-lite">Database file</button>
      <button class="${tab === "file" ? "on" : ""}" data-tab="file" role="tab" aria-selected="${tab === "file"}" aria-controls="pane-file" id="tab-file">File or link</button>
      <button class="${tab === "sys" ? "on" : ""}" data-tab="sys" role="tab" aria-selected="${tab === "sys"}" aria-controls="pane-sys" id="tab-sys">Company system</button></div>
    <div data-pane="sys" role="tabpanel" id="pane-sys" aria-labelledby="tab-sys" ${tab === "sys" ? "" : "hidden"}>${systemForm()}</div>
    <div data-pane="lite" role="tabpanel" id="pane-lite" aria-labelledby="tab-lite" ${tab === "lite" ? "" : "hidden"}><h2>Connect a database file</h2>
      <p>A <b>SQLite</b> or <b>DuckDB</b> file, or <b>Parquet</b> files (one table each, joined by their <code>…_id</code> columns). LinkIQ keeps its own copy, opens it read-only and withholds personal columns, like any database. Views are read as tables.</p>
      <form id="qf"><label for="ql">Name</label><input id="ql" name="label" placeholder="Flights" required autocomplete="off">
      <label for="qfile">File <span class="faint">(.sqlite, .db, .duckdb, or several .parquet; up to ${hostedDemo ? 10 : 200} MB)</span></label><input type="file" id="qfile" multiple accept=".sqlite,.sqlite3,.db,.duckdb,.parquet,application/vnd.sqlite3,application/x-sqlite3">
      <label for="qu">Or a public URL</label><input id="qu" name="url" placeholder="https://example.com/data.sqlite" autocomplete="off" spellcheck="false">
      <p class="hint">The copy is removed with the source. Upload a new version, or refresh one from a URL, on its Data page: members and row rules stay.</p>
      <div class="foot"><button class="primary" type="submit">Connect</button><button type="button" data-close>Cancel</button><span id="qs" class="row"></span></div></form></div>
    <div data-pane="file" role="tabpanel" id="pane-file" aria-labelledby="tab-file" ${tab === "file" ? "" : "hidden"}><h2>Import a file, link or Google Sheet</h2>
      <p>A CSV, Excel (.xlsx) or JSON file becomes a dataset table: personal data is found first, then you can ask, search, join and export it.</p>
      ${fileForm("d")}</div>
    <div data-pane="db" role="tabpanel" id="pane-db" aria-labelledby="tab-db" ${tab === "db" ? "" : "hidden"}><h2>Connect a PostgreSQL database</h2>
      <p>LinkIQ reads the schema and keys, withholds personal columns and runs only read-only transactions.</p>
      <form id="cf"><label for="cl">Name</label><input id="cl" name="label" placeholder="Sales warehouse" required autocomplete="off">
      <label for="cu">Connection URL</label><input id="cu" name="url" placeholder="postgresql://reader@host:5432/db" required autocomplete="off" spellcheck="false">
      <p class="hint">Use a login that can only read. The URL is encrypted at rest and never shown again.</p>
      <div class="foot"><button class="primary" type="submit">Connect</button><button type="button" data-close>Cancel</button><span id="cs" class="row"></span></div></form></div>`,
    bg => {
      if (!S.me.datasets_enabled) $("#tab-file", bg).hidden = true;
      bg.querySelectorAll("[data-tab]").forEach(b => b.onclick = () => {
        bg.querySelectorAll("[data-tab]").forEach(x => { x.classList.toggle("on", x === b); x.setAttribute("aria-selected", String(x === b)); });
        bg.querySelectorAll("[data-pane]").forEach(p => p.hidden = p.dataset.pane !== b.dataset.tab);
        $(`[data-pane="${b.dataset.tab}"] input`, bg)?.focus();
      });
      mountSystemForm(bg);
      mountFileForm(bg, "d", async r => { bg.remove(); S.me = await api("GET", "/api/me"); await switchTo(r.workspace, "data"); });
      $("#qf", bg).onsubmit = e => {
        e.preventDefault();
        const picked = [...$("#qfile", bg).files], url = e.target.url.value.trim(), btn = $("#qf button[type=submit]", bg);
        if (!picked.length && !url) return toast("Choose a database file or paste a URL.");
        btn.disabled = true; $("#qs", bg).innerHTML = spinner("Reading the file and checking for personal data…");
        guard(async () => {
          const r = await api("POST", "/api/sqlite", {label: e.target.label.value, ...await dbFileBody(picked, url)});
          bg.remove();
          toast(`Connected ${r.label}: ${plural(r.tables, "table")}, ${plural(Object.values(r.withheld).flat().length, "personal column")} withheld.`);
          S.me = await api("GET", "/api/me"); await switchTo(r.id, "ask");
        }).finally(() => { btn.disabled = false; const s = $("#qs", bg); if (s) s.textContent = ""; });
      };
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

// A file (CSV, Excel, JSON) or a link (file URL, Google Sheet) as a dataset table (F28). Used in the connect dialog
// ("d") and on the Datasets page ("p").
function fileForm(p) {
  return `<form id="${p}ff"><label for="${p}fn">Name</label><input id="${p}fn" name="name" placeholder="Sales by month" required autocomplete="off">
    <label for="${p}ffile">File <span class="faint">(.csv, .xlsx, .json; up to 20 MB)</span></label><input type="file" id="${p}ffile" accept=".csv,.xlsx,.json,text/csv,application/json,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet">
    <label for="${p}fu">Or a public file URL or Google Sheet link</label><input id="${p}fu" name="url" placeholder="https://docs.google.com/spreadsheets/d/…" autocomplete="off" spellcheck="false">
    <fieldset class="well" id="${p}fsheets" hidden><legend class="small">Excel sheets <span class="faint">(each becomes a table of this dataset)</span></legend><div class="cols" id="${p}fsl"></div></fieldset>
    <div class="row"><div class="grow"><label for="${p}fk">Key column <span class="faint">(optional)</span></label><input id="${p}fk" name="key" placeholder="id" autocomplete="off"></div>
      <button type="button" class="small" id="${p}fsr">Choose Excel sheets</button></div>
    <p class="hint">Google Sheets: share as “Anyone with the link”. Links are fetched over HTTPS and can be refreshed later.</p>
    <div class="foot"><button class="primary" type="submit">Import</button><span id="${p}fr" class="row"></span></div></form>`;
}

async function fileB64(file) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

// The sheets of a workbook (a chosen .xlsx file, or an Excel link), as checkboxes: the first one with data is ticked.
async function loadSheets(root, p) {
  const file = $(`#${p}ffile`, root).files[0], url = $(`#${p}fu`, root).value.trim();
  if (!file && !url) return toast("Choose an Excel file or paste a link to one first.");
  const r = await api("POST", "/api/datasets/sheets", file ? {content: await fileB64(file)} : {url});
  const first = r.sheets.findIndex(s => s.importable);
  $(`#${p}fsl`, root).innerHTML = r.sheets.map((s, i) => `<label class="inline small"><input type="checkbox" name="sheets" value="${esc(s.sheet)}" ${s.importable ? "" : "disabled"} ${i === first ? "checked" : ""}>
    ${esc(s.sheet)} <span class="faint num">${s.importable ? plural(s.rows, "row") : "no data"}</span></label>`).join("");
  $(`#${p}fsheets`, root).hidden = false;
}

function mountFileForm(root, p, done) {
  const form = $(`#${p}ff`, root);
  $(`#${p}ffile`, root).onchange = e => { $(`#${p}fsheets`, root).hidden = true;
    if (/\.xlsx$/i.test(e.target.files[0]?.name || "")) guard(() => loadSheets(root, p)); };
  $(`#${p}fsr`, root).onclick = () => guard(() => loadSheets(root, p));
  form.onsubmit = e => {
    e.preventDefault();
    const file = $(`#${p}ffile`, root).files[0], f = Object.fromEntries(new FormData(form)), btn = $("button[type=submit]", form);
    if (!file && !f.url.trim()) return toast("Choose a file or paste a link.");
    btn.disabled = true; $(`#${p}fr`, root).innerHTML = spinner(file ? "Importing…" : "Fetching the link…");
    guard(async () => {
      const sheets = $(`#${p}fsheets`, root).hidden ? [] : $$(`#${p}fsl input:checked`, root).map(x => x.value);
      if (!$(`#${p}fsheets`, root).hidden && !sheets.length) throw new Error("Tick at least one sheet.");
      const common = {name: f.name, key: f.key || null, ...(sheets.length > 1 ? {sheets} : {sheet: sheets[0] || null})};
      const r = file ? await api("POST", "/api/datasets/file", {...common, filename: file.name, content: await fileB64(file)})
                     : await api("POST", "/api/datasets/url", {...common, url: f.url.trim()});
      toast(`Imported ${fmtNum(r.dataset?.rows ?? 0)} rows into ${r.label}${r.sheets ? ` (${plural(r.sheets.length, "sheet")}, a table each)` : r.sheet ? ` (sheet ${r.sheet})` : ""}. It's askable now.`);
      await done(r);
    }).finally(() => { btn.disabled = false; const s = $(`#${p}fr`, root); if (s) s.textContent = ""; });
  };
}

const SYSTEM_KINDS = {mcp: "MCP server", openapi: "REST API", graphql: "GraphQL service"};

function systemForm() {
  return `<h2>Connect a company system</h2>
    <p>Use the tools it already has: an <b>MCP server</b> (Streamable HTTP), a <b>REST API</b> with an OpenAPI 3 spec, or a <b>GraphQL</b> service (each query becomes a tool).</p>
    <form id="sysf"><label for="sl">Name</label><input id="sl" name="label" placeholder="Helpdesk" required autocomplete="off">
    <label for="sk">Type</label><select id="sk" name="kind"><option value="mcp">MCP server</option><option value="openapi">REST API (OpenAPI spec)</option><option value="graphql">GraphQL endpoint</option></select>
    <label for="su" id="sul">MCP endpoint URL</label><input id="su" name="url" placeholder="https://tools.example.com/mcp" required autocomplete="off" spellcheck="false">
    <details id="sgql" hidden><summary>Paste the schema <span class="faint">(only if the service turns off introspection)</span></summary>
      <label for="sschema">Schema: SDL or introspection JSON</label><textarea id="sschema" name="schema" rows="6" spellcheck="false" placeholder="type Query {&#10;  orders(status: String): [Order!]!&#10;}"></textarea>
      <p class="hint">LinkIQ reads the queries from it; calls still go to the endpoint above.</p></details>
    <div id="sbase" hidden><label for="sb">API base URL <span class="faint">(optional, if the spec doesn't say)</span></label><input id="sb" name="base_url" placeholder="https://api.example.com/v1" spellcheck="false"></div>
    <label for="sa">Authentication</label><select id="sa" name="auth_type"><option value="bearer">Bearer token</option><option value="header">API key header</option><option value="basic">Username and password</option><option value="none">None</option></select>
    <div id="sauth"></div>
    <p class="hint">HTTPS only, redirects never followed. Credentials are encrypted at rest. Read-only tools switch on; tools that may change data stay off until an owner reviews them.</p>
    <div class="foot"><button class="primary" type="submit">Connect system</button><button type="button" data-close>Cancel</button><span id="ss" class="row"></span></div></form>`;
}

function mountSystemForm(bg) {
  const authFields = {bearer: `<label for="st">Token</label><input id="st" name="token" type="password" autocomplete="off" required>`,
    header: `<div class="row"><div class="grow"><label for="sh">Header</label><input id="sh" name="header" value="X-API-Key" required></div>
      <div class="grow"><label for="sv">Value</label><input id="sv" name="value" type="password" autocomplete="off" required></div></div>`,
    basic: `<div class="row"><div class="grow"><label for="sn2">Username</label><input id="sn2" name="username" required></div>
      <div class="grow"><label for="sp2">Password</label><input id="sp2" name="password" type="password" autocomplete="off" required></div></div>`, none: ""};
  const sync = () => {
    const kind = $("#sk", bg).value, openapi = kind === "openapi";
    $("#sul", bg).textContent = {openapi: "OpenAPI spec URL (JSON)", graphql: "GraphQL endpoint URL", mcp: "MCP endpoint URL"}[kind];
    $("#su", bg).placeholder = {openapi: "https://api.example.com/openapi.json", graphql: "https://api.example.com/graphql", mcp: "https://tools.example.com/mcp"}[kind];
    $("#sbase", bg).hidden = !openapi;
    $("#sgql", bg).hidden = kind !== "graphql";
    $("#sauth", bg).innerHTML = authFields[$("#sa", bg).value];
  };
  $("#sk", bg).onchange = sync; $("#sa", bg).onchange = sync; sync();
  $("#sysf", bg).onsubmit = e => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target)), btn = $("#sysf button[type=submit]", bg);
    const auth = {type: f.auth_type, token: f.token, header: f.header, value: f.value, username: f.username, password: f.password};
    btn.disabled = true; $("#ss", bg).innerHTML = spinner("Reading the system's tools…");
    guard(async () => {
      const r = await api("POST", "/api/systems", {label: f.label, kind: f.kind, url: f.url, base_url: f.base_url || null, auth,
        schema: f.kind === "graphql" && f.schema?.trim() ? f.schema : null});
      bg.remove();
      toast(`Connected ${r.label}: ${plural(r.tools, "tool")}, ${r.enabled} read-only switched on${r.needs_review ? `, ${r.needs_review} waiting for your review` : ""}.`);
      S.me = await api("GET", "/api/me"); await switchTo(r.id, "data");
    }, err => { if (err.code === "no_introspection") { $("#sgql", bg).open = true; $("#sschema", bg).focus(); } })
      .finally(() => { btn.disabled = false; const s = $("#ss", bg); if (s) s.textContent = ""; });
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
  if (e.key === "/" && S.me && (S.view === "ask" || S.view === "home") && !$(".modal-bg") && document.activeElement?.tagName !== "INPUT" && document.activeElement?.tagName !== "TEXTAREA") { e.preventDefault(); ($("#qi") || $("#home-question"))?.focus(); }
});

// ---------------------------------------------------------------- ask
async function openConv(id) {
  await guard(async () => {
    const c = await api("GET", `/api/conversations/${id}`);
    if (c.workspace !== S.ws) { S.ws = c.workspace; await loadWorkspace(); }
    clearThread(); S.conv = id;
    S.thread = c.turns.map(t => t.card === "sources" ? {...t, sources: t.data?.sources || []} : t.card === "policy" ? {...t, links: [{go: "policies", label: "Open Policies"}]} : t);
    go("ask");
    const map = S.thread.findLast(t => t.card === "map");
    if (map) api("GET", "/api/knowledge/graph").then(g => { map.graph = g; if (S.view === "ask" && S.conv === id) viewAsk(); }).catch(() => {});
  });
}

const PLANNED = {llm: "planned by the small LLM", rules: "planned by rules", memory: "reused a plan that worked", slots: "planned from GLiNER2 slots",
  choice: "your choice", tool: "ran a system tool", glossary: "planned with your glossary", orchestrator: "planned across sources"};
const KINDLINE = {refusal: ["shield-check", "Refused"], clarify: ["info", "LinkIQ needs one detail"], confirm: ["circle-alert", "Check before it runs"],
  error: ["triangle-alert", "The source couldn't answer"], unlock: ["lock", "Not shared yet"], pending: ["shield-check", "Sent to an owner for approval"]};

function traceHtml(trace) {
  return `<div class="trace">${trace.map(t => `<div><b>${esc(t.step)}</b><span>${esc(t.how || "")}${t.result ? ` → ${esc(t.result)}` : ""}${
    t.tables ? ` → ${esc(t.tables.join(", "))}` : ""}${t.filters ? ` → ${esc(t.filters.join("; "))}` : ""}${
    t.understood_as ? ` “${esc(t.understood_as)}”` : ""}${t.table ? esc(t.table) : ""}</span><span class="ms">${t.ms != null ? `${t.ms} ms` : ""}</span></div>`).join("")}</div>`;
}

// F26: an answer from several sources: each step (its source, sub-question, what ran) and how they were combined.
function stepsHtml(t) {
  const how = c => c.op === "convert" ? `converted ${(c.converted || []).join(", ")} from ${c.from} to ${c.to} at ${c.rate}`
    : c.op === "union" ? "stacked the rows" : `${c.op} on ${(c.key || []).join(" = ")}${c.matched?.length ? ` (matched ${c.matched.join("; ")})` : ""}`;
  const all = t.combines || (t.combine ? [t.combine] : []);
  return `<details open><summary>Steps (${t.steps.length} sources, combined in LinkIQ)</summary><ol class="steps">${t.steps.map(s => `
    <li><b>${esc(s.id)} · ${esc(s.label)}</b> <q>${esc(s.question)}</q> <span class="muted small">${plural(s.rows, "row")} · ${esc(s.model || "")} · ${fmtNum(s.ms)} ms</span>
      ${s.sql ? codeBlock(s.sql, {label: "Copy SQL"}) : codeBlock(`${s.call}\n${JSON.stringify(s.tool?.arguments || {}, null, 2)}`, {label: "Copy call"})}</li>`).join("")}
    ${all.map((c, i) => `<li><b>${all.length > 1 ? `combine ${i + 1}` : "combine"}</b> ${esc(how(c))}</li>`).join("")}</ol></details>`;
}

function turnHtml(t, i) {
  let body = "";
  const kind = t.kind;
  if (kind === "pending") return `<div class="q">${esc(t.question)}</div><div class="a"><div class="pending">${spinner()} ${esc(t.message)}</div>${skeleton()}</div>`;
  if (kind === "command") return `<div class="q">${esc(t.question)}</div><div class="a command"><p>${esc(t.message)}</p>
    ${t.sources?.length ? `<div class="chips">${t.sources.map(x => `<button data-cmdsrc="${esc(x.id)}">${icon(x.kind === "system" ? "plug-zap" : x.kind === "dataset" ? "layers" : "database", 13)}${esc(x.label)}</button>`).join("")}</div>` : ""}
    ${t.links?.length ? `<div class="chips">${t.links.map(x => `<button data-cmdgo="${esc(x.go)}">${esc(x.label)}</button>`).join("")}</div>` : ""}
    ${cardHtml(t)}${t.graph ? (S.thread.findLastIndex(x => x.graph) === i ? `<div class="inlinecard">${graphCard(t.graph)}</div>` : `<p class="small muted">The map is shown further down.</p>`) : ""}
    ${t.asks?.length ? `<div class="chips">${t.asks.map(a => `<button data-ask="${esc(a)}">${esc(a)}</button>`).join("")}</div>` : ""}
    <p class="xs faint">${esc(t.foot || "A command, handled in the app · no model call · free")}</p></div>`;
  if (kind === "answer") {
    const asTable = S.style === "table" || (t.rows.length > 1 && t.columns.length > 2);
    const text = t.tool && t.rows.length === 1 && t.columns.length === 1 && typeof t.rows[0][t.columns[0]] === "string" ? t.rows[0][t.columns[0]] : null;
    const sentence = text != null ? `“${t.tool.title}” answered:` : t.tool && t.columns.length > 2
      ? `${plural(t.rows.length, "result")} from “${t.tool.title}”.` : narrate({result: {rows: t.rows}});
    const withheld = Object.entries(t.withheld || {}).flatMap(([tb, cs]) => cs.map(c => `${tb.split(".").pop()}.${c}`));
    body = `${t.routed ? `<div class="understood">${icon("layers", 13)}Answered from <b>${esc(t.routed.label)}</b></div>` : ""}${t.interpreted ? `<div class="understood">${icon("refresh-cw", 13)}Understood as <q>${esc(t.interpreted)}</q></div>` : ""}
      <div class="answer">${redacted(sentence)}${t.capped ? ` <span class="muted small">(first ${t.rows.length} rows)</span>` : ""}</div>
      ${t.definition ? `<div class="understood">${icon("book-open", 13)}With your definition: <b>${esc(t.definition.entry.term)}</b> = ${esc(t.definition.meaning)}
        ${t.definition.saved ? `<span class="pill ok">${t.definition.saved === "saved" ? "saved to the glossary" : "suggested to the owners"}</span>`
          : t.definition.exists && !t.definition.can_save ? "" : `<button class="small" data-define-save="${i}">${t.definition.can_save ? "Save to the glossary" : "Suggest to the owners"}</button>`}</div>` : ""}
      ${text != null ? `<div class="tooltext">${redacted(text)}</div>` : ""}
      ${text == null && (asTable || t.rows.length > 1) ? `<details ${asTable ? "open" : ""}><summary>${plural(t.rows.length, "row")}</summary>${tableHtml(t.columns, t.rows)}</details>` : ""}
      ${text == null ? resultChart(t.columns, t.rows) : ""}
      <div class="evidence">
        ${t.sources.map(s => `<button class="src" data-goto="${esc(s.table)}" title="Open in Sources">${icon(t.tool ? "plug-zap" : "table", 12)}${esc(s.table)}${s.rows != null ? ` · ${fmtNum(s.rows)} rows` : ""}</button>`).join("")}
        <span class="sep"></span><span>${PLANNED[t.planner] || "planned by rules"}</span><span class="sep"></span><span class="num">${fmtNum(t.ms)} ms</span>
        ${typeof t.sie_credits === "number" ? `<span class="sep"></span>${t.sie_credits === 0 ? `<span title="The rules answered: no Superlinked SIE model was called">no model call · free</span>`
          : `<span class="num" title="${t.sie_credits.toFixed(1)} Superlinked SIE credits">Superlinked SIE · $${(t.sie_credits * 0.00001).toFixed(5)}</span>`}` : ""}
        ${t.masked?.length ? `<span class="sep"></span><span class="redact" title="Emails, phone numbers and similar spans inside these columns are masked">${icon("eye-off", 11)}${plural(t.masked.length, "column")} masked</span>` : ""}
        ${withheld.length ? `<span class="sep"></span><span class="redact" title="${esc(withheld.join(", "))}">${icon("eye-off", 11)}${plural(withheld.length, "personal column")} withheld</span>` : ""}
        ${t.flagged?.length ? `<span class="sep"></span><span class="redact" title="${esc(t.flagged.map(f => `${f.column}, row ${f.row + 1}: ${f.why}`).join("\n"))}">${icon("eye-off", 11)}${plural(t.flagged.length, "cell")} never sent to a model</span>` : ""}
      </div>
      ${t.steps ? stepsHtml(t) : t.tool ? `<details><summary>Tool call that ran</summary>${codeBlock(`${t.call}\n${JSON.stringify(t.tool.arguments, null, 2)}`, {label: "Copy call"})}</details>`
        : `<details><summary>SQL that ran (read-only)</summary>${codeBlock(t.sql, {label: "Copy SQL"})}</details>`}
      <details><summary>How LinkIQ answered</summary>${traceHtml(t.trace)}</details>
      <div class="actions">
        ${roleIn(t.workspace) === "owner" && !t.steps && (!t.tool || t.tool.read_only) ? `<button class="small" data-save="${i}">Save as a tool</button>` : ""}
        ${t.tool && S.me?.datasets_enabled && roleIn(t.workspace) === "owner" ? `<button class="small" data-snap="${i}" title="Save these rows as a dataset table: join it with your databases, ask it, export it">Save as dataset</button>` : ""}
        ${t.turn ? `<span class="seg" role="group" aria-label="Export"><button class="small" data-exp="${i}:csv">CSV</button><button class="small" data-exp="${i}:json">JSON</button><button class="small" data-exp="${i}:md">Report</button></span>`
          : `<button class="small" data-csv="${i}">Download CSV</button>`}
        ${t.tool || t.steps ? "" : `<button class="small" data-good="${i}" title="Mark as right: reused for this question and given to the small LLM as an example">${icon(t.helpful ? "circle-check" : "thumbs-up", 14)}${t.helpful ? "Marked helpful" : "Helpful"}</button>
        <button class="small" data-insight="${i}" title="One sentence from the small LLM, shown only if every number in it is in these rows">Takeaway</button>`}
        ${t.turn && !t.steps ? `<button class="small" data-wrong="${i}" title="Say what is wrong: LinkIQ proposes a fix with one small-LLM call on Superlinked SIE, tests it, and an owner applies it">Wrong?</button>` : ""}
      </div>
      ${t.insight ? `<div class="insight">${icon("circle-check", 16)}<span>${esc(t.insight)} <span class="small">· every number checked against the rows</span></span></div>` : ""}`;
  } else if (kind === "confirm") {
    body = `<div class="kindline">${icon(KINDLINE.confirm[0], 15)}${KINDLINE.confirm[1]}</div><div class="answer">${esc(t.message)}</div>
      <form data-cf="${i}" class="well">
        <div class="row"><h4 class="grow">${esc(t.tool.title)}</h4><span class="pill ${t.tool.read_only ? "ok" : "warn"}">${t.tool.read_only ? "read-only" : "not marked read-only"}</span></div>
        ${fieldsHtml(t.tool.input_schema, t.arguments, `c${i}`)}
        <div class="actions"><button class="primary" type="submit">${t.tool.read_only ? "Run" : "Confirm and run"}</button></div></form>
      ${t.alternatives?.length > 1 ? `<p class="small muted">Other tools: ${t.alternatives.slice(1).map(a => `<button class="link" data-alt="${i}:${esc(a.name)}">${esc(a.title)}</button>`).join(" · ")}</p>` : ""}
      ${t.trace?.length ? `<details><summary>How LinkIQ decided</summary>${traceHtml(t.trace)}</details>` : ""}`;
  } else {
    const kl = t.retry ? ["triangle-alert", "LinkIQ couldn't get an answer"] : KINDLINE[kind] || KINDLINE.clarify;
    body = `<div class="kindline">${icon(kl[0], 15)}${kl[1]}</div>
      ${t.interpreted ? `<div class="understood">${icon("refresh-cw", 13)}Understood as <q>${esc(t.interpreted)}</q></div>` : ""}<div class="answer">${esc(t.message)}</div>
      ${t.define ? `<form class="well" data-define="${i}"><div class="row">
        <b>${esc(t.define.word)}</b> =
        <label class="sr-only" for="dc${i}">Column</label><select id="dc${i}" name="col">${t.define.columns.map(c => `<option>${esc(c)}</option>`).join("")}</select>
        <label class="sr-only" for="do${i}">Comparison</label><select id="do${i}" name="op">${[">", ">=", "<", "<=", "=", "!="].map(o => `<option>${o}</option>`).join("")}</select>
        <label class="sr-only" for="dv${i}">Value</label><input id="dv${i}" name="val" required placeholder="value" size="8">
        <button class="primary small" type="submit">Answer with this</button></div>
        <p class="hint">Or reply in your own words, like “${esc(t.define.word)} = ${esc(t.define.columns[0] || "column")} &gt; 100”.</p></form>` : ""}
      ${t.retry ? `<div class="actions"><button class="small" data-retry="${i}">Try again</button></div>` : ""}
      ${kind === "unlock" ? (t.can_unlock ? `<div class="actions"><button class="primary" data-unlock="${esc(t.table)}">Share ${esc(t.table)} and ask again</button></div>` : `<p class="small muted">Ask an owner of this workspace to share it.</p>`) : ""}
      ${t.sources?.length && !t.sources[0].table ? `<div class="chips">${t.sources.map(s => `<button data-src="${i}:${esc(s.workspace)}">${icon(s.kind === "system" ? "plug-zap" : "database", 13)}${esc(s.label)}</button>`).join("")}</div>` : ""}
      ${t.choices?.length ? `<div class="chips">${t.choices.map((c, k) => typeof c === "string"
        ? `<button data-ask="${esc(c)}">${esc(c)}</button>` : `<button data-choice="${i}:${k}">${esc(c.label)}</button>`).join("")}</div>` : ""}
      ${t.trace?.length ? `<details><summary>How LinkIQ decided</summary>${traceHtml(t.trace)}</details>` : ""}`;
  }
  const budget = t.budget ? `<div class="understood" role="status">${icon("timer", 13)}${esc(t.budget[0].toUpperCase() + t.budget.slice(1))}: rules, plan memory and asking back only, until midnight UTC</div>` : "";
  return `<div class="q">${esc(t.question)}</div><div class="a ${kind}">${budget}${body}</div>`;
}

function fillSuggestions() {
  const panel = $("#ask-suggestions");
  if (!panel) return;
  const examples = S.suggestions.length ? S.suggestions : ["What can I ask?", "Show my sources"];
  const checked = S.checked || new Set();
  panel.innerHTML = examples.map(s => checked.has(s)
    ? `<button type="button" class="checked" data-ask="${esc(s)}" title="Checked against your data by the self-test">${icon("check", 13)}${esc(s)}</button>`
    : `<button type="button" data-ask="${esc(s)}">${esc(s)}</button>`).join("");
  $$("[data-ask]",panel).forEach(b=>b.onclick=()=>ask(b.dataset.ask));
}

function viewAsk() {
  const prev = S.askPrev || ($(".thread") ? threadState() : null); S.askPrev = null;
  const w = S.wsInfo, empty = !S.thread.length, system = w?.kind === "system";
  const focusComposer = S.askFocus || empty;
  S.askFocus = false;
  const withheld = w ? w.tables.reduce((n, t) => n + t.columns.filter(c => c.withheld).length, 0) : 0;
  const example = system ? (w.tools.find(x => x.enabled)?.title || "what can you answer").replace(/\.$/, "").toLowerCase() : (w.tables?.[0]?.table ? `how many ${w.tables[0].table.split(".").pop().replace(/_/g, " ")}` : "how many rows");
  $("#view").innerHTML = `<div class="askwrap${empty?" awaiting":""}">
    ${S.conv ? `<div class="threadbar"><button class="small ghost" id="sum">Summarize</button><button class="small ghost" id="pin">Pin</button>
      <button class="small ghost" id="ren">Rename</button><button class="small ghost" id="cexp">Export</button><button class="small ghost danger" id="del">Delete</button>
      <div class="seg" role="group" aria-label="Answer style"><button data-style="text" class="${S.style === "text" ? "on" : ""}">Text</button><button data-style="table" class="${S.style === "table" ? "on" : ""}">Tables</button></div></div>` : ""}
    ${empty ? `<div class="welcome-ask">
      <div class="desk-art" aria-hidden="true">${contours()}</div>
      <h1 tabindex="-1">Ask about <em>${esc(everywhere() ? "all sources" : w?.label || "your data")}.</em></h1>
      <p>${everywhere() ? "LinkIQ will choose from your connected sources and show which one it used." : system ? `Ask about ${plural(w.tools.filter(x=>x.enabled).length,"enabled tool")}. You’ll see a form if more details are needed.`
        : `Explore ${plural(w?.tables.length || 0,"shared table")} in plain English. See the SQL behind each answer.${withheld ? " LinkIQ withholds " + plural(withheld,"personal column") + "." : ""}`}</p>
    </div>` : ""}
    ${empty ? "" : `<h1 class="sr-only" tabindex="-1">${esc(S.convs.find(c => c.id === S.conv)?.title || `Ask ${w?.label || ""}`)}</h1>`}
    <div class="thread" aria-busy="${S.busy}">${S.thread.map(turnHtml).join("")}</div>
    <p class="sr-only" role="status" aria-live="polite">${esc(S.announce)}</p>
    <div class="composer"><form id="askf" aria-busy="${S.busy}"><label class="sr-only" for="qi">Question</label>
      <input id="qi" placeholder="${S.thread.length && !system ? "Ask a follow-up…" : `e.g. ${esc(example)}`}" autocomplete="off" maxlength="500" value="${esc(S.prefill)}">
      <button class="primary" type="submit" ${S.busy ? "disabled" : ""}>${S.busy ? `${spinner()}<span class="sr-only">Asking</span>` : `${icon("send", 15)}Ask`}</button></form>
      <p class="xs faint composer-note">${(S.me?.workspaces.length || 0) > 1 ? `<label class="inline"><input type="checkbox" id="every" ${everywhere() ? "checked" : ""}> Ask every source (${S.me.workspaces.length})</label> ` : ""}${system ? "Tools that may change data always ask you to confirm." : "Read-only. The model never writes SQL."} Press <span class="kbd">/</span> to type.</p></div>
    ${empty ? '<div id="ask-suggestions" aria-label="Suggested questions"></div>' : ""}
  </div>`;
  mountWaves();
  fillSuggestions();
  S.prefill = "";
  $("#askf").onsubmit = e => { e.preventDefault(); const q = $("#qi").value.trim(); if (q) ask(q); };
  $$(".thread [data-ask]").forEach(b => b.onclick = () => ask(b.dataset.ask));
  $$("[data-retry]").forEach(b => b.onclick = () => { if (S.busy) return; const t = S.thread[+b.dataset.retry]; S.thread.splice(+b.dataset.retry, 1); ask(t.question, t.retry.choice, t.retry.source); });
  $$("[data-cmdgo]").forEach(b => b.onclick = () => go(b.dataset.cmdgo));
  const map = S.thread.findLast(x => x.graph); if (map) wireGraph(map.graph);
  $$("[data-cmdsrc]").forEach(b => b.onclick = () => switchTo(b.dataset.cmdsrc, "ask"));
  $("#every")?.addEventListener("change", e => { localStorage.setItem("linkiq:everywhere", e.target.checked ? "1" : "0"); clearThread(); viewAsk(); });
  $$("[data-src]").forEach(b => b.onclick = () => { const [ti, ws] = [+b.dataset.src.split(":")[0], b.dataset.src.split(":").slice(1).join(":")]; ask(S.thread[ti].question, null, ws); });
  $$("[data-save]").forEach(b => b.onclick = () => saveTool(S.thread[+b.dataset.save]));
  $$("[data-csv]").forEach(b => b.onclick = () => downloadRows(S.thread[+b.dataset.csv]));
  $$("[data-exp]").forEach(b => b.onclick = () => { const [ti, fmt] = b.dataset.exp.split(":"); download(`/api/turns/${S.thread[+ti].turn}/export?format=${fmt}`); });
  $$("[data-snap]").forEach(b => b.onclick = () => snapshot(S.thread[+b.dataset.snap]));
  $("#cexp")?.addEventListener("click", () => download(`/api/conversations/${S.conv}/export?format=md`));
  $$("[data-goto]").forEach(b => b.onclick = () => { S.focusTable = b.dataset.goto; go("data"); });
  $$("[data-define]").forEach(f => f.onsubmit = e => { e.preventDefault();  // F27: answer a "what counts as ...?" question
    const t = S.thread[+f.dataset.define], d = new FormData(f);
    ask(`${t.define.word} = ${d.get("col")} ${d.get("op")} ${String(d.get("val")).trim()}`);
  });
  $$("[data-define-save]").forEach(b => b.onclick = () => guard(async () => {
    const t = S.thread[+b.dataset.defineSave];
    const r = await api("POST", `/api/workspaces/${t.workspace || S.ws}/glossary/suggestions`, {entry: t.definition.entry});
    t.definition.saved = r.status;
    toast(r.status === "saved" ? `Saved “${r.term}” to the glossary.` : `Suggested “${r.term}” to the owners.`); viewAsk();
  }));
  $$("[data-choice]").forEach(b => b.onclick = () => { const [ti, k] = b.dataset.choice.split(":").map(Number); const t = S.thread[ti]; ask(t.question, t.choices[k].plan); });
  $$("[data-good]").forEach(b => b.onclick = () => guard(async () => {
    const t = S.thread[+b.dataset.good];
    await api("POST", `/api/workspaces/${t.workspace || S.ws}/feedback`, {question: t.interpreted || t.question, plan: t.plan, helpful: true});
    t.helpful = true; toast("Thanks. LinkIQ will reuse this plan and learn from it."); viewAsk();
  }));
  $$("[data-wrong]").forEach(b => b.onclick = () => reportWrong(S.thread[+b.dataset.wrong]));
  $$("[data-insight]").forEach(b => b.onclick = () => guard(async () => {
    const t = S.thread[+b.dataset.insight]; b.disabled = true; b.innerHTML = spinner("Checking numbers");
    const r = await api("POST", `/api/workspaces/${t.workspace || S.ws}/insight`, {question: t.interpreted || t.question, plan: t.plan});
    if (r.verified) t.insight = r.text; else toast(r.dropped ? `No takeaway: ${r.dropped}` : "No takeaway this time.");
    if (r.guard?.note) toast(r.guard.note);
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
      .finally(() => { if (btn.isConnected) { btn.disabled = false; btn.innerHTML = "Run"; } });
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
  $("#del")?.addEventListener("click", async () => { if (await confirmDialog({title: "Delete this conversation?", body: "Its questions and answers are deleted. This can't be undone.", action: "Delete conversation", danger: true})) guard(async () => { await api("DELETE", `/api/conversations/${S.conv}`); clearThread(); await loadWorkspace(); render(); }); });
  if (prev) $$(".thread details").forEach((d, i) => { if (i < prev.open.length) d.open = prev.open[i]; });
  if (!empty && (focusComposer || prev?.atEnd)) {
    // Follow the newest turn: a long answer is shown from its question, a short one with the composer.
    const q = $$(".thread .q").at(-1), a = $$(".thread .a").at(-1);
    if (a && a.offsetHeight + 200 > innerHeight) q.scrollIntoView({block: "start"}); else window.scrollTo(0, document.documentElement.scrollHeight);
  } else if (prev) window.scrollTo(0, prev.y);
  if (focusComposer && (!empty || !matchMedia("(pointer: coarse)").matches)) $("#qi").focus({preventScroll:true});
}

const roleIn = ws => S.me?.workspaces.find(w => w.id === (ws || S.ws))?.role;
const download = (url) => { const a = document.createElement("a"); a.href = url; a.click(); };

const everywhere = () => (S.me?.workspaces.length || 0) > 1 && localStorage.getItem("linkiq:everywhere") === "1";

async function ask(question, choice, source) {
  if (S.busy) return;
  if (!choice && !source && await command(question)) return;
  const req = ++S.askSeq, version = S.threadVersion, target = S.thread;
  const ws = S.ws, conv = S.conv, every = everywhere() && !choice;
  const pending = {question, kind: "pending", message: every ? "Finding the right source with Superlinked SIE, then answering…"
    : S.wsInfo?.kind === "system" ? "Choosing a tool and checking its inputs…" : "Reading your question, planning, running read-only…"};
  S.busy = true; S.askFocus = true; S.announce = "LinkIQ is working on your question."; target.push(pending); viewAsk();
  try {
    const r = every ? await api("POST", "/api/ask", {question, conversation: conv, workspace: source || null})
      : await api("POST", `/api/workspaces/${ws}/ask`, {question, conversation: conv, choice: choice || null});
    const i = target.indexOf(pending); if (i >= 0) target[i] = r;
    if (S.threadVersion === version) {
      S.announce = "Answer ready.";
      if (!conv) S.conv = r.conversation || S.conv;
      if (!conv && !every) api("GET", `/api/conversations?ws=${ws}`).then(convs => { if (S.ws === ws) S.convs = convs; }).catch(() => {});
    }
  } catch (e) {
    const i = target.indexOf(pending); if (i >= 0) target[i] = {question, kind: "error", message: e.message, retry: {choice, source}};
    if (S.threadVersion === version) S.announce = "LinkIQ couldn't answer.";
  } finally {
    if (S.askSeq === req) { S.busy = false; if (S.threadVersion === version && S.view === "ask") render(); }
  }
}

// F32: everything reachable from the chat. Plain commands are handled here with no model call; anything else is a
// data question and goes to the planner unchanged (web/commands.js never guesses).
const PAGES = NAV.flatMap(([, items]) => items.map(([k, l]) => [k, l]));
const EXAMPLES = ["show the source map", "policy: how much compensation do I get for a delayed flight?", "show costs", "show results", "list my saved tools", "what sources do I have", "ask every source", "new conversation"];
// Pages whose heart fits in a chat answer: asking for them shows it in the thread instead of leaving the chat.
const policyCites = r => (r.citations || []).map((c, i) => `<details><summary>[${i + 1}] <b>${esc(c.title)}</b> <span class="muted small">· ${esc(c.label)}</span></summary><p class="small">${esc(c.text)}</p></details>`).join("");
// A card's body from its stored data, always escaped: the same drawing live and when a conversation is reopened.
function cardHtml(t) {
  const d = t.data || {};
  if (t.card === "policy") return policyCites(d);
  if (t.card === "costs") return `<div class="tablewrap"><table><thead><tr><th>Feature</th><th class="num">Calls</th><th class="num">Per call</th><th class="num">Total</th></tr></thead><tbody>${(d.rows || []).map(([f, n, per, usd]) =>
    `<tr><td>${esc(f)}</td><td class="num">${fmtNum(n)}</td><td class="num">$${per.toFixed(5)}</td><td class="num">$${usd.toFixed(4)}</td></tr>`).join("")}</tbody></table></div>`;
  if (t.card === "summary") return `<ol class="steps">${(d.points || []).map(p => `<li><b>${esc(p.question)}</b><br><span class="muted">${redacted(p.found)}</span></li>`).join("")}</ol>`;
  if (t.card === "map") return t.graph ? "" : `<p class="small muted">${spinner()} Drawing the map…</p>`;
  return "";
}
// Keep a card in the conversation (starts one if needed), so the whole story replays from Conversations.
async function keepCard(t) {
  if (!t.card || !S.ws) return;
  const r = await api("POST", "/api/conversations/cards", {workspace: S.ws, conversation: S.conv, question: t.question, card: t.card, message: t.message,
    data: t.card === "sources" ? {sources: t.sources} : t.data || {}}).catch(() => null);
  if (r) { S.conv = r.conversation; api("GET", `/api/conversations?ws=${S.ws}`).then(c => { S.convs = c; }).catch(() => {}); }
}
const INLINE = {
  knowledge: async () => { const g = await api("GET", "/api/knowledge/graph");
    return {message: `${plural(g.nodes.length, "source")}, ${plural(g.links.length, "link")} between them. Select a source to see what it offers.`, graph: g, card: "map"}; },
  models: async () => { const c = await api("GET", "/api/costs"), top = Object.entries(c.by_feature || {}).sort((a, b) => b[1].usd - a[1].usd).slice(0, 6);
    return {message: `Superlinked SIE (${c.mode === "cloud" ? "SIE Cloud" : "local"}): ${fmtNum(c.calls)} model calls so far, $${(c.usd || 0).toFixed(4)} in all.`,
      card: "costs", data: {rows: top.map(([f, v]) => [f, v.calls, v.usd_per_call, v.usd])}}; },
  policies: async () => ({message: "Ask a policy question right here: start it with “policy:”, for example the ones below.", asks: ["policy: when can I cancel a flexible stay for free?", "policy: how much compensation do I get for a delayed flight?"]}),
};
async function command(question) {
  const w = S.wsInfo, tables = w ? [...(w.tables || []).flatMap(t => [t.table, ...(t.columns || []).map(c => c.name)]), ...(w.tools || []).map(t => t.name)] : [];
  const tools = /^\s*(please\s+)?(run|rerun|execute)\b/i.test(question) && S.ws ? await api("GET", `/api/workspaces/${S.ws}/tools`).catch(() => null) : null;
  const cmd = parseCommand(question, {pages: PAGES, sources: S.me.workspaces.map(x => ({id: x.id, label: x.label})), tools, tables});
  if (!cmd) return false;
  const say = (message, extra = {}) => { S.thread.push({question, kind: "command", message, ...extra}); };
  const pageChips = PAGES.map(([k, l]) => ({go: k, label: l}));
  if (cmd.do === "go" && INLINE[cmd.view]) {  // shown right here in the chat, with a link to the full page
    const pending = {question, kind: "pending", message: "Getting it…"}; S.thread.push(pending); go("ask");
    try { const t = {question, kind: "command", ...(await INLINE[cmd.view]()), links: [{go: cmd.view, label: `Open ${TITLES[cmd.view]}`}]};
      S.thread[S.thread.indexOf(pending)] = t; await keepCard(t); }
    catch (e) { S.thread[S.thread.indexOf(pending)] = {question, kind: "error", message: e.message}; }
    S.askFocus = true; if (S.view === "ask") viewAsk(); return true;
  }
  if (cmd.do === "policy") {
    const pending = {question, kind: "pending", message: "Reading the policies you can access…"}; S.busy = true; S.thread.push(pending); go("ask");
    try { const r = await api("POST", "/api/policies/ask", {question: cmd.question});
      const t = {question, kind: "command", message: r.answer || r.message || "No checked answer; the closest passages are below.", card: "policy",
        data: {citations: r.citations || []}, links: [{go: "policies", label: "Open Policies"}], foot: "Policies · answered from documents you can read, every citation checked"};
      S.thread[S.thread.indexOf(pending)] = t; await keepCard(t); }
    catch (e) { S.thread[S.thread.indexOf(pending)] = {question, kind: "error", message: e.message}; }
    finally { S.busy = false; S.askFocus = true; if (S.view === "ask") viewAsk(); }
    return true;
  }
  if (cmd.do === "summary") {
    if (!S.conv) { say("Ask a few questions first; then LinkIQ can sum up the conversation."); viewAsk(); return true; }
    const sm = await api("GET", `/api/conversations/${S.conv}/summary`);
    const t = {question, kind: "command", card: "summary", data: {points: sm.points}, foot: "Built from the stored answers, so every number is one LinkIQ returned · no model call",
      message: `${plural(sm.questions, "question")} so far${sm.tables.length ? `, from ${sm.tables.map(x => x.split(".").pop()).join(", ")}` : ""}:`};
    S.thread.push(t); await keepCard(t); S.askFocus = true; viewAsk(); return true;
  }
  if (cmd.do === "go") { say(`Opened ${TITLES[cmd.view]}.`, {links: [{go: cmd.view, label: TITLES[cmd.view]}]}); go(cmd.view); return true; }
  if (cmd.do === "source") { await switchTo(cmd.id, cmd.view || "ask"); toast(`Switched to ${cmd.label}.`); return true; }
  if (cmd.do === "new") { clearThread(); render(); toast("New conversation."); return true; }
  if (cmd.do === "every") { localStorage.setItem("linkiq:everywhere", cmd.on ? "1" : "0"); clearThread();
    say(cmd.on ? `Asking every source (${S.me.workspaces.length}) from now on. LinkIQ picks the right one for each question, or asks which.` : `Asking only ${w?.label || "this source"} from now on.`); viewAsk(); return true; }
  if (cmd.do === "help") { say("Ask a question about your data, or tell LinkIQ where to go. Everything in the menu is one message away:", {links: pageChips, asks: EXAMPLES}); viewAsk(); return true; }
  if (cmd.do === "list") {
    if (cmd.what === "pages") say("Every page:", {links: pageChips});
    else if (cmd.what === "conversations") { go("convs"); return true; }
    else if (cmd.what === "sources" || cmd.what === "datasets") {
      const list = S.me.workspaces.filter(x => cmd.what === "sources" || x.kind === "dataset");
      say(list.length ? `${plural(list.length, cmd.what === "datasets" ? "dataset" : "source")} you can open. Pick one to ask it:` : "None yet.", {sources: list.map(x => ({id: x.id, label: x.label, kind: x.kind})), card: "sources"});
      await keepCard(S.thread.at(-1));
    } else {
      const saved = S.ws ? await api("GET", `/api/workspaces/${S.ws}/tools`).catch(() => []) : [];
      say(saved.length ? `${plural(saved.length, "saved tool")} on ${w?.label || "this source"}. Pick one to run it:` : `No saved tools on ${w?.label || "this source"} yet. Answer a question, then press “Save as a tool”.`,
        {asks: saved.map(t => `run ${t.name}`), links: [{go: "tools", label: "Tools page"}]});
    }
    viewAsk(); return true;
  }
  if (cmd.do === "run") {
    const pending = {question, kind: "pending", message: `Running the saved tool “${cmd.name}”, read-only…`};
    S.busy = true; S.thread.push(pending); viewAsk();
    try {
      const r = await api("POST", `/api/workspaces/${S.ws}/tools/${cmd.slug}/run`);
      S.thread[S.thread.indexOf(pending)] = {sources: [], trace: [], ...r, question, kind: "answer", planner: "saved tool", message: r.message || `Ran “${cmd.name}”: ${plural(r.rows?.length || 0, "row")}.`};
    } catch (e) { S.thread[S.thread.indexOf(pending)] = {question, kind: "error", message: e.message}; }
    finally { S.busy = false; if (S.view === "ask") render(); }
    return true;
  }
  return false;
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
      bg.remove(); toast(`Saved “${r.name}”. It's on the Tools page and available over MCP.`); }); });
}

const FIX_KINDS = [["", "Choose one (optional)"], ["tool", "Wrong tool or endpoint"], ["input", "An input had the wrong value"],
  ["filter", "A filter is missing or wrong"], ["measure", "Wrong number or measure"], ["field", "Wrong fields came back"], ["other", "Something else"]];

/** F29: "this is wrong, because ..." -> a proposed fix, its tests and the result before and after; owners apply it. */
function reportWrong(t) {
  const owner = roleIn(t.workspace) === "owner";
  modal(`<h2>What's wrong with this answer?</h2>
    <p>Tell LinkIQ what's off. It proposes a fix with one small-LLM call on Superlinked SIE, then tests it: the fix must use only
      values from the question or your words, must change the result, and must keep passing the ${t.tool ? "calls recorded when this system was connected" : "checks this source already passes"}.
      ${owner ? "You can apply a fix that passes." : "An owner of this source decides whether to apply it."} Nothing changes until then.</p>
    <form id="wf"><label for="wk">Kind of mistake</label><select id="wk" name="category">${FIX_KINDS.map(([k, l]) => `<option value="${k}">${l}</option>`).join("")}</select>
      <label for="wr">Why is it wrong?</label><textarea id="wr" name="reason" rows="3" maxlength="500" required placeholder="${t.tool ? "e.g. it should convert from USD, not from EUR" : "e.g. revenue should only count 2013, not every year"}"></textarea>
      <label for="we">The value you expected <span class="faint">(optional: a number or a word that should appear)</span></label><input id="we" name="expected" autocomplete="off">
      <div class="foot"><button class="primary" type="submit">Propose a fix</button><button type="button" data-close>Cancel</button></div></form>
    <div id="wout" aria-live="polite"></div>`,
    (bg, close) => $("#wf", bg).onsubmit = e => { e.preventDefault(); guard(async () => {
      const f = Object.fromEntries(new FormData(e.target)), btn = $("button.primary", e.target);
      btn.disabled = true; btn.innerHTML = spinner("Proposing and testing");
      try {
        const c = await api("POST", `/api/turns/${t.turn}/wrong`, {reason: f.reason, expected: f.expected || null, category: f.category || null});
        $("#wout", bg).innerHTML = correctionHtml(c); wireCorrection(bg, c, close);
      } finally { btn.disabled = false; btn.innerHTML = "Propose again"; }
    }); }, "wide");
}

const FIX_STATUS = {proposed: ["ok", "passed every test"], failed: ["bad", "didn't pass"], active: ["ok", "in use"],
  superseded: ["", "replaced by a newer version"], rejected: ["", "rejected"], rolled_back: ["warn", "rolled back"]};

function correctionHtml(c) {
  const p = c.proposal, st = FIX_STATUS[c.status] || ["", c.status];
  const change = !p ? "No fix was proposed." : p.plan ? "A corrected plan."
    : `${esc(p.tool)} with ${esc(JSON.stringify(p.arguments))}${Object.keys(p.defaults || {}).length ? `; used by default from now on: ${esc(JSON.stringify(p.defaults))}` : ""}${p.columns?.length ? `; keeps ${p.columns.map(esc).join(", ")}` : ""}`;
  const table = (r, label) => r?.columns?.length ? `<div><h4>${label}</h4>${tableHtml(r.columns, (r.rows || []).slice(0, 6))}</div>` : "";
  return `<div class="well">
    <div class="row"><h4 class="grow">${esc(c.reason)}${c.version ? ` · version ${c.version}` : ""}</h4><span class="pill ${st[0]}">${st[1]}</span></div>
    <p>${change}${p?.note ? ` <span class="muted">(${esc(p.note)})</span>` : ""}</p>
    ${p?.after?.sql ? codeBlock(p.after.sql, {label: "Copy SQL"}) : ""}
    <ul class="checks">${(c.tests || []).map(x => `<li class="${x.ok ? "ok" : "bad"}">${icon(x.ok ? "circle-check" : "x", 14)} ${esc(x.test)}${x.detail != null ? ` <span class="faint">(${esc(Array.isArray(x.detail) ? x.detail.join(", ") : x.detail)})</span>` : ""}</li>`).join("")}</ul>
    ${p?.after ? `<div class="grid2">${table(c.before, "Before")}${table(p.after, "After")}</div>` : ""}
    <div class="actions">${c.can_apply ? `<button class="primary small" data-fix="apply">Apply as the new version</button><button class="small" data-fix="reject">Reject</button>` : ""}
      ${c.status === "active" && roleIn(c.ws) === "owner" ? `<button class="small" data-fix="rollback">Roll back</button>` : ""}
      ${c.status === "proposed" && !c.can_apply ? `<span class="small muted">Sent to the owners of this source.</span>` : ""}
      ${c.status === "failed" ? `<span class="small muted">Nothing changed. Say more precisely what's wrong, or give the value you expected.</span>` : ""}</div></div>`;
}

function wireCorrection(root, c, done) {
  $$("[data-fix]", root).forEach(b => b.onclick = () => guard(async () => {
    const r = await api("POST", `/api/corrections/${c.id}/${b.dataset.fix}`);
    toast({apply: `Applied as version ${r.version}. The tool and its MCP tool use it from now on.`, reject: "Rejected. Nothing changed.",
      rollback: "Rolled back to the previous version."}[b.dataset.fix]);
    done?.(r);
  }));
}

function snapshot(t) {
  modal(`<h2>Save as a dataset</h2><p>LinkIQ runs <b>${esc(t.tool.title)}</b> again with the same inputs and saves the rows as a table. You can then join it with your databases, ask it questions, export it and use it from Claude or Cursor. Personal data stays withheld or masked. Take a new snapshot to refresh it.</p>
    <form id="snf"><label for="snn">Dataset name</label><input id="snn" value="${esc(t.tool.title.replace(/[^A-Za-z0-9 -]/g, "").slice(0, 32))} snapshot" required maxlength="40">
    <div class="foot"><button class="primary" type="submit">Save dataset</button><button type="button" data-close>Cancel</button></div></form>`,
    bg => $("#snf", bg).onsubmit = e => { e.preventDefault(); guard(async () => {
      const r = await api("POST", `/api/workspaces/${t.workspace}/system/snapshot`, {name: $("#snn", bg).value, tool: t.tool.name, arguments: t.tool.arguments || {}});
      bg.remove(); S.me = await api("GET", "/api/me"); render(); toast(`Saved ${r.source.rows} rows as “${r.label}”. It's on the Sources tab.`); }); });
}

function summarize() {
  guard(async () => {
    const s = await api("GET", `/api/conversations/${S.conv}/summary`);
    modal(`<h2>${esc(s.title)}</h2><p>${plural(s.questions, "question")} · built from the stored answers, so every number is one LinkIQ actually returned.</p>
      <ol class="steps">${s.points.map(p => `<li><b>${esc(p.question)}</b><br><span class="muted">${redacted(p.found)}</span></li>`).join("")}</ol>
      ${s.tables.length ? `<p class="small muted">Tables used: ${s.tables.map(esc).join(", ")}</p>` : ""}
      <div class="foot"><button id="cp">Copy as text</button><button data-close>Close</button></div>`,
      bg => $("#cp", bg).onclick = () => copy(`${s.title}\n` + s.points.map(p => `- ${p.question}: ${p.found}`).join("\n")));
  });
}

// ---------------------------------------------------------------- conversations
async function viewConversations() {
  const intro = "Every conversation in this workspace, newest first. Open one to carry on where you left off.";
  loading("Conversations", intro);
  const fresh = ticket(), sp = currentSpace();
  const list = await guard(() => api("GET", "/api/conversations"));
  if (!list) { if (fresh()) loadError("Conversations", "Your conversations couldn't be read.", viewConversations); return; }
  if (!fresh()) return;
  const byId = Object.fromEntries(sp.sources.map(w => [w.id, w]));
  const convs = list.filter(c => byId[c.workspace]);
  const st = {q: "", src: S.convSrc && byId[S.convSrc] ? S.convSrc : "", page: 0, size: 10};
  $("#view").innerHTML = `${head("Conversations", intro, `<button class="primary" id="cvnew">New conversation</button>`)}
    <div class="card flush convpage">
      <div class="cardhead row filterbar">
        <label class="sr-only" for="cvq">Filter conversations</label><input id="cvq" type="text" role="searchbox" class="grow" placeholder="Filter by title" autocomplete="off">
        <label class="sr-only" for="cvs">Source</label><select id="cvs" class="auto"><option value="">All sources</option>${sp.sources.map(w => `<option value="${w.id}" ${w.id === st.src ? "selected" : ""}>${esc(w.label)}</option>`).join("")}</select>
        <span class="small muted num" id="cvc" aria-live="polite"></span></div>
      <div id="cvlist"></div><div id="cvpager"></div></div>`;
  const draw = () => {
    const q = st.q.toLowerCase();
    const shown = convs.filter(c => (!st.src || c.workspace === st.src) && (!q || c.title.toLowerCase().includes(q)))
      .sort((a, b) => (b.pinned - a.pinned) || b.updated - a.updated);
    const pages = Math.max(1, Math.ceil(shown.length / st.size)); st.page = Math.min(st.page, pages - 1);
    const from = st.page * st.size, slice = shown.slice(from, from + st.size);
    $("#cvc").textContent = shown.length === convs.length ? plural(convs.length, "conversation") : `${fmtNum(shown.length)} of ${plural(convs.length, "conversation")}`;
    const groups = [];
    for (const c of slice) { const g = c.pinned ? "Pinned" : dayBucket(c.updated); if (groups.at(-1)?.[0] !== g) groups.push([g, []]); groups.at(-1)[1].push(c); }
    $("#cvlist").innerHTML = groups.length ? groups.map(([g, cs]) => `<section class="convsection" aria-label="${esc(g)}"><h2 class="convbucket">${esc(g)}</h2><ul class="convlist">${cs.map(c => {
      const w = byId[c.workspace], kk = KIND[w.kind] || KIND.database;
      return `<li class="convrow"><button class="convopen" data-cvopen="${c.id}">
        <span class="convtitle">${c.pinned ? icon("pin", 13) : ""}${esc(c.title)}</span>
        <span class="convmeta"><span class="kind">${icon(kk[0], 13)}${esc(w.label)}</span><span>${plural(c.turns, "question")}</span>${when(c.updated)}</span></button>
        <span class="convact"><button class="small ghost icon-only" data-cvpin="${c.id}" aria-label="${c.pinned ? "Unpin" : "Pin"} ${esc(c.title)}" title="${c.pinned ? "Unpin" : "Pin"}">${icon(c.pinned ? "pin-off" : "pin", 14)}</button>
        <button class="small ghost icon-only" data-cvren="${c.id}" aria-label="Rename ${esc(c.title)}" title="Rename">${icon("pencil", 14)}</button>
        <button class="small ghost icon-only danger" data-cvdel="${c.id}" aria-label="Delete ${esc(c.title)}" title="Delete">${icon("trash-2", 14)}</button></span></li>`;
    }).join("")}</ul></section>`).join("")
      : `<div class="empty"><h2>${convs.length ? "Nothing matches" : "No conversations yet"}</h2><p class="muted">${convs.length ? "Clear the filter or pick another source." : "Ask a question and it appears here, with its answers and the evidence behind them."}</p></div>`;
    $("#cvpager").innerHTML = pagerHtml({total: shown.length, page: st.page, size: st.size, unit: "conversations", sizes: [10, 25, 50]});
    st.total = shown.length;
  };
  draw();
  $("#cvq").oninput = e => { st.q = e.target.value.trim(); st.page = 0; draw(); };
  $("#cvs").onchange = e => { st.src = e.target.value; S.convSrc = st.src; st.page = 0; draw(); };
  $("#cvnew").onclick = () => { clearThread(); if (st.src && st.src !== S.ws) guard(() => switchTo(st.src, "ask")); else go("ask"); };
  const find = id => convs.find(c => c.id === id);
  $("#view").onclick = async e => {
    const t = e.target.closest("[data-cvopen],[data-cvpin],[data-cvren],[data-cvdel],#cvpager [data-page]"); if (!t) return;
    if (t.dataset.page) { st.page = turnPage(t.dataset.page, st.page, st.total, st.size); draw(); ($(`#cvpager [data-page="${t.dataset.page}"]:not([disabled])`) || $("#cvpager [data-page]:not([disabled])"))?.focus({preventScroll: true}); return; }
    if (t.dataset.cvopen) return openConv(t.dataset.cvopen);
    const c = find(t.dataset.cvpin || t.dataset.cvren || t.dataset.cvdel);
    if (t.dataset.cvpin) return guard(async () => { await api("PATCH", `/api/conversations/${c.id}`, {pinned: !c.pinned}); c.pinned = c.pinned ? 0 : 1; draw(); refreshConvs(); });
    if (t.dataset.cvren) {
      const title = await promptDialog({title: "Rename conversation", label: "Name", value: c.title}); if (!title) return;
      return guard(async () => { await api("PATCH", `/api/conversations/${c.id}`, {title}); c.title = title; draw(); refreshConvs(); });
    }
    if (await confirmDialog({title: `Delete “${c.title}”?`, body: "Its questions and answers are deleted. This can't be undone.", action: "Delete conversation", danger: true}))
      guard(async () => { await api("DELETE", `/api/conversations/${c.id}`); convs.splice(convs.indexOf(c), 1); if (S.conv === c.id) clearThread(); draw(); refreshConvs(); });
  };
  $("#view").onchange = e => { if (e.target.matches("#cvpager [data-size]")) { st.size = +e.target.value; st.page = 0; draw(); $("#cvpager [data-size]")?.focus(); } };
}

/** Refresh the sidebar's recent conversations without leaving the page. */
async function refreshConvs() {
  if (!S.ws) return;
  const ws = S.ws, convs = await api("GET", `/api/conversations?ws=${ws}`).catch(() => null);
  if (!convs || S.ws !== ws) return;
  S.convs = convs;
  $(".convs")?.replaceWith(Object.assign(document.createElement("div"), {innerHTML: convNavHtml(current())}).firstElementChild);
}

// ---------------------------------------------------------------- search
function viewSearch() {
  if (S.wsInfo?.kind === "system") {
    $("#view").innerHTML = `${head("Search", "")}<div class="card empty"><h2>Search covers databases and datasets</h2>
      <p class="muted">For ${esc(S.wsInfo.label)}, ask in plain English or try its tools directly.</p>
      <div class="actions"><button class="primary" data-view2="ask">Ask ${esc(S.wsInfo.label)}</button><button data-view2="data">Open its tools</button></div></div>`;
    $$("[data-view2]").forEach(b => b.onclick = () => go(b.dataset.view2)); return;
  }
  $("#view").innerHTML = `${head("Search", "Find rows by meaning or by exact words. Every non-personal text column is embedded on Superlinked SIE twice, dense for meaning and sparse for exact names, and a cross-encoder reranks the best matches.")}
    <div class="card"><form id="sf" class="row"><label class="sr-only" for="sq">Search</label><input id="sq" class="grow" placeholder="Try a name, a code or a meaning, like “quiet flat near the river” or “seaplane base”" autocomplete="off">
    <label class="sr-only" for="smode">Mode</label><select id="smode"><option value="hybrid">Both (hybrid)</option><option value="dense">Meaning only</option><option value="sparse">Exact words only</option></select>
    <button class="primary" type="submit">Search</button></form><p id="sst" class="small muted"></p></div>
    <div id="hits"></div>`;
  const fresh = ticket(), ws = S.ws;
  api("GET", `/api/workspaces/${ws}/search/status`).then(st => { const el = $("#sst"); if (!el || !fresh() || S.ws !== ws) return;
    el.innerHTML = st.state === "ready" ? `${icon("circle-check", 13)} Index ready: ${fmtNum(st.rows)} rows (stored, so restarts are instant).`
      : st.state === "encoding" ? `${spinner()} Building the index in the background: ${fmtNum(st.done)} of ${fmtNum(st.total)} rows…`
      : st.state === "reading" ? `${spinner()} Reading rows to index…`
      : st.state === "failed" || st.state === "waiting" ? `${icon("triangle-alert", 13)} The index isn't built${st.note ? `: ${esc(st.note)}` : ""}. Exact-word search still works.` : ""; }).catch(() => {});
  $("#sf").onsubmit = e => { e.preventDefault(); const q = $("#sq").value.trim(); if (!q) return;
    $("#hits").innerHTML = `<div class="card">${skeleton()}</div>`;
    guard(async () => {
      const r = await api("GET", `/api/workspaces/${ws}/search?q=${encodeURIComponent(q)}&mode=${$("#smode").value}`);
      if (!fresh() || S.ws !== ws) return;
      $("#hits").innerHTML = `<section class="card"><div class="cardhead"><h2>${plural(r.hits.length, "match", "matches")}</h2><p>From ${fmtNum(r.indexed || 0)} indexed rows · ${r.ms} ms · exact words by ${esc(r.lexical || "")}</p></div>
        ${r.hits.map(h => `<div class="hit"><div class="row"><b class="grow">${redacted(h.text)}</b><span class="small muted">${esc(h.matched_by)}</span><span class="score num">${h.score}</span></div>
        <button class="link small hitsrc" data-goto="${esc(h.table)}">${esc(h.table)} · ${esc(h.key)} ${esc(h.id)}</button></div>`).join("") || `<p class="muted">No matches. Try fewer words, or switch the mode.</p>`}</section>`;
      listPager("#hits .hit", {unit: "matches"});
      on($("#hits > section"), "click", "[data-goto]", b => { S.focusTable = b.dataset.goto; go("data"); });
    }, () => { if (fresh() && S.ws === ws) $("#hits").innerHTML = `<div class="errbox small">Search couldn't run. Check that the source is reachable and try again.</div>`; });
  };
  $("#sq").focus();
}

// ---------------------------------------------------------------- data
function sourceLabel(s) {
  if (!s) return "uploaded CSV";
  if (s.type === "sheet" || s.type === "url") return `${s.type === "sheet" ? "Google Sheet" : `${(s.format || "file").toUpperCase()} from`} ${s.url}${s.fetched ? `, fetched ${ago(s.fetched)}` : ""}`;
  if (s.type === "upload") return `uploaded ${(s.format || "csv").toUpperCase()}${s.file ? ` (${s.file})` : ""}${s.sheet ? `, sheet ${s.sheet}` : ""}`;
  if (s.system) return `snapshot of ${s.label} · ${s.tool}`;
  return "uploaded CSV";
}
const refreshable = w => w.role === "owner" && (["url", "sheet"].includes(w.lineage?.source?.type) || !!w.file?.url);
const ENGINES = {sqlite: "SQLite file", duckdb: "DuckDB file"};

// A database file (SQLite, DuckDB, or Parquet files) as the body of /api/sqlite or a refresh: one file, or Parquet files.
async function dbFileBody(picked, url) {
  if (!picked.length) return {url};
  if (picked.length > 1 || /\.parquet$/i.test(picked[0].name))
    return {files: await Promise.all(picked.map(async f => ({filename: f.name, content: await fileB64(f)}))), filename: picked[0].name};
  return {filename: picked[0].name, content: await fileB64(picked[0])};
}

/** The Sources tab: every database, dataset and system in the workspace beside the selected one's tables or tools. */
function viewSources() {
  viewData();
  const view = $("#view"); if (!view || $(".srcwrap", view)) return;
  const sp = currentSpace(), detail = document.createElement("section");
  detail.className = "srcdetail"; detail.setAttribute("aria-label", "Selected source");
  while (view.firstChild) detail.append(view.firstChild);
  const kinds = Object.entries(KIND_GROUP).filter(([k]) => sp.sources.some(w => w.kind === k));
  const rail = document.createElement("aside");
  rail.className = "srcrail"; rail.setAttribute("aria-label", `Sources in ${sp.label}`);
  rail.innerHTML = `<div class="srcrailhead"><h2>Sources</h2><span class="muted small num">${fmtNum(sp.sources.length)}</span>
      <button class="small ghost icon-only" id="srcadd" title="Connect a source" aria-label="Connect a source">${icon("plus", 14)}</button></div>
    ${sp.sources.length > 6 ? `<label class="sr-only" for="srcq">Filter sources</label><input id="srcq" type="text" role="searchbox" placeholder="Filter sources" autocomplete="off">` : ""}
    <div class="srcgroups">${kinds.map(([k, g]) => `<div class="srcgroup" data-kind="${k}"><h3>${icon(KIND[k][0], 13)}${g}</h3>
      ${sp.sources.filter(w => w.kind === k).map(w => `<button class="srcitem${w.id === S.ws ? " on" : ""}" data-src-open="${w.id}" data-name="${esc(w.label.toLowerCase())}" ${w.id === S.ws ? 'aria-current="true"' : ""}>
        <span class="sn">${esc(w.label)}</span><span class="sm">${w.kind === "system" ? plural(w.tools, "tool") : plural(w.tables, "table")}${w.role !== "owner" ? ` · ${esc(w.role)}` : ""}</span></button>`).join("")}</div>`).join("")}</div>`;
  const wrap = document.createElement("div"); wrap.className = "srcwrap"; wrap.append(rail, detail); view.append(wrap);
  $("#srcadd", rail).onclick = () => connectDialog();
  rail.addEventListener("click", e => { const b = e.target.closest("[data-src-open]"); if (b && b.dataset.srcOpen !== S.ws) guard(() => switchTo(b.dataset.srcOpen, "data")); });
  $("#srcq", rail)?.addEventListener("input", e => { const q = e.target.value.trim().toLowerCase();
    $$(".srcitem", rail).forEach(b => b.hidden = !!q && !b.dataset.name.includes(q));
    $$(".srcgroup", rail).forEach(g => g.hidden = !$$(".srcitem:not([hidden])", g).length); });
  // On narrow screens the list is a horizontal strip: bring the selected source into view without moving the page.
  const on = $(".srcitem.on", rail), strip = $(".srcgroups", rail);
  if (on && strip.scrollWidth > strip.clientWidth) strip.scrollLeft = Math.max(0, on.offsetLeft - strip.offsetLeft - 16);
}

function viewData() {
  const w = S.wsInfo; if (!w) return;
  if (w.kind === "system") return viewSystem();
  const withheld = w.tables.reduce((n, t) => n + t.columns.filter(c => c.withheld).length, 0);
  const rows = w.tables.reduce((n, t) => n + (t.rows || 0), 0);
  $("#view").innerHTML = `${head(esc(w.label), w.kind === "dataset" ? "A dataset LinkIQ built. It's askable like any database." : "What LinkIQ can read here. Personal columns are drawn as redaction marks: they never appear in an answer, export, search or MCP result.",
      `<button class="primary" data-view2="ask">Ask ${esc(w.label)}</button>`)}
    <div class="facts"><div><b>${w.tables.length}</b><span>${w.tables.length===1?"shared table":"shared tables"}</span></div><div><b>${fmtNum(rows)}</b><span>${rows===1?"row":"rows"}</span></div>
      <div><b>${withheld}</b><span>personal columns withheld</span></div><div><b>${w.fks.length}</b><span>links between tables</span></div></div>
    ${w.writable ? `<div class="warn">${icon("triangle-alert", 16)}<span>This login can change data. LinkIQ only runs read-only transactions, but a read-only login is safer.</span></div>` : ""}
    ${w.share ? `<div class="note">${icon("boxes", 16)}<span><b>Shared by ${esc(w.share.from)}</b> under a sharing agreement: only these tables and columns${w.share.rows.length ? `, rows where ${w.share.rows.map(r => `${esc(r.column)} is ${esc(r.values.join(", "))}`).join(" and ")}` : ""}.${w.share.aggregate_only ? ` Totals and groups only: no row listings, and groups under ${w.share.k} rows are left out.` : ""} Search and whole-table export are off.</span></div>` : ""}
    ${w.lineage ? `<div class="note">${icon("git-merge", 16)}<span><b>Lineage:</b> ${esc(w.lineage.kind === "csv" ? sourceLabel(w.lineage.source) : (w.lineage.plan?.inputs || []).map(i => i.source).join(" + "))}</span>${refreshable(w) ? `<button class="small" id="rfs">Refresh</button>` : ""}</div>` : ""}
    ${w.file ? `<div class="note">${icon("hard-drive", 16)}<span><b>${w.file.parquet ? `Parquet files (${w.file.parquet.length})` : ENGINES[w.file.engine] || "SQLite file"}</b>${w.file.name ? ` ${esc(w.file.name)}` : ""}${w.file.url ? ` from <code>${esc(w.file.url)}</code>` : ""} · ${fmtNum(Math.round((w.file.bytes || 0) / 1024))} KB · opened read-only</span>${refreshable(w) ? `<button class="small" id="rfs">Refresh</button>` : ""}${w.role === "owner" ? `<button class="small" id="rfub">Upload a new version</button><input type="file" id="rfu" hidden aria-label="New version of the file" ${w.file.parquet ? "multiple" : ""} accept="${w.file.parquet ? ".parquet" : w.file.engine === "duckdb" ? ".duckdb" : ".sqlite,.sqlite3,.db"}">` : ""}</div>` : ""}
    ${w.unlockable.length ? `<div class="card"><h2>Not shared yet</h2><p class="muted small">These tables appeared after you connected. Share one to make it askable; personal columns are found first.</p>
      <div class="actions">${w.unlockable.map(t => `<button data-unlock="${esc(t)}">Share ${esc(t)}</button>`).join("")}</div></div>` : ""}
    <div class="row filterbar datafilter"><label class="sr-only" for="df">Filter tables and columns</label>
      <input id="df" type="search" class="grow" placeholder="Filter ${plural(w.tables.length, "table")} by table or column name" autocomplete="off">
      <span class="small muted num" id="dfc" aria-live="polite"></span>
      <span class="legend small muted"><span class="col withheld">${icon("eye-off", 11)}withheld</span> never returned
        <span class="col masked">masked</span> personal details inside are masked</span></div>
    <p class="muted" id="dfnone" hidden>No table or column matches. Clear the filter to see all ${plural(w.tables.length, "table")}.</p>
    ${w.tables.map(t => `<div class="card tablecard" id="t-${esc(t.table)}" data-names="${esc([t.table, ...t.columns.map(c => c.name)].join(" ").toLowerCase())}"><div class="row"><h2 class="grow">${esc(t.table)}${t.view ? ` <span class="faint small" title="A view in the file: read like a table, never changed">view, read-only</span>` : ""}</h2><span class="muted small num">${t.rows != null ? plural(t.rows, "row") : ""}</span>
      <button class="small ghost" data-askt="${esc(t.table)}">Ask about it</button>
      ${w.share ? "" : `<a class="btn small" href="/api/workspaces/${S.ws}/export?table=${encodeURIComponent(t.table)}">CSV</a>`}</div>
      <div class="cols">${t.columns.map(c => `<span class="col ${c.withheld ? "withheld" : c.masked ? "masked" : ""}" title="${esc(c.type)}${c.withheld ? " · personal, withheld" : c.masked ? " · personal details inside are masked" : ""}">${c.withheld ? icon("eye-off", 11) : ""}${esc(c.name)}${/^(text|character varying|character)$/.test(c.type) ? "" : `<span class="t">${esc(c.type.replace("timestamp without time zone", "timestamp").replace("double precision", "double"))}</span>`}</span>`).join("")}</div></div>`).join("")}
    ${w.role === "owner" ? `<div class="card"><h2>Remove ${esc(w.label)}</h2><p class="small muted">Removes it from LinkIQ for everyone. ${w.kind === "dataset" ? "The dataset's tables are deleted." : "Your database isn't touched."}</p><button class="danger" id="rm">Remove ${esc(w.label)}</button></div>` : ""}`;
  $$("[data-view2]").forEach(b => b.onclick = () => go(b.dataset.view2));
  if ($("#rfs")) $("#rfs").onclick = () => guard(async () => {
    $("#rfs").disabled = true;
    const r = await api("POST", `/api/workspaces/${S.ws}/refresh`);
    toast(`Refreshed: ${fmtNum(Object.values(r.rows || {}).reduce((a, b) => a + b, 0))} rows, ${plural(Object.values(r.withheld || {}).flat().length, "personal column")} withheld.`);
    await loadWorkspace(); render();
  }).finally(() => { if ($("#rfs")) $("#rfs").disabled = false; });
  if ($("#rfub")) $("#rfub").onclick = () => $("#rfu").click();
  if ($("#rfu")) $("#rfu").onchange = e => guard(async () => {
    const picked = [...e.target.files]; if (!picked.length) return;
    toast("Uploading the new version and checking for personal data…");
    const r = await api("POST", `/api/workspaces/${S.ws}/refresh`, await dbFileBody(picked, null));
    toast(`New version in place: ${fmtNum(Object.values(r.rows || {}).reduce((a, b) => a + b, 0))} rows, ${plural(Object.values(r.withheld || {}).flat().length, "personal column")} withheld${r.unlockable?.length ? `, ${plural(r.unlockable.length, "new table")} waiting to be shared` : ""}.`);
    await loadWorkspace(); render();
  });
  let dataQuery = "";
  const tablePager = listPager(".tablecard", {unit: "tables", filter: c => !dataQuery || c.dataset.names.includes(dataQuery)});
  $("#df").oninput = e => {
    dataQuery = e.target.value.trim().toLowerCase(); let n = 0;
    $$(".tablecard").forEach(c => { const hit = !dataQuery || c.dataset.names.includes(dataQuery); n += hit;
      $$(".col", c).forEach(x => x.classList.toggle("match", !!dataQuery && x.textContent.toLowerCase().includes(dataQuery))); });
    tablePager?.refresh();
    $("#dfc").textContent = dataQuery ? `${fmtNum(n)} of ${plural(w.tables.length, "table")}` : ""; $("#dfnone").hidden = n > 0;
  };
  $$("[data-askt]").forEach(b => b.onclick = () => { S.prefill = `How many rows are in ${b.dataset.askt.split(".").pop().replace(/_/g, " ")}`; go("ask"); });
  $$("[data-unlock]").forEach(b => b.onclick = () => guard(async () => {
    await api("POST", `/api/workspaces/${S.ws}/unlock`, {table: b.dataset.unlock}); toast(`Shared ${b.dataset.unlock}.`);
    S.me = await api("GET", "/api/me"); await loadWorkspace(); render(); }));
  $("#rm")?.addEventListener("click", async () => { if (await confirmDialog({title: `Remove ${w.label}?`, body: `It is removed from LinkIQ for everyone in the workspace. ${w.kind === "dataset" ? "The dataset's tables are deleted." : w.kind === "system" ? "Stored credentials are deleted; the system isn't touched." : "Your database isn't touched."}`, action: `Remove ${w.label}`, danger: true})) guard(async () => {
    await api("DELETE", `/api/workspaces/${S.ws}`); S.ws = null; clearThread(); S.me = await api("GET", "/api/me");
    S.ws = S.me.workspaces[0]?.id || null; await loadWorkspace(); go("home"); }); });
  if (S.focusTable) { const el = document.getElementById(`t-${S.focusTable}`); S.focusTable = null;
    if (el) { tablePager?.show(el); el.scrollIntoView({block: "center"}); el.classList.add("focus-flash"); setTimeout(() => el.classList.remove("focus-flash"), 1800); } }
}

// ---------------------------------------------------------------- quality (F27: self-test, glossary, learned)
const LEARNED_FROM = {selftest: "Self-test", choice: "Clarification choice", helpful: "Marked helpful", "saved tool": "Saved tool", answer: "Reused answer", correction: "Applied correction"};
const OUTCOME = {wrong: ["bad", "Wrong"], asked: ["warn", "Asked back"], error: ["warn", "Couldn't run"], right: ["ok", "Right"]};
async function viewQuality() {
  const w = S.wsInfo; if (!w) return;
  if (w.kind === "system") {
    $("#view").innerHTML = `${head("Quality", "")}<div class="card empty"><h2>Self-tests cover databases and datasets</h2>
      <p class="muted">${esc(w.label)} is checked differently: every call's inputs must fit the tool's schema and come from your question.</p></div>`; return;
  }
  const owner = w.role === "owner", fresh = ticket();
  const intro = `LinkIQ writes questions from the tables of ${esc(w.label)}, asks them, and checks each answer against a plan it built itself. Right answers become examples; wrong ones are listed here and never kept.`;
  loading("Quality", intro);
  const got = await guard(() => Promise.all([api("GET", `/api/workspaces/${S.ws}/selftest`), api("GET", `/api/workspaces/${S.ws}/glossary`),
    owner ? api("GET", `/api/workspaces/${S.ws}/learned`) : [], owner ? api("GET", `/api/workspaces/${S.ws}/packs`) : []]));
  if (!got) { if (fresh()) loadError("Quality", "The self-test and glossary couldn't be read.", viewQuality); return; }
  if (!fresh()) return;
  const [st, terms, learned, packs] = got, sc = st.score || {};
  const fits = packs.filter(p => p.matched);
  const pct = sc.total ? Math.round(100 * sc.right / sc.total) : 0;
  const results = (st.results || []).filter(r => r.outcome !== "right").sort((a, b) => (a.outcome === "wrong" ? 0 : 1) - (b.outcome === "wrong" ? 0 : 1));
  const cols = w.tables.flatMap(t => t.columns.filter(c => !c.withheld && !c.masked).map(c => ({table: t.table, name: c.name, type: c.type})));
  const score = st.state === "running" ? `<p>${spinner(st.total ? `Testing: ${st.done} of ${st.total} questions…` : "Writing questions from your schema…")}</p>`
    : st.state === "done" ? `<div class="facts"><div><b>${pct}%</b><span>answered right</span></div><div><b>${sc.right}</b><span>right of ${plural(sc.total, "question")}</span></div>
        <div><b>${sc.asked}</b><span>asked back</span></div><div><b>${sc.error}</b><span>couldn't run</span></div><div><b>${sc.wrong}</b><span>wrong</span></div></div>
        <p class="small muted">Tested ${when(st.finished)} in ${st.seconds} s · ${plural(st.stored, "answer")} kept as verified examples for ${esc(w.label)}${st.cost?.calls ? ` · ${plural(st.cost.calls, "SIE call")}, ${fmtNum(st.cost.credits)} credits` : ""}.</p>`
    : st.state === "failed" ? `<div class="warn">${icon("triangle-alert", 16)}<span>The last self-test stopped: ${esc(st.note || "unknown error")}</span></div>`
    : `<p class="muted">Not tested yet.${owner ? " Run the self-test to see how well LinkIQ answers here." : ""}</p>`;
  $("#view").innerHTML = `${head("Quality", intro, owner ? `<button class="primary" id="rerun" ${st.state === "running" ? "disabled" : ""}>Run the self-test</button>` : "")}
    <div class="card" id="qscore"><h2>Self-test</h2>${score}</div>
    ${st.state === "done" && sc.total ? `<div class="card chart-card">${donutChart([
      {label: "Answered right", value: sc.right, tone: 1}, {label: "Asked back", value: sc.asked, tone: 2},
      {label: "Couldn't run", value: sc.error, tone: 3}, {label: "Wrong", value: sc.wrong, tone: 3},
    ], {title: "Self-test outcomes", description: `${pct}% answered right. ${sc.asked} asked back, ${sc.error} couldn't run and ${sc.wrong} were wrong.`})}</div>` : ""}
    ${owner && results.length ? `<section class="card flush" id="qwrong"><div class="cardhead"><h2>Not answered right</h2><p>Asking back never counts as wrong. A wrong answer often means a word your team uses differently: define it in the glossary.</p></div>
      ${tableHtml([
        {key: "question", label: "Question", render: r => `<td class="cellwrap">${esc(r.question)}${r.of ? `<div class="xs faint">rewritten from “${esc(r.of)}”</div>` : ""}</td>`},
        {key: "outcome", label: "Outcome", render: r => `<td><span class="pill ${OUTCOME[r.outcome][0]}">${OUTCOME[r.outcome][1]}</span></td>`},
        {key: "note", label: "Detail", sort: false, render: r => `<td class="small muted">${esc(r.note || "")}${r.planner ? ` · ${esc(r.planner)}` : ""}</td>`},
        {key: "actions", label: "", sort: false, render: r => actionsCell(`<button class="small" data-askq="${esc(r.question)}">Ask</button>`)},
      ], results, {flush: true, unit: "questions"})}</section>` : ""}
    ${owner && fits.length ? `<section class="card flush" id="qpacks"><div class="cardhead"><h2>Starter packs</h2><p>Words your industry uses, matched to columns of ${esc(w.label)}. Adding a pack puts its terms in the glossary; terms you already have stay as they are.</p></div>
      ${tableHtml([
        {key: "label", label: "Pack", render: p => `<td><b>${esc(p.label)}</b><div class="xs faint">${esc(p.fit)} terms fit</div></td>`},
        {key: "terms", label: "Terms", sort: false, render: p => `<td class="cellwrap small">${p.terms.map(t => `<b>${esc(t.term)}</b>: <span class="mono">${esc(t.meaning)}</span>`).join("<br>")}</td>`},
        {key: "actions", label: "", sort: false, render: p => actionsCell(p.terms.every(t => terms.some(e => e.term === t.term))
          ? `<span class="pill ok">Added</span>` : `<button class="small" data-pack="${esc(p.pack)}">Add pack</button>`)},
      ], fits, {flush: true, unit: "packs"})}</section>` : ""}
    <section class="card flush" id="qterms"><div class="cardhead"><h2>Glossary</h2><p>Your team's own words as checked plan parts. LinkIQ applies them before its general rules and never answers a question that uses one without it. Terms found in your columns start off.</p></div>
      ${tableHtml([
        {key: "term", label: "Term", render: e => `<td><b>${esc(e.term)}</b>${e.aliases.length ? `<div class="xs faint">also ${esc(e.aliases.join(", "))}</div>` : ""}</td>`},
        {key: "meaning", label: "Means", sort: false, render: e => `<td class="cellwrap"><span class="mono small">${esc(e.kind)}: ${esc(e.meaning)}</span>${e.note ? `<div class="xs faint">${esc(e.note)}</div>` : ""}</td>`},
        {key: "source", label: "From", value: e => e.source, render: e => `<td class="small">${e.source === "auto" ? "Found in your columns" : "Owner"}</td>`},
        {key: "active", label: "Used", num: false, value: e => e.active ? 1 : 0, render: e => `<td>${owner ? `<label class="switch"><input type="checkbox" data-gon="${terms.indexOf(e)}" ${e.active ? "checked" : ""} aria-label="Use ${esc(e.term)}">${e.active ? "On" : "Off"}</label>` : e.active ? "On" : "Off"}</td>`},
        ...(owner ? [{key: "actions", label: "", sort: false, render: e => actionsCell(`<button class="small ghost danger" data-grm="${esc(e.term)}">Remove</button>`)}] : []),
      ], terms, {flush: true, unit: "terms", empty: "No terms yet."})}
      ${owner ? `<form id="gf" class="subform"><h3>Define a term</h3><div class="row">
        <div><label for="gt">Term</label><input id="gt" name="term" required placeholder="active customer" maxlength="40"></div>
        <div><label for="gk">Kind</label><select id="gk" name="kind"><option value="filter">Filter (which rows)</option><option value="measure">Measure (what to add up)</option><option value="dimension">Grouping</option></select></div>
        <div class="grow"><label for="gc">Column</label><select id="gc" name="col">${cols.map((c, i) => `<option value="${i}">${esc(c.table.split(".").pop())}.${esc(c.name)}</option>`).join("")}</select></div>
        <div data-for="filter"><label for="go">Is</label><select id="go" name="op">${["=", "!=", ">", ">=", "<", "<=", "contains"].map(o => `<option>${o}</option>`).join("")}</select></div>
        <div data-for="filter"><label for="gv">Value</label><input id="gv" name="value" placeholder="1"></div>
        <div data-for="measure" hidden><label for="gm">As</label><select id="gm" name="mop"><option value="sum">total</option><option value="avg">average</option><option value="count_distinct">distinct count</option><option value="max">highest</option><option value="min">lowest</option></select></div>
        <button class="primary" type="submit">Add term</button></div>
        <p class="hint">LinkIQ checks the definition against your schema first. Personal and masked columns can't be used.</p></form>` : ""}</section>
    ${owner ? `<section class="card flush" id="qlearned"><div class="cardhead"><h2>Learned here</h2><p>Phrasings LinkIQ reuses for ${esc(w.label)}: readings people picked, answers marked helpful, saved tools and self-test answers. Forget one and it is no longer reused or shown to the small model as an example.</p></div>
      ${tableHtml([
        {key: "question", label: "Phrasing", render: r => `<td class="cellwrap">${esc(r.question)}</td>`},
        {key: "source", label: "Learned from", render: r => `<td class="small">${esc(LEARNED_FROM[r.source] || r.source)}${r.learned_by ? ` · ${esc(r.learned_by)}` : ""}</td>`},
        {key: "reused", label: "Reused", num: true},
        {key: "last_used", label: "Last used", num: false, render: r => `<td class="small muted nowrap">${r.last_used ? when(r.last_used) : "–"}</td>`},
        {key: "actions", label: "", sort: false, render: r => actionsCell(`<button class="small ghost danger" data-lrm="${r.id}" aria-label="Forget ${esc(r.question)}">Forget</button>`)},
      ], learned, {flush: true, unit: "phrasings", empty: "Nothing yet. Pick a reading when LinkIQ asks, mark an answer helpful, or apply a correction."})}</section>` : ""}
    <div id="fixes"></div>`;
  loadFixes(S.ws, viewQuality);
  on($("#qwrong"), "click", "[data-askq]", b => { S.prefill = b.dataset.askq; go("ask"); });
  $("#rerun")?.addEventListener("click", () => guard(async () => { await api("POST", `/api/workspaces/${S.ws}/selftest`); toast("Self-test started."); viewQuality(); }));
  const putTerm = body => guard(async () => { await api("PUT", `/api/workspaces/${S.ws}/glossary`, body); viewQuality(); });
  on($("#qterms"), "change", "[data-gon]", b => { const e = terms[+b.dataset.gon]; putTerm({entry: {...e, active: b.checked}}); });
  on($("#qterms"), "click", "[data-grm]", async b => { if (await confirmDialog({title: `Remove “${b.dataset.grm}”?`, body: "Questions that use it are planned by the general rules again. Plans remembered for it are forgotten.", action: "Remove term", danger: true})) putTerm({remove: b.dataset.grm}); });
  on($("#qpacks"), "click", "[data-pack]", b => guard(async () => {
    const r = await api("POST", `/api/workspaces/${S.ws}/packs/${b.dataset.pack}`);
    toast(r.added.length ? `Added ${plural(r.added.length, "term")}. Try: ${r.questions[0] || "ask with them"}` : "Every term was already in the glossary.");
    viewQuality();
  }));
  on($("#qlearned"), "click", "[data-lrm]", b => guard(async () => { await api("DELETE", `/api/workspaces/${S.ws}/learned/${b.dataset.lrm}`); toast("Forgotten."); viewQuality(); }));
  const form = $("#gf");
  if (form) {
    const sync = () => $$("[data-for]", form).forEach(el => el.hidden = el.dataset.for !== $("#gk").value);
    $("#gk").onchange = sync; sync();
    form.onsubmit = e => { e.preventDefault(); const f = Object.fromEntries(new FormData(form)), c = cols[+f.col];
      const raw = f.value.trim(), value = raw !== "" && !isNaN(+raw) ? +raw : raw;
      const definition = f.kind === "filter" ? {table: c.table, column: c.name, op: f.op, value} : f.kind === "measure" ? {table: c.table, column: c.name, op: f.mop} : {table: c.table, column: c.name};
      putTerm({entry: {term: f.term, kind: f.kind, definition}}); };
  }
  if (st.state === "running") setTimeout(() => { if (fresh() && S.view === "quality") viewQuality(); }, 3000);
}

// ---------------------------------------------------------------- systems
function fieldsHtml(schema, values = {}, prefix = "f") {
  const props = schema?.properties || {}, req = new Set(schema?.required || []);
  const names = Object.keys(props);
  if (!names.length) return `<p class="small muted">This tool takes no inputs.</p>`;
  return names.map(n => {
    const p = props[n] || {}, v = values[n], id = `${prefix}-${n}`.replace(/[^\w-]/g, "_");
    const lab = `<label for="${id}">${esc(n)}${req.has(n) ? ` <span class="faint">required</span>` : ""}</label>${p.description ? `<p class="hint fieldhint">${esc(p.description)}</p>` : ""}`;
    const type = Array.isArray(p.type) ? p.type.find(t => t !== "null") : p.type;
    if (p.enum) return lab + `<select id="${id}" data-arg="${esc(n)}" data-kind="enum">${req.has(n) ? "" : `<option value=""></option>`}${p.enum.map(o =>
      `<option value="${esc(JSON.stringify(o))}" ${JSON.stringify(o) === JSON.stringify(v) ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
    if (type === "boolean") return lab + `<select id="${id}" data-arg="${esc(n)}" data-kind="boolean"><option value=""></option>
      <option value="true" ${v === true ? "selected" : ""}>true</option><option value="false" ${v === false ? "selected" : ""}>false</option></select>`;
    if (type === "integer" || type === "number") return lab + `<input id="${id}" data-arg="${esc(n)}" data-kind="${type}" type="number" ${type === "number" ? `step="any"` : ""} value="${esc(v ?? "")}">`;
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
  return `${r.withheld_columns?.length ? `<p class="small muted">Withheld as personal data: ${r.withheld_columns.map(c => `<span class="redact">${icon("eye-off", 11)}${esc(c)}</span>`).join(" ")}</p>` : ""}${
    r.masked?.length ? `<p class="small muted">Personal details masked inside: ${r.masked.map(esc).join(", ")}</p>` : ""}${
    r.flagged?.length ? `<p class="small muted">Looks like instructions to an AI, so never sent to a model: ${r.flagged.map(f => `<span class="redact" title="${esc(f.why)}">${esc(f.column)}, row ${f.row + 1}</span>`).join(" ")}</p>` : ""}`;
}

function viewSystem() {
  const w = S.wsInfo, owner = w.role === "owner", sys = w.system;
  const on = w.tools.filter(t => t.enabled).length, writes = w.tools.filter(t => !t.read_only).length;
  $("#view").innerHTML = `${head(esc(w.label), `${esc(SYSTEM_KINDS[sys.kind] || sys.kind)} at <code>${esc(sys.url)}</code>${sys.base ? ` · base <code>${esc(sys.base)}</code>` : ""} · ${esc(sys.server || "")} · auth: ${esc(sys.auth)}`,
      `${owner ? `<button id="rf">Refresh tools</button>` : ""}<button class="primary" data-view2="ask">Ask ${esc(w.label)}</button>`)}
    <div class="facts"><div><b>${w.tools.length}</b><span>tools offered</span></div><div><b>${on}</b><span>switched on</span></div>
      <div><b>${writes}</b><span>may change data</span></div><div><b>${w.tools.length - writes}</b><span>read-only</span></div></div>
    <div class="note">${icon("shield-check", 16)}<span>LinkIQ picks a tool for each question and fills its inputs only with values from the question; when it would have to guess, it shows you the form. Tools that may change data always need your confirmation and never run from Claude or Cursor.</span></div>
    ${w.share ? `<div class="note">${icon("boxes", 16)}<span><b>Shared by ${esc(w.share.from)}</b> under a sharing agreement: only these read-only tools.${fixedText(w.share.fixed) ? ` LinkIQ always sends ${fixedText(w.share.fixed)}, whatever you ask for.` : ""}</span></div>` : ""}
    <div class="section"><h2>Tools</h2></div>
    ${w.tools.map((t, i) => `<div class="card toolcard"><div class="row"><h2 class="grow">${esc(t.title)} <span class="name">${esc(t.name)}</span></h2>
      <span class="pill ${t.read_only ? "ok" : "warn"}">${t.read_only ? "read-only" : "may change data"}</span>${t.fix?.version ? ` <span class="small muted" title="${esc(t.fix.note || "")}">corrected, version ${t.fix.version}</span>` : ""}
      ${owner ? `<label class="switch" title="${t.enabled ? "On: the team can use it" : "Off"}"><input type="checkbox" data-en="${i}" ${t.enabled ? "checked" : ""} aria-label="Enable ${esc(t.title)}">${t.enabled ? "On" : "Off"}</label>` : `<span class="pill">${t.enabled ? "on" : "off"}</span>`}
      ${t.enabled ? `<button class="small" data-try="${i}">Try</button>` : ""}</div>
      ${t.description ? `<p class="small muted">${esc(t.description)}</p>` : ""}<div id="try-${i}"></div></div>`).join("")}
    <div id="fixes"></div>
    ${owner ? `<div class="card"><h2>Remove ${esc(w.label)}</h2><p class="small muted">Removes the connection and its stored credentials from LinkIQ. The system isn't touched.</p><button class="danger" id="rm">Remove ${esc(w.label)}</button></div>` : ""}`;
  $$("[data-view2]").forEach(b => b.onclick = () => go(b.dataset.view2));
  loadFixes(S.ws, viewSources);
  listPager(".toolcard", {unit: "tools"});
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
    box.innerHTML = `<form data-tf class="subform">${fieldsHtml(t.input_schema, {}, `t${i}`)}<div class="actions"><button class="primary" type="submit">${t.read_only ? "Run" : "Confirm and run"}</button></div><div data-out></div></form>`;
    $("[data-tf]", box).onsubmit = e => { e.preventDefault(); guard(async () => {
      if (!t.read_only && !confirm(`Run “${t.title}”? It may change data in ${w.label}.`)) return;
      $("[data-out]", box).innerHTML = skeleton();
      const r = await runTool(t.name, readFields(box), {confirmed: !t.read_only});
      if (r.kind === "pending") { $("[data-out]", box).innerHTML = `<p class="small">${icon("shield-check", 13)} ${esc(r.message)}</p>`; return; }
      const text = r.rows.length === 1 && r.columns.length === 1 && typeof r.rows[0][r.columns[0]] === "string";
      $("[data-out]", box).innerHTML = `<div>${text ? `<div class="tooltext">${redacted(r.rows[0][r.columns[0]])}</div>` : `<p>${esc(narrate({result: {rows: r.rows}}))}</p>${tableHtml(r.columns, r.rows)}`}${resultNotes(r)}
        <p class="xs faint mono">${esc(r.call)} · ${r.call_ms} ms</p></div>`;
    }); };
  });
  $("#rm")?.addEventListener("click", async () => { if (await confirmDialog({title: `Remove ${w.label}?`, body: `It is removed from LinkIQ for everyone in the workspace. ${w.kind === "dataset" ? "The dataset's tables are deleted." : w.kind === "system" ? "Stored credentials are deleted; the system isn't touched." : "Your database isn't touched."}`, action: `Remove ${w.label}`, danger: true})) guard(async () => {
    await api("DELETE", `/api/workspaces/${S.ws}`); S.conv = null; S.thread = []; S.me = await api("GET", "/api/me");
    S.ws = S.me.workspaces[0]?.id || null; await loadWorkspace(); go("home"); }); });
}

/** F29: corrections people proposed for this source (theirs, or all of them for owners) and the recorded test cases. */
async function loadFixes(ws, again) {
  const box = $("#fixes"); if (!box) return;
  let r; try { r = await api("GET", `/api/workspaces/${ws}/corrections`); } catch { return; }
  if (!r.corrections.length && !r.test_cases.length) return;
  box.innerHTML = `<div class="section"><h2>Corrections and test cases</h2></div>
    <p class="small muted">When someone marks an answer wrong and says why, LinkIQ proposes a fix with one small-LLM call on
      Superlinked SIE and tests it. An owner applies a passing fix as the tool's next version; every version can be rolled back.
      ${plural(r.test_cases.length, "test case")} recorded (calls made when the system was connected, and every applied fix).</p>
    ${r.corrections.map(c => `<div data-c="${esc(c.id)}">${correctionHtml(c)}</div>`).join("")}`;
  r.corrections.forEach(c => wireCorrection($(`[data-c="${c.id}"]`, box), c, async () => { await loadWorkspace(); again(); }));
}

// ---------------------------------------------------------------- datasets
async function viewDatasets() {
  const intro = "Combine tables, even across databases, or import a file. Personal columns are never copied and masked text stays masked.";
  loading("Datasets", intro);
  const fresh = ticket();
  const d = await guard(() => api("GET", "/api/datasets"));
  if (!d) { if (fresh()) loadError("Datasets", "Dataset sources and builds couldn't be read.", viewDatasets); return; }
  if (!fresh()) return;
  if (!d.enabled) { $("#view").innerHTML = `${head("Datasets", intro)}<div class="card empty"><h2>Datasets are off</h2><p class="muted">Set <code>LINKIQ_DATASETS_URL</code> to a Postgres database LinkIQ may write to (<code>make dev</code> does this).</p></div>`; return; }
  const src = d.sources;
  const tablesOf = ws => [...new Set(src.filter(s => s.workspace === ws).map(s => s.table))];
  const colsOf = (ws, t) => (src.find(s => s.workspace === ws && s.table === t)?.columns || []);
  const wsOpts = [...new Map(src.map(s => [s.workspace, s.label])).entries()];
  const from = x => x.kind === "csv" ? sourceLabel(x.source) : (x.plan?.inputs || []).map(i => i.source).join(" + ");
  $("#view").innerHTML = `${head("Datasets", intro)}
    <section class="card flush" id="dslist"><div class="cardhead"><h2>Your datasets</h2></div>
      ${tableHtml([
        {key: "name", label: "Name", render: x => `<td><b>${esc(x.name)}</b></td>`},
        {key: "from", label: "Built from", value: x => from(x), render: x => `<td class="small muted cellwrap">${esc(from(x))}</td>`},
        {key: "rows", label: "Rows", num: true, value: x => x.rows ?? 0},
        {key: "prepared", label: "ML-ready", sort: false, render: x => `<td class="small">${(x.prepared || []).map(p => esc(p.table.split(".").pop())).join(", ") || `<span class="faint">–</span>`}</td>`},
        {key: "actions", label: "", sort: false, render: x => actionsCell(`<button class="small" data-open="${x.workspace}">Ask</button><button class="small" data-prep="${x.workspace}">Prepare for ML</button>`)},
      ], d.datasets, {flush: true, unit: "datasets", empty: "None yet. Combine two tables below, or import a file."})}</section>
    <div class="grid2">
      <div class="card"><h2>Combine two tables</h2><p class="small muted">Join tables you own, even across databases. LinkIQ suggests the keys and shows how well they match before building.</p>
        <form id="mf">
          <label for="mfn">Name</label><input id="mfn" name="name" placeholder="Customer value" required autocomplete="off">
          ${[0, 1].map(i => `<fieldset class="joinbox"><legend class="small muted">${i ? "Join with" : "Start from"}</legend>
            <div class="row"><select data-w="${i}" aria-label="Source">${wsOpts.map(([w, l]) => `<option value="${w}">${esc(l)}</option>`).join("")}</select>
            <select data-t="${i}" class="grow" aria-label="Table"></select></div>
            <label for="mc${i}">Columns ${i ? `<span class="faint">(or summarise below)</span>` : ""}</label><select id="mc${i}" data-c="${i}" multiple size="4"></select>
            ${i ? `<label>Summarise per key <span class="faint">(optional)</span></label><div class="row"><select data-agg aria-label="Summary"><option value="">keep rows</option><option>sum</option><option>avg</option><option>count</option><option>max</option></select><select data-aggc class="grow" aria-label="Column"></select></div>
            <label>Match on</label><div class="row"><select data-lk class="grow" aria-label="Left key"></select><span class="muted">=</span><select data-rk class="grow" aria-label="Right key"></select></div>` : ""}
            </fieldset>`).join("")}
          <div class="actions"><button type="button" id="pv">Preview</button><button class="primary" type="submit" disabled id="mk">Build dataset</button></div>
          <div id="mres"></div></form></div>
      <div class="card"><h2>Import a file or link</h2><p class="small muted">CSV, Excel or JSON, a public file URL or a Google Sheet. Types are inferred; NA, null, ? and blanks count as missing.</p>
        ${fileForm("p")}</div>
    </div>`;
  on($("#dslist"), "click", "[data-open]", b => guard(() => switchTo(b.dataset.open, "ask")));
  on($("#dslist"), "click", "[data-prep]", b => prepDialog(b.dataset.prep, d.datasets.find(x => x.workspace === b.dataset.prep)));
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
    $("#mres").innerHTML = `<p class="row small muted">${spinner("Previewing…")}</p>`;
    const p = await api("POST", "/api/datasets/preview", spec());
    const j = p.joins?.[0];
    $("#mres").innerHTML = `<div class="${j && j.matched < j.total ? "warn" : "okbox"}">${fmtNum(p.row_count)} rows · ${p.plan.columns.length} columns${j ? ` · ${fmtNum(j.matched)} of ${fmtNum(j.total)} rows matched` : ""}${j?.repeated_keys ? ` · ${fmtNum(j.repeated_keys)} keys repeat (up to ×${j.max_repeat}), so rows multiply. Summarise the right side to avoid that.` : ""}</div>
      <p class="small muted">Columns: ${p.plan.columns.map(esc).join(", ")}</p>`;
    $("#mk").disabled = false;
  }, () => { $("#mres").innerHTML = ""; });
  $("#mf").onsubmit = e => { e.preventDefault(); guard(async () => {
    $("#mres").innerHTML = `<p class="row small muted">${spinner("Building…")}</p>`;
    const r = await api("POST", "/api/datasets", spec());
    toast(`Built ${r.label || r.workspace}. It's askable now.`); S.me = await api("GET", "/api/me"); render(); }, () => { $("#mres").innerHTML = ""; }); };
  mountFileForm(document, "p", async () => { S.me = await api("GET", "/api/me"); render(); });  // render(): the source picker lists it too
}

function prepDialog(ws, ds) {
  const table = ds.table?.includes(".") ? ds.table : `${ds.schema}.${ds.table}`;
  modal(`<h2>Prepare ${esc(ds.name)} for ML</h2><p>LinkIQ profiles every column and proposes a recipe: drop, impute, clip outliers, scale, one-hot, date parts, text embeddings and a train/test split. Statistics are fitted on the train rows only. Nothing changes until you apply it.</p>
    <label for="tg">Predict (target)</label><select id="tg"><option value="">(none, just clean)</option></select>
    <div id="rc">${skeleton()}</div>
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
          <div class="actions"><a class="btn" href="/api/workspaces/${ws}/export?table=${encodeURIComponent(out.table)}">Download CSV</a>
          <a class="btn" href="/api/datasets/${ws}/recipe.py?table=${encodeURIComponent(out.table)}">Python recipe</a></div>`;
        $("#ap", bg).innerHTML = "Applied";
      });
    });
    $("#tg", bg).onchange = e => load(e.target.value);
    load("");
  });
}

// ---------------------------------------------------------------- tools, team, activity
async function viewTools() {
  const fresh = ticket(), ws = S.ws, w = S.wsInfo, owner = w.role === "owner";
  const intro = "Checked questions anyone here can run, suggestions from what people ask, and the tools Claude and Cursor get for this source. Every tool only reads.";
  loading("Tools", intro);
  const [tools, sug, man, watches] = await Promise.all([
    api("GET", `/api/workspaces/${ws}/tools`).catch(() => null),
    api("GET", `/api/workspaces/${ws}/tools/suggested`).then(r => r.suggestions).catch(() => []),
    api("GET", "/api/mcp/manifest").then(r => r.tools.filter(t => t.workspace === ws)).catch(() => null),
    api("GET", `/api/watches?workspace=${encodeURIComponent(ws)}`).then(r => r.watches).catch(() => null)]);
  if (!tools) { if (fresh()) loadError("Tools", "The tools for this source couldn't be read.", viewTools); return; }
  if (!fresh() || S.ws !== ws) return;
  const tab = ["saved", "suggested", "generated", "watches"].includes(S.toolTab) ? S.toolTab : "saved";
  const tabs = [["saved", "Saved", tools.length, "bookmark"], ["suggested", "Suggested", sug.length, "sparkle"], ["generated", "For Claude & Cursor", man ? man.length : 0, "plug"], ["watches", "Watches", watches ? watches.length : 0, "clock"]];
  const systemTool = t => w.kind === "system" ? (w.tools || []).find(x => x.name === t.plan?.system_tool) : null;
  const what = t => t.plan?.system_tool ? `${esc(systemTool(t)?.title || t.plan.system_tool)}${Object.keys(t.plan.arguments || {}).length ? ` with ${esc(Object.entries(t.plan.arguments).map(([k, v]) => `${k} = ${JSON.stringify(v)}`).join(", "))}` : ""}`
    : planSummary(t.plan);
  const savedHtml = tools.length ? tools.map(t => `<article class="card saved-tool-card"><div class="row toolhead"><div class="grow"><h2>${esc(t.name)}</h2>
        <p class="small muted">“${esc(t.question)}” · saved by ${esc(t.author || "someone")} ${when(t.created)}</p></div>
      <div class="rowactions"><button class="small" data-run="${t.slug}">Run</button>
      <button class="small ghost" data-askq="${esc(t.question)}">Open in Ask</button>
      ${w.kind !== "system" ? `<button class="small ghost" data-watch="${t.slug}">Watch</button>` : ""}
      ${owner ? `<button class="small ghost" data-edit="${t.slug}">Edit</button><button class="small ghost danger" data-del="${t.slug}" aria-label="Remove ${esc(t.name)}">Remove</button>` : ""}</div></div>
      <p class="toolplan small"><span>${what(t)}</span></p><div id="out-${t.slug}"></div></article>`).join("")
    : `<div class="card empty"><h2>No saved tools yet</h2><p class="muted">After an answer you trust, choose <b>Save as a tool</b>${sug.length ? `, or save one of the ${plural(sug.length, "suggestion")} LinkIQ found` : ""}. The team, Claude and Cursor can then run exactly that plan.</p>
      <div class="actions"><button class="primary" data-view2="ask">Ask a question</button>${sug.length ? `<button data-tab-go="suggested">See suggestions</button>` : ""}</div></div>`;
  const sugHtml = sug.length ? `<p class="small muted tabintro">Questions people got the same answer to at least three times. ${owner ? "Save one and it becomes a saved tool and an MCP tool for everyone who can see this source." : "An owner can save them as tools."}</p>
    ${sug.map((g, i) => `<article class="card suggest-card"><div class="row toolhead"><div class="grow"><h2>${esc(g.name)}</h2>
      <p class="small muted">Asked ${plural(g.asked, "time")} · last ${when(g.last)}</p></div>
      <div class="rowactions"><button class="small ghost" data-askq="${esc(g.question)}">Open in Ask</button>
      ${owner ? `<button class="small" data-sugsave="${i}">Save as tool</button>` : ""}</div></div>
      <p class="toolplan small"><span>${g.plan?.system_tool ? esc(g.plan.system_tool) : planSummary(g.plan)}</span></p>
      <ul class="sugq">${g.questions.map(q => `<li>“${esc(q)}”</li>`).join("")}</ul></article>`).join("")}`
    : `<div class="card empty"><h2>No suggestions yet</h2><p class="muted">When people get answers from the same plan three times or more, it shows up here as a tool you can save in one click.</p></div>`;
  const SRC = {table: "Table", saved: "Saved tool", system: "System tool"};
  const genHtml = man == null ? `<div class="card empty"><h2>Couldn't read the generated tools</h2><p class="muted">Try again in a moment.</p></div>`
    : `<p class="small muted tabintro">One per shared table, saved tool and read-only system tool, rebuilt when they change. Personal columns, masked filters and tools that change data are never included.${owner ? ` To change one, edit its saved tool${w.kind === "system" ? ", or switch system tools on and off on the Sources page" : ", or share and withhold tables on the Sources page"}.` : ""}</p>
      ${tableHtml([
        {key: "name", label: "Tool", render: t => `<td><span class="mono small">${esc(t.name)}</span><div class="xs faint">${esc(t.title)}</div></td>`},
        {key: "source", label: "Made from", render: t => `<td class="nowrap small">${SRC[t.source] || esc(t.source)}</td>`},
        {key: "description", label: "What it does", sort: false, num: false, render: t => `<td class="small cellwrap">${esc(t.description)}</td>`},
        {key: "inputs", label: "Inputs", sort: false, num: false, render: t => { const p = Object.keys(t.input_schema?.properties || {}); return `<td class="small">${p.length ? p.map(x => `<code>${esc(x)}</code>`).join(" ") : `<span class="faint">none</span>`}</td>`; }},
      ], man, {flush: true, unit: "tools", empty: "No generated tools for this source yet."})}
      <div class="actions"><button data-view2="ai">Connect Claude or Cursor</button>${w.kind === "system" ? `<button data-view2="data">Manage system tools</button>` : ""}</div>`;
  const lastAlert = x => x.runs.find(r => r.status === "alert");
  const watchHtml = watches == null ? `<div class="card empty"><h2>Couldn't read your watches</h2><p class="muted">Try again in a moment.</p></div>`
    : `<p class="small muted tabintro">Each watch re-runs a saved tool on its schedule with your access at that time and alerts you once each time its condition becomes true. Runs use no model and cost no credits. A watch pauses and says why rather than send a number it can't stand behind.</p>
      ${watches.length ? `<div id="watches">${tableHtml([
        {key: "name", label: "Watch", render: x => `<td class="cellwrap"><b>${esc(x.name)}</b>${x.reason && !x.active ? `<div class="xs muted">Paused: ${esc(x.reason)}</div>` : ""}${lastAlert(x) ? `<div class="xs faint">Last alert: ${esc(lastAlert(x).message)}</div>` : ""}</td>`},
        {key: "rule", label: "Rule", sort: false, render: x => `<td class="small">${esc(watchRule(x))}</td>`},
        {key: "last_value", label: "Last value", num: true, render: x => `<td class="num">${x.last_value == null ? "–" : esc(fmtNum(x.last_value))}</td>`},
        {key: "last_run", label: "Last run", num: false, render: x => `<td class="small muted nowrap">${x.last_run ? when(x.last_run) : "not yet"}</td>`},
        {key: "active", label: "Status", value: x => x.active ? 1 : 0, num: false, render: x => `<td><span class="pill ${x.active ? "ok" : "warn"}">${x.active ? "Active" : "Paused"}</span></td>`},
        {key: "actions", label: "", sort: false, render: x => actionsCell(`<button class="small" data-wact="${x.id}" data-on="${x.active ? 0 : 1}">${x.active ? "Pause" : "Resume"}</button><button class="small ghost danger" data-wdel="${x.id}" aria-label="Delete ${esc(x.name)}">Delete</button>`)},
      ], watches, {flush: true, unit: "watches"})}</div>`
      : `<div class="card empty"><h2>No watches yet</h2><p class="muted">On a saved tool, choose <b>Watch</b> to hear when its number moves: in the app, by webhook or on WhatsApp.</p></div>`}`;
  $("#view").innerHTML = `${head("Tools", intro)}
    <div class="tabs" role="tablist" aria-label="Kinds of tool">${tabs.map(([k, l, n]) => `<button role="tab" id="tt-${k}" aria-controls="tp-${k}" aria-selected="${k === tab}" class="${k === tab ? "on" : ""}" data-ttab="${k}">${l}<span class="count">${fmtNum(n)}</span></button>`).join("")}</div>
    <div role="tabpanel" id="tp-saved" aria-labelledby="tt-saved" ${tab === "saved" ? "" : "hidden"}>${savedHtml}</div>
    <div role="tabpanel" id="tp-suggested" aria-labelledby="tt-suggested" ${tab === "suggested" ? "" : "hidden"}>${sugHtml}</div>
    <div role="tabpanel" id="tp-generated" aria-labelledby="tt-generated" ${tab === "generated" ? "" : "hidden"}>${genHtml}</div>
    <div role="tabpanel" id="tp-watches" aria-labelledby="tt-watches" ${tab === "watches" ? "" : "hidden"}>${watchHtml}</div>`;
  const show = k => { S.toolTab = k; $$("[data-ttab]").forEach(b => { const on = b.dataset.ttab === k; b.classList.toggle("on", on); b.setAttribute("aria-selected", String(on)); });
    $$("[role=tabpanel]").forEach(p => p.hidden = p.id !== `tp-${k}`); };
  $$("[data-ttab]").forEach(b => b.onclick = () => show(b.dataset.ttab));
  $$("[data-tab-go]").forEach(b => b.onclick = () => show(b.dataset.tabGo));
  $$("[data-view2]").forEach(b => b.onclick = () => go(b.dataset.view2));
  $$("[data-askq]").forEach(b => b.onclick = () => { S.prefill = b.dataset.askq; go("ask"); });
  listPager(".saved-tool-card", {unit: "saved tools"});
  listPager(".suggest-card", {unit: "suggestions"});
  $$("[data-run]").forEach(b => b.onclick = () => guard(async () => {
    const out = $(`#out-${b.dataset.run}`);
    out.innerHTML = skeleton();
    const r = await api("POST", `/api/workspaces/${ws}/tools/${b.dataset.run}/run`);
    out.innerHTML = `<p class="runsummary">${redacted(narrate({result: {rows: r.rows}}))}</p>${tableHtml(r.columns, r.rows)}`; },
    () => { const out = $(`#out-${b.dataset.run}`); if (out) out.innerHTML = `<div class="errbox small">The tool couldn't run. Check its source and try again.</div>`; }));
  $$("[data-edit]").forEach(b => b.onclick = () => editTool(tools.find(t => t.slug === b.dataset.edit), systemTool));
  $$("[data-watch]").forEach(b => b.onclick = () => watchTool(tools.find(t => t.slug === b.dataset.watch)));
  on($("#watches"), "click", "[data-wact]", b => guard(async () => {
    await api("POST", `/api/watches/${b.dataset.wact}/${b.dataset.on === "1" ? "resume" : "pause"}`); S.toolTab = "watches"; viewTools(); }));
  on($("#watches"), "click", "[data-wdel]", async b => { if (await confirmDialog({title: "Delete this watch?", body: "It stops running and its history is removed. The saved tool stays.", action: "Delete watch", danger: true}))
    guard(async () => { await api("DELETE", `/api/watches/${b.dataset.wdel}`); S.toolTab = "watches"; viewTools(); }); });
  $$("[data-sugsave]").forEach(b => b.onclick = async () => { const g = sug[+b.dataset.sugsave];
    const name = await promptDialog({title: "Save as a tool", label: "Name", value: g.name.replace(/[^A-Za-z0-9 _-]/g, "").slice(0, 48) || "Tool", action: "Save tool",
      body: "The team, Claude and Cursor can then run exactly this plan, read-only."});
    if (name) guard(async () => { await api("POST", `/api/workspaces/${ws}/tools`, {name, question: g.question, plan: g.plan}); toast(`Saved “${name}”.`); S.toolTab = "saved"; viewTools(); }); });
  $$("[data-del]").forEach(b => b.onclick = async () => { if (await confirmDialog({title: "Remove this saved tool?", body: "The team, Claude and Cursor can no longer run it. Answers already given are kept.", action: "Remove tool", danger: true})) guard(async () => { await api("DELETE", `/api/workspaces/${ws}/tools/${b.dataset.del}`); viewTools(); }); });
}

/** One line a person can read for a stored plan: what it adds up, grouped and filtered by what, and how many rows. */
function planSummary(p) {
  if (!p || typeof p !== "object") return "";
  const col = c => esc(String(c).split(".").pop());
  const m = (p.metrics || []).map(x => `${esc(x.op === "count" && x.column === "*" ? "count of rows" : `${x.op} of ${col(x.column)}`)}`).join(", ");
  const parts = [m || `rows of ${col(p.table)}`, p.metrics?.length ? `from ${col(p.table)}` : ""];
  if (p.group_by?.length) parts.push(`by ${p.group_by.map(col).join(", ")}`);
  if (p.time_grain) parts.push(`per ${esc(p.time_grain.grain)}`);
  if (p.filters?.length) parts.push(`where ${p.filters.map(f => `${col(f.column)} ${esc(f.op)} ${esc(Array.isArray(f.value) ? f.value.join(", ") : f.value)}`).join(" and ")}`);
  if (p.limit) parts.push(`· up to ${fmtNum(p.limit)} rows`);
  return parts.filter(Boolean).join(" ");
}

/** An owner edits a saved tool: name, question, and its system-tool inputs or its plan. The server checks the plan
 *  against the schema exactly as when it was first saved (read-only, shared tables, no personal columns). */
const WATCH_EVERY = {hourly: "Hourly", daily: "Daily", weekly: "Weekly"};
/** One line for a watch's rule: "Daily · above 10". */
const watchRule = x => `${WATCH_EVERY[x.schedule] || x.schedule} · ${{change: "any change", above: `above ${fmtNum(x.threshold)}`,
  below: `below ${fmtNum(x.threshold)}`, change_pct: `changes by more than ${fmtNum(x.threshold)}%`}[x.condition] || x.condition}`;

/** Watch a saved tool: how often, when to alert, and where (always in the app; a webhook and WhatsApp if chosen). */
function watchTool(t) {
  if (!t) return;
  modal(`<h2>Watch “${esc(t.name)}”</h2><p>LinkIQ re-runs this saved tool with your access at the time and alerts you once each time the condition becomes true.</p>
    <form id="wf"><label for="wn">Name</label><input id="wn" value="${esc(t.name)}" required maxlength="80" autocomplete="off">
      <label for="wevery">How often</label><select id="wevery"><option value="hourly">Hourly</option><option value="daily" selected>Daily</option><option value="weekly">Weekly</option></select>
      <label for="wc">Alert when</label><select id="wc"><option value="above">It goes above</option><option value="below">It goes below</option>
        <option value="change_pct">It changes by more than (%)</option><option value="change">Anything in the answer changes</option></select>
      <div id="wtbox"><label for="wt">Number</label><input id="wt" type="number" step="any" required class="w12"></div>
      <label for="wh">Webhook URL <span class="faint">(optional)</span></label><input id="wh" type="url" placeholder="https://hooks.example.com/linkiq" autocomplete="off" spellcheck="false">
      <label class="inline small"><input type="checkbox" id="wwa"> Also send to my linked WhatsApp number</label>
      <p class="hint">Alerts carry the name, the source and the number, never rows. Numeric conditions need an answer that is one number.</p>
      <p class="errbox small" id="werr" role="alert" hidden></p>
      <div class="foot"><button class="primary" type="submit">Start watching</button><button type="button" data-close>Cancel</button></div></form>`, (bg, close) => {
    const cond = $("#wc", bg), num = $("#wt", bg);
    cond.onchange = () => { const off = cond.value === "change"; $("#wtbox", bg).hidden = off; num.required = !off; };
    $("#wf", bg).onsubmit = e => { e.preventDefault(); const err = $("#werr", bg); err.hidden = true;
      const btn = $("button[type=submit]", bg); btn.disabled = true;
      api("POST", `/api/workspaces/${S.ws}/watches`, {name: $("#wn", bg).value.trim(), tool: t.slug, schedule: $("#wevery", bg).value, condition: cond.value,
        threshold: cond.value === "change" ? null : Number(num.value), webhook: $("#wh", bg).value.trim() || null, whatsapp: $("#wwa", bg).checked})
        .then(r => { close(); toast(`Watching “${r.name}”${r.value == null ? "" : `: now ${fmtNum(r.value)}`}${r.met ? ", already past your line, so you'll hear on the next crossing" : ""}.`); S.toolTab = "watches"; viewTools(); })
        .catch(x => { err.textContent = x.message; err.hidden = false; btn.disabled = false; });
    };
  }, "narrow");
}

function editTool(t, systemTool) {
  if (!t) return;
  const st = systemTool(t), isSys = !!t.plan?.system_tool;
  modal(`<h2>Edit “${esc(t.name)}”</h2><p>The tool keeps its name for Claude and Cursor (<code>${esc(t.slug)}</code>). Changes apply to everyone at once.</p>
    <form id="etf"><label for="etn">Name</label><input id="etn" value="${esc(t.name)}" required maxlength="49" autocomplete="off">
      <label for="etq">The question it answers</label><textarea id="etq" rows="2" maxlength="500" required>${esc(t.question)}</textarea>
      ${isSys ? `<fieldset class="well"><legend class="small">Inputs sent to ${esc(st?.title || t.plan.system_tool)}</legend>${st ? fieldsHtml(st.input_schema, t.plan.arguments || {}, "et") : `<p class="small muted">This tool is no longer offered by the system.</p>`}</fieldset>`
        : `<p class="toolplan small">${icon("code", 13)}<span>${planSummary(t.plan)}</span></p>
          <label for="etl">Most rows to return <span class="faint">(optional)</span></label><input id="etl" type="number" min="1" max="1000" value="${esc(t.plan.limit ?? "")}" class="w9">
          <details><summary>Edit the plan (advanced)</summary><label for="etp">Plan</label><textarea id="etp" class="mono" rows="9" spellcheck="false">${esc(JSON.stringify(t.plan, null, 2))}</textarea>
          <p class="hint">LinkIQ compiles the plan before saving: only shared tables, joins along keys, no personal columns, read-only.</p></details>`}
      <p class="errbox small" id="eterr" role="alert" hidden></p>
      <div class="foot"><button class="primary" type="submit">Save changes</button><button type="button" data-close>Cancel</button></div></form>`, (bg, close) => {
    const planBox = $("#etp", bg), limit = $("#etl", bg);
    limit?.addEventListener("input", () => { try { const p = JSON.parse(planBox.value); if (limit.value) p.limit = +limit.value; else delete p.limit; planBox.value = JSON.stringify(p, null, 2); } catch { /* the plan box has an edit in progress */ } });
    $("#etf", bg).onsubmit = e => { e.preventDefault(); const err = $("#eterr", bg); err.hidden = true;
      let plan;
      try { plan = isSys ? {system_tool: t.plan.system_tool, arguments: st ? readFields(bg) : t.plan.arguments} : JSON.parse(planBox.value); }
      catch { err.textContent = "The plan isn't valid JSON."; err.hidden = false; return; }
      const btn = $("button[type=submit]", bg); btn.disabled = true;
      api("PATCH", `/api/workspaces/${S.ws}/tools/${t.slug}`, {name: $("#etn", bg).value.trim(), question: $("#etq", bg).value.trim(), plan})
        .then(() => { close(); toast("Tool saved."); viewTools(); })
        .catch(x => { err.textContent = x.message; err.hidden = false; btn.disabled = false; });
    };
  }, "wide");
}

function viewTeam() {
  const w = S.wsInfo;
  if (w.role !== "owner") { $("#view").innerHTML = `${head("Members", "")}<div class="card"><p>${w.share ? `${esc(w.label)} is shared with your organization by ${esc(w.share.from)}: you can ask it within their sharing agreement (see Organization).` : `You're an analyst in ${esc(w.label)}: you can ask, search and export.`} Owners manage the team.</p></div>`; return; }
  $("#view").innerHTML = `${head("Members", `Who can use ${esc(w.label)}. Owners connect, share tables, build datasets and invite; analysts ask, search and export. Personal columns stay withheld for everyone.`)}
    <div class="card"><h2>Invite someone</h2>
    <form id="inv" class="row"><label class="sr-only" for="ie">Email</label><input id="ie" name="email" type="email" placeholder="colleague@company.com" required class="grow">
    <label class="sr-only" for="ir">Role</label><select id="ir" name="role"><option value="analyst">Analyst: ask, search, export</option><option value="owner">Owner: also connect, share, build, invite</option></select>
    <button class="primary" type="submit">Create invite link</button></form>
    <p class="hint">LinkIQ makes a one-time link. Send it yourself: it works only when that person signs in with that email.</p><div id="invlink"></div></div>
    <section class="card flush" id="members"><div class="cardhead"><h2>People</h2></div>${tableHtml([
      {key: "email", label: "Person", value: m => m.name || m.email, render: m => `<td>${esc(m.name || m.email)}<div class="xs faint">${esc(m.email)}</div></td>`},
      {key: "role", label: "Role", render: m => `<td>${esc(m.role)}</td>`},
      {key: "scope", label: "Rows they see", sort: false, render: m => `<td class="small cellwrap">${m.role === "owner" ? "All" : `${m.scope ? JSON.parse(m.scope).map(r => `${esc(r.table.split(".").pop())}.${esc(r.column)} in ${esc(r.values.join(", "))}`).join("; ") : "All"} <button class="link" data-scope="${esc(m.email)}">${m.scope ? "Change" : "Limit"}</button>`}</td>`},
      {key: "status", label: "Status", render: m => `<td>${m.status === "active" ? `<span class="pill ok">Active</span>` : `<span class="pill warn">Invited</span>`}</td>`},
      {key: "actions", label: "", sort: false, render: m => actionsCell(m.email !== S.me.email ? `<button class="small ghost danger" data-rmm="${esc(m.email)}">Remove</button>` : "")},
    ], w.members, {flush: true, unit: "people"})}</section>`;
  $("#inv").onsubmit = e => { e.preventDefault(); guard(async () => { const f = Object.fromEntries(new FormData(e.target));
    const r = await api("POST", `/api/workspaces/${S.ws}/members`, f);
    if (r.code) {
      const link = `${location.origin}/#invite=${r.code}`;
      await loadWorkspace(); render();
      $("#invlink").innerHTML = `<div class="okbox">Send this link to ${esc(r.email)}. It's shown once and works only for that email.${codeBlock(link, {id: "il", label: "Copy link"})}</div>`;
    } else { toast(`${f.email} is now ${r.role}.`); await loadWorkspace(); render(); } }); };
  on($("#members"), "click", "[data-scope]", b => scopeModal(b.dataset.scope));
  on($("#members"), "click", "[data-rmm]", async b => { if (!await confirmDialog({title: `Remove ${b.dataset.rmm}?`, body: "They lose access to this workspace straight away. You can invite them again later.", action: "Remove person", danger: true})) return; guard(async () => {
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

// ---------------------------------------------------------------- organization and alliances (F25)
const short = t => esc(String(t).split(".").pop());
const ruleText = r => [!r.tables ? "every shared table" : r.tables.length === 1 ? `${short(r.tables[0])} only` : `${r.tables.length} tables: ${r.tables.map(short).join(", ")}`,
  ...Object.entries(r.columns || {}).map(([t, c]) => `${short(t)}: only ${c.map(esc).join(", ")}`),
  ...(r.rows || []).map(x => `${short(x.table)}.${esc(x.column)} in ${esc(x.values.join(", "))}`),
  r.aggregate_only ? `totals only, groups of ${r.k}+ rows` : "",
  r.aggregate_only && r.dimensions ? `group and filter by ${r.dimensions.map(d => esc(d.split(".").slice(-2).join("."))).join(", ")} only` : ""].filter(Boolean).join(" · ");
const fixedText = f => Object.entries(f || {}).flatMap(([t, a]) => Object.entries(a).map(([k, v]) => `${esc(k)} = ${esc(v)}${Object.keys(f).length > 1 ? ` (${esc(t)})` : ""}`)).join(", ");
const shareText = r => r.tools ? [`${plural(r.tools.length, "tool")}: ${r.tools.map(esc).join(", ")}`, fixedText(r.fixed) ? `always ${fixedText(r.fixed)}` : ""].filter(Boolean).join(" · ") : ruleText(r);
const orgStatus = s => s === "active" ? `<span class="pill ok">Active</span>` : s === "pending" ? `<span class="pill warn">Invited (link not used yet)</span>`
  : s === "requested" ? `<span class="pill warn">Asked to join</span>` : s === "declared" ? `<span class="pill">Admin when they sign in</span>` : `<span class="pill">${esc(s)}</span>`;
const managedPill = on => on ? ` <span class="pill" title="Set by your operator's configuration file: change it there">${icon("lock", 11)}Managed</span>` : "";
const JOIN_TEXT = {off: "Off: only invitations and keys", pending: "Ask to join: an admin approves", auto: "Join at once"};
const keyStatus = k => k.status === "active" ? `<span class="pill ok">Active</span>` : `<span class="pill">${esc(k.status)}</span>`;

function keysHtml(keys, kind) {
  return tableHtml([
    {key: "label", label: "Key", value: k => k.label || k.id, render: k => `<td>${esc(k.label || k.id)}<div class="xs faint">${k.recent.length ? k.recent.slice(0, 3).map(u => `${esc(u.email)} · ${esc(u.outcome)}`).join("<br>") : "not used yet"}</div></td>`},
    {key: "expires", label: "Limits", num: false, render: k => `<td class="small">${k.domain ? `@${esc(k.domain)} only · ` : ""}expires ${esc(new Date(k.expires * 1000).toLocaleDateString())}</td>`},
    {key: "uses", label: "Used", num: true, render: k => `<td class="num">${k.uses} / ${k.max_uses}</td>`},
    {key: "status", label: "Status", render: k => `<td>${keyStatus(k)}</td>`},
    {key: "actions", label: "", sort: false, render: k => actionsCell(k.status === "active" ? `<button class="small ghost danger" data-rkey="${esc(k.id)}">Revoke</button>` : "")},
  ], keys, {flush: true, unit: "keys", empty: `No ${kind} keys yet.`});
}

function keyForm(id, alliance = "") {
  return `<form class="row cardpad" data-mkkey="${esc(alliance)}" id="${id}">
    <label class="sr-only" for="${id}-l">Label</label><input id="${id}-l" name="label" placeholder="Label (who it's for)" class="grow">
    <label class="sr-only" for="${id}-d">Email domain (optional)</label><input id="${id}-d" name="domain" placeholder="Only @domain (optional)">
    <label class="small" for="${id}-u">Uses</label><input id="${id}-u" name="max_uses" type="number" min="1" max="500" value="1" class="w6">
    <label class="small" for="${id}-x">Days</label><input id="${id}-x" name="days" type="number" min="1" max="90" value="7" class="w6">
    <button type="submit">Create key</button></form><div data-keyout="${esc(alliance)}"></div>`;
}

function showKey(el, key, what) {
  el.innerHTML = `<div class="okbox cardpad">Give this key to ${what}. It's shown once: LinkIQ keeps only a fingerprint.${codeBlock(key, {label: "Copy key"})}</div>`;
}

function joinKeyForm() {
  return `<form id="jk" class="row"><label class="sr-only" for="jkv">Join key</label><input id="jkv" placeholder="liq_key_…" required class="grow" autocomplete="off"><button type="submit">Join with a key</button></form>`;
}

function bindJoinKey() {
  $("#jk")?.addEventListener("submit", e => { e.preventDefault(); guard(async () => {
    const r = await api("POST", "/api/join", {key: $("#jkv").value.trim()}); toast(`You joined ${r.label} as ${r.role}.`);
    S.me = await api("GET", "/api/me"); viewOrg(); }); });
}

function inviteLink(el, email, code) {
  const link = `${location.origin}/#invite=${code}`;
  el.innerHTML = `<div class="okbox">Send this link to ${esc(email)}. It's shown once and works only when that email signs in.${codeBlock(link, {label: "Copy link"})}</div>`;
}

function orgAuditHtml(a) {
  return `<div class="grid2"><section class="card flush"><div class="cardhead"><h2>Who queries your sources</h2><p>Questions, queries and exports on sources your organization owns, by organization.</p></div>
    ${tableHtml([
      {key: "org_name", label: "Organization", render: b => `<td>${esc(b.org_name)}${b.org === a.org.id ? ` <span class="faint">(yours)</span>` : ""}</td>`},
      {key: "queries", label: "Queries", num: true}, {key: "refused", label: "Refused", num: true}, {key: "people", label: "People", num: true},
    ], a.by_org, {flush: true, unit: "organizations", empty: "No queries yet."})}</section>
    <section class="card flush"><div class="cardhead"><h2>Superlinked SIE cost per organization</h2><p>Your organization's requests, and other organizations' requests on your sources.</p></div>
    ${tableHtml([
      {key: "org_name", label: "Organization", render: r => `<td>${esc(r.org_name || "–")}${r.workspace ? `<div class="xs faint">on ${esc(r.workspace)}</div>` : ""}</td>`},
      {key: "calls", label: "Calls", num: true}, {key: "credits", label: "Credits", num: true},
      {key: "usd", label: "Cost", num: true, render: r => `<td class="num">$${(r.usd || 0).toFixed(4)}</td>`},
    ], a.costs, {flush: true, unit: "organizations", empty: "No Superlinked SIE calls yet."})}</section></div>
    <section class="card flush"><div class="cardhead"><h2>Recent queries on your sources</h2></div>
    ${tableHtml([
      {key: "created", label: "When", num: false, render: e => `<td class="small muted nowrap">${when(e.created)}</td>`},
      {key: "name", label: "Who", render: e => `<td>${esc(e.name || "–")}<div class="xs faint">${esc(e.org_name || "no organization")}</div></td>`},
      {key: "label", label: "Source", render: e => `<td class="small">${esc(e.label)}</td>`},
      {key: "action", label: "What", render: e => `<td class="small cellwrap"><span class="mono">${esc(e.action)}</span>${e.outcome !== "ok" && e.outcome !== "answer" ? ` · ${esc(e.outcome)}` : ""} <span class="muted">${esc(e.question || "")}${e.via === "token" ? " · via token" : ""}</span></td>`},
    ], a.events.slice(0, 200), {flush: true, unit: "queries", empty: "Nothing yet."})}</section>`;
}

async function viewOrg() {
  loading("Organization");
  const fresh = ticket();
  const o = await guard(() => api("GET", "/api/org")); if (!o || !fresh()) return;
  if (!o.org) {
    $("#view").innerHTML = `${head("Organization", "Allied companies can share one LinkIQ: each owns its sources and decides what the others see.")}
      ${o.requested?.length ? `<div class="note">${icon("clock", 16)}<span>You asked to join ${o.requested.map(r => `<b>${esc(r.name)}</b>`).join(", ")} with your work email. An admin there approves it.</span></div>` : ""}
      <div class="grid2"><div class="card"><h2>Join with a key</h2><p class="muted small">An admin of your company can give you a join key (<code>liq_key_…</code>) instead of an email invitation. Paste it here.</p>${joinKeyForm()}</div>
      <div class="card"><h2>Create your organization</h2><p class="muted small">You become its admin: invite colleagues, form an alliance with other companies, and share sources under rules you set.</p>
      <form id="mko" class="row"><label class="sr-only" for="on">Organization name</label><input id="on" name="name" placeholder="Acme Retail" required class="grow"><button class="primary" type="submit">Create organization</button></form></div></div>`;
    $("#mko").onsubmit = e => { e.preventDefault(); guard(async () => { await api("POST", "/api/orgs", {name: $("#on").value}); S.me = await api("GET", "/api/me"); viewOrg(); }); };
    bindJoinKey();
    return;
  }
  const admin = o.org.role === "admin";
  const aud = admin ? await api("GET", "/api/org/audit").catch(() => null) : null; if (!fresh()) return;
  const mine = S.me.workspaces.filter(w => w.owner);
  const addable = mine.filter(w => !o.sources.some(s => s.workspace === w.id));  // not offered again once it's the org's
  const joinSelect = (d, disabled) => `<label class="sr-only" for="dj-${esc(d.domain)}">How people with @${esc(d.domain)} join</label><select id="dj-${esc(d.domain)}" data-dj="${esc(d.domain)}" ${disabled ? "disabled" : ""}>${Object.entries(JOIN_TEXT).map(([k, t]) => `<option value="${k}" ${d.join === k ? "selected" : ""}>${t}</option>`).join("")}</select>`;
  const allianceSettings = a => `<details class="cardpad"><summary><b>Alliance settings</b> <span class="small muted">partner organizations, email domains, join keys</span></summary>
    ${tableHtml([
      {key: "name", label: "Organization", render: x => `<td>${esc(x.name)}${managedPill(x.managed)}</td>`},
      {key: "domains", label: "Verified email domains", sort: false, render: x => `<td class="small">${(x.domains || []).map(d => `<span class="col">@${esc(d.domain)} · ${esc(JOIN_TEXT[d.join] || d.join)}${managedPill(d.managed)}${d.managed ? "" : ` <button class="link" data-rdom="${esc(a.id)}|${esc(d.domain)}">remove</button>`}</span>`).join(" ") || `<span class="muted">none</span>`}</td>`},
    ], a.orgs, {flush: true, unit: "organizations"})}
    <form class="row" data-adom="${esc(a.id)}"><label class="sr-only" for="ado-${esc(a.id)}">Organization</label><select id="ado-${esc(a.id)}" name="org">${a.orgs.map(x => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("")}</select>
      <label class="sr-only" for="add-${esc(a.id)}">Domain</label><input id="add-${esc(a.id)}" name="domain" placeholder="partner-company.com" required>
      <label class="sr-only" for="adj-${esc(a.id)}">Join policy</label><select id="adj-${esc(a.id)}" name="join">${Object.entries(JOIN_TEXT).map(([k, t]) => `<option value="${k}" ${k === "pending" ? "selected" : ""}>${t}</option>`).join("")}</select>
      <button type="submit">Add domain</button></form>
    <h3>Register a partner organization</h3><p class="small muted">For a company not on LinkIQ yet. People who sign in with its domain join it as you choose; the admin emails become its admins when they sign in.</p>
    <form class="row" data-areg="${esc(a.id)}"><label class="sr-only" for="arn-${esc(a.id)}">Name</label><input id="arn-${esc(a.id)}" name="name" placeholder="Partner name" required>
      <label class="sr-only" for="ard-${esc(a.id)}">Domains</label><input id="ard-${esc(a.id)}" name="domains" placeholder="domains, comma-separated">
      <label class="sr-only" for="ara-${esc(a.id)}">Admin emails</label><input id="ara-${esc(a.id)}" name="admins" placeholder="admin emails, comma-separated" class="grow">
      <label class="sr-only" for="arj-${esc(a.id)}">Join policy</label><select id="arj-${esc(a.id)}" name="join">${Object.entries(JOIN_TEXT).map(([k, t]) => `<option value="${k}" ${k === "pending" ? "selected" : ""}>${t}</option>`).join("")}</select>
      <button type="submit">Register</button></form>
    <h3>Alliance join keys</h3><p class="small muted">Another company's admin pastes one on their Organization page to bring their organization in.</p>
    ${keysHtml(a.keys, "alliance")}${keyForm(`ak-${a.id}`, a.id)}</details>`;
  $("#view").innerHTML = `<div id="orgbody">${head(esc(o.org.name) + managedPill(o.org.managed), admin ? "You're an admin: invite people, form alliances with other companies, and decide what each one sees of your sources. Limits are applied in SQL (and on every system call) for every answer, saved tool, export and MCP call." : "You're a member. Sources other companies share with yours are below; your admins manage the rest.")}
    ${o.config ? `<div class="note">${icon("lock", 16)}<span>Some settings come from your operator's configuration (<code>${esc(o.config)}</code>). They're marked Managed and can only be changed there.</span></div>` : ""}
    ${o.incoming.length ? `<div class="card flush"><div class="cardhead"><h2>Shared with your organization</h2><p class="small muted">Other companies' sources, under their sharing agreements. When several apply, the ones made for your organization replace alliance-wide ones, and every limit of each applies.</p></div>
      ${tableHtml([
        {key: "label", label: "Source"}, {key: "from", label: "From"},
        {key: "rules", label: "What you see", sort: false, render: s => `<td class="small cellwrap">${shareText(s)}${s.combined ? " · combined" : ""}</td>`},
        {key: "actions", label: "", sort: false, render: s => actionsCell(s.can_read ? `<button class="small" data-open="${esc(s.workspace)}">Ask</button>` : "")},
      ], o.incoming, {flush: true, unit: "sources"})}</div>` : ""}
    <div class="grid2">
      <div class="card flush"><div class="cardhead"><h2>People</h2></div>
        ${tableHtml([
          {key: "email", label: "Person", value: m => m.name || m.email, render: m => `<td>${esc(m.name || m.email)}<div class="xs faint">${esc(m.email)}</div></td>`},
          {key: "role", label: "Role", render: m => `<td>${esc(m.role)}${managedPill(m.managed)}</td>`},
          {key: "status", label: "Status", render: m => `<td>${orgStatus(m.status)}</td>`},
          {key: "actions", label: "", sort: false, render: m => actionsCell(`${admin && m.status === "requested" ? `<button class="small" data-appr="${esc(m.email)}">Approve</button>` : ""}${admin && m.email !== S.me.email && !m.managed ? `<button class="small ghost danger" data-rmo="${esc(m.email)}">${m.status === "requested" ? "Decline" : "Remove"}</button>` : ""}`)},
        ], o.members, {flush: true, unit: "people"})}
        ${admin ? `<form id="oinv" class="row cardpad"><label class="sr-only" for="oie">Email</label><input id="oie" name="email" type="email" placeholder="colleague@company.com" required class="grow">
          <label class="sr-only" for="oir">Role</label><select id="oir" name="role"><option value="member">Member</option><option value="admin">Admin</option></select><button class="primary" type="submit">Invite</button></form><div id="oilink" class="cardpad"></div>` : ""}</div>
      <div class="card flush"><div class="cardhead"><h2>Sources your organization owns</h2></div>
        ${tableHtml([
          {key: "label", label: "Source"}, {key: "kind", label: "Kind", render: s => `<td class="small muted">${esc(s.kind)}</td>`},
          {key: "owner", label: "Owner", render: s => `<td class="small muted">${esc(s.owner || "–")}</td>`},
        ], o.sources, {flush: true, unit: "sources", empty: "None yet. Sharing a source adds it."})}
        ${admin && addable.length ? `<form id="osrc" class="row cardpad"><label class="sr-only" for="osw">Source</label><select id="osw" class="grow">${addable.map(w => `<option value="${esc(w.id)}">${esc(w.label)}</option>`).join("")}</select><button type="submit">Add to organization</button></form>` : ""}</div>
    </div>
    ${admin ? `<div class="grid2"><div class="card flush"><div class="cardhead"><h2>Join keys</h2><p class="small muted">Instead of an email invitation: whoever pastes a key joins as a member, within its limits. Every use is recorded.</p></div>
        ${keysHtml(o.keys, "join")}${keyForm("ok-org")}</div>
      <div class="card flush"><div class="cardhead"><h2>Email domains</h2><p class="small muted">Registered by your alliance's admins. Choose how people who sign in with one join.</p></div>
        ${tableHtml([
          {key: "domain", label: "Domain", render: d => `<td>@${esc(d.domain)}${managedPill(d.managed)}</td>`},
          {key: "actions", label: "How people join", sort: false, render: d => actionsCell(joinSelect(d, d.managed))},
        ], o.domains, {flush: true, unit: "domains", empty: "None yet."})}
        <div class="cardpad"><p class="small muted">Joining another alliance? Paste the key its admin gave you.</p>${joinKeyForm()}</div></div></div>` : ""}
    <div class="card flush"><div class="cardhead row"><h2 class="grow">Alliances</h2>${admin ? `<form id="mka" class="row"><label class="sr-only" for="an">Alliance name</label><input id="an" placeholder="Alliance name" required><button type="submit">Create alliance</button></form>` : ""}</div>
      ${o.alliances.length ? o.alliances.map(a => `<div class="cardpad"><h3>${esc(a.name)}${managedPill(a.managed)}${a.admin ? ` <span class="faint small">· you run it</span>` : ""}</h3><div class="cols">${a.orgs.map(x => `<span class="col">${esc(x.name)}${x.managed ? ` ${icon("lock", 11)}` : admin && (x.id === o.org.id || a.created_by_org === o.org.id) ? ` <button class="link" data-leave="${esc(a.id)}|${esc(x.id)}">${x.id === o.org.id ? "leave" : "remove"}</button>` : ""}</span>`).join("")}
        ${a.invites.map(i => `<span class="col"><span class="t">invited</span>${esc(i.email)}</span>`).join("")}</div>
        ${admin ? `<form class="row" data-ainv="${esc(a.id)}"><label class="sr-only" for="ai-${esc(a.id)}">Admin email of another company</label><input id="ai-${esc(a.id)}" type="email" placeholder="admin@partner-company.com" required class="grow"><button type="submit">Invite a company</button></form><div data-alink="${esc(a.id)}"></div>` : ""}
        ${a.admin ? allianceSettings(a) : ""}</div>`).join("")
        : `<p class="muted small cardpad">${admin ? "Create one, then bring in another company with a join key, an invitation to its admin's email, or by registering it with its email domain." : "Your organization isn't in an alliance yet."}</p>`}</div>
    ${admin ? `<div class="card flush"><div class="cardhead row"><h2 class="grow">What you share</h2>${o.alliances.length && mine.length ? `<button class="primary" id="mks">Share a source</button>` : ""}</div>
      ${tableHtml([
        {key: "label", label: "Source"}, {key: "with", label: "With", value: s => s.org_name || s.alliance_name, render: s => `<td>${esc(s.org_name || `all of ${s.alliance_name}`)}</td>`},
        {key: "rules", label: "Rules", sort: false, render: s => `<td class="small cellwrap">${shareText(s.rules)}</td>`},
        {key: "expires", label: "Expires", num: false, render: s => `<td class="small muted nowrap">${s.expires ? esc(new Date(s.expires * 1000).toLocaleDateString()) : "never"}</td>`},
        {key: "status", label: "Status", render: s => `<td>${orgStatus(s.status)}</td>`},
        {key: "actions", label: "", sort: false, render: s => actionsCell(s.status === "active" ? `<button class="small ghost danger" data-rvk="${esc(s.id)}">Stop sharing</button>` : "")},
      ], o.shares, {flush: true, unit: "agreements", empty: "Nothing shared yet."})}</div>` : ""}
    ${aud ? orgAuditHtml(aud) : ""}</div>`;
  const body = $("#orgbody");
  on(body, "click", "[data-open]", b => guard(() => switchTo(b.dataset.open, "ask")));
  $("#oinv")?.addEventListener("submit", e => { e.preventDefault(); guard(async () => { const f = Object.fromEntries(new FormData(e.target));
    const r = await api("POST", "/api/org/members", f); await viewOrg(); if (r.code) inviteLink($("#oilink"), r.email, r.code); else toast(`${r.email} is now ${r.role}.`); }); });
  on(body, "click", "[data-rmo]", async b => { if (await confirmDialog({title: `Remove ${b.dataset.rmo}?`, body: "They leave your organization, and lose what other companies share with it.", action: "Remove person", danger: true}))
    guard(async () => { await api("DELETE", `/api/org/members/${encodeURIComponent(b.dataset.rmo)}`); viewOrg(); }); });
  on(body, "click", "[data-appr]", b => guard(async () => { await api("POST", `/api/org/members/${encodeURIComponent(b.dataset.appr)}/approve`); toast(`${b.dataset.appr} joined.`); viewOrg(); }));
  on(body, "change", "[data-dj]", s => guard(async () => { await api("PATCH", `/api/org/domains/${encodeURIComponent(s.dataset.dj)}`, {join: s.value}); toast("Saved."); }, () => viewOrg()));
  $$("[data-mkkey]").forEach(f => f.onsubmit = e => { e.preventDefault(); const alliance = f.dataset.mkkey; guard(async () => {
    const d = Object.fromEntries(new FormData(f));
    const r = await api("POST", "/api/org/keys", {kind: alliance ? "alliance" : "org", alliance: alliance || null, label: d.label || null, domain: d.domain || null,
      max_uses: Number(d.max_uses) || 1, expires: Date.now() / 1000 + (Number(d.days) || 7) * 86400});
    await viewOrg(); const out = $(`[data-keyout="${CSS.escape(alliance)}"]`);
    if (alliance) out.closest("details").open = true;
    showKey(out, r.key, alliance ? "the admin of the company joining" : "the people joining"); }); });
  on(body, "click", "[data-rkey]", async b => { if (await confirmDialog({title: "Revoke this key?", body: "Nobody can use it any more. People who already joined stay.", action: "Revoke key", danger: true}))
    guard(async () => { await api("DELETE", `/api/keys/${b.dataset.rkey}`); viewOrg(); }); });
  $$("[data-adom]").forEach(f => f.onsubmit = e => { e.preventDefault(); guard(async () => {
    await api("POST", `/api/alliances/${f.dataset.adom}/domains`, Object.fromEntries(new FormData(f))); toast("Domain added."); viewOrg(); }); });
  on(body, "click", "[data-rdom]", b => { const [a, d] = b.dataset.rdom.split("|"); guard(async () => { await api("DELETE", `/api/alliances/${a}/domains/${encodeURIComponent(d)}`); viewOrg(); }); });
  $$("[data-areg]").forEach(f => f.onsubmit = e => { e.preventDefault(); guard(async () => { const d = Object.fromEntries(new FormData(f)), list = v => String(v || "").split(",").map(x => x.trim()).filter(Boolean);
    const r = await api("POST", `/api/alliances/${f.dataset.areg}/orgs`, {name: d.name, domains: list(d.domains), admins: list(d.admins), join: d.join});
    toast(`${r.name} is in the alliance.`); viewOrg(); }); });
  bindJoinKey();
  $("#osrc")?.addEventListener("submit", e => { e.preventDefault(); guard(async () => { await api("POST", "/api/org/sources", {workspace: $("#osw").value}); viewOrg(); }); });
  $("#mka")?.addEventListener("submit", e => { e.preventDefault(); guard(async () => { await api("POST", "/api/alliances", {name: $("#an").value}); viewOrg(); }); });
  $$("[data-ainv]").forEach(f => f.onsubmit = e => { e.preventDefault(); const id = f.dataset.ainv; guard(async () => {
    const r = await api("POST", `/api/alliances/${id}/invites`, {email: $("input", f).value}); await viewOrg(); inviteLink($(`[data-alink="${id}"]`), r.email, r.code); }); });
  $$("[data-leave]").forEach(b => b.onclick = async () => { const [a, org] = b.dataset.leave.split("|");
    if (await confirmDialog({title: org === o.org.id ? "Leave this alliance?" : "Remove this organization?", body: "Sharing between it and the alliance stops at once.", action: org === o.org.id ? "Leave" : "Remove", danger: true}))
      guard(async () => { await api("DELETE", `/api/alliances/${a}/orgs/${org}`); viewOrg(); }); });
  on(body, "click", "[data-rvk]", async b => { if (await confirmDialog({title: "Stop sharing?", body: "Partners lose access straight away, including exports of earlier answers.", action: "Stop sharing", danger: true}))
    guard(async () => { await api("DELETE", `/api/shares/${b.dataset.rvk}`); viewOrg(); }); });
  $("#mks")?.addEventListener("click", () => shareModal(o, mine));
}

function shareModal(o, mine) {
  const targets = o.alliances.flatMap(a => [`<option value="${esc(a.id)}|">Everyone in ${esc(a.name)}</option>`,
    ...a.orgs.filter(x => x.id !== o.org.id).map(x => `<option value="${esc(a.id)}|${esc(x.id)}">${esc(x.name)} only (${esc(a.name)})</option>`)]).join("");
  modal(`<h2>Share a source</h2><p>Partners ask it like any source. These limits are applied in SQL (or on every system call) for every answer, saved tool, export and MCP call; search and whole-table export stay off for them. Personal data stays withheld whatever you choose. An agreement made for one organization replaces the alliance-wide one for it.</p>
    <form id="shf"><label for="shw">Source</label><select id="shw">${mine.map(w => `<option value="${esc(w.id)}" data-kind="${esc(w.kind)}">${esc(w.label)}${w.kind === "system" ? " (system)" : ""}</option>`).join("")}</select>
    <label for="sha">With</label><select id="sha">${targets}</select>
    <div id="shdb"><fieldset><legend class="small">Tables and columns (untick to withhold)</legend><div id="shcols">${spinner()}</div></fieldset>
    <label for="shrc">Only rows where (optional)</label><div class="row"><select id="shrc" class="grow"></select><label for="shrv">is one of</label><input id="shrv" placeholder="values, comma-separated" class="grow"></div>
    <label for="shag"><input type="checkbox" id="shag">Totals only: no row listings, filters only by named values</label>
    <label for="shk">Leave out groups with fewer rows than</label><input id="shk" type="number" min="2" max="1000" value="5" class="w7">
    <label for="shdim">Group and filter only by (optional, totals only)</label><input id="shdim" placeholder="table.column, comma-separated"></div>
    <div id="shsys" hidden><fieldset><legend class="small">Read-only tools to share (tools that change data never are). Fixed inputs are always sent as you set them.</legend><div id="shtools"></div></fieldset></div>
    <label for="she">Expires (optional)</label><input id="she" type="date">
    <div class="foot"><button class="primary" type="submit">Share</button><button type="button" data-close>Cancel</button></div></form>`, bg => {
    const isSystem = () => $("#shw", bg).selectedOptions[0]?.dataset.kind === "system";
    const load = async () => {
      const info = await api("GET", `/api/workspaces/${$("#shw", bg).value}`), sys = info.kind === "system";
      $("#shdb", bg).hidden = sys; $("#shsys", bg).hidden = !sys;
      if (sys) {
        $("#shtools", bg).innerHTML = info.tools.filter(t => t.read_only && t.enabled).map(t => { const props = Object.keys(t.input_schema?.properties || {});
          return `<div class="shtb"><label class="inline"><input type="checkbox" data-tool="${esc(t.name)}">${esc(t.title)} <span class="name">${esc(t.name)}</span></label><details><summary class="small muted">Fixed inputs</summary>
            ${props.length ? `<div class="cols">${props.map(p => `<label class="col">${esc(p)} = <input data-fix="${esc(t.name)}|${esc(p)}" data-ftype="${esc(t.input_schema.properties[p]?.type || "string")}" placeholder="partner's choice" class="w10"></label>`).join("")}</div>` : `<p class="xs faint">No inputs.</p>`}</details></div>`; }).join("")
          || `<p class="small muted">No read-only tools are switched on.</p>`;
        return;
      }
      $("#shcols", bg).innerHTML = info.tables.map(t => `<div class="shtb"><label class="inline"><input type="checkbox" data-tb="${esc(t.table)}" checked>${esc(t.table)}</label><details><summary class="small muted" aria-label="Columns of ${esc(t.table)}">Columns</summary><div class="cols">${t.columns.map(c => c.withheld
        ? `<span class="col withheld">${icon("eye-off", 11)}${esc(c.name)}</span>` : `<label class="col"><input type="checkbox" data-cl="${esc(t.table)}|${esc(c.name)}" checked>${esc(c.name)}</label>`).join("")}</div></details></div>`).join("");
      $("#shrc", bg).innerHTML = `<option value="">Every row</option>` + info.tables.flatMap(t => t.columns.filter(c => !c.withheld).map(c => `<option value="${esc(t.table)}|${esc(c.name)}">${short(t.table)} · ${esc(c.name)}</option>`)).join("");
    };
    $("#shw", bg).onchange = () => guard(load); guard(load);
    $("#shf", bg).onsubmit = e => { e.preventDefault(); guard(async () => {
      const [alliance, org] = $("#sha", bg).value.split("|"), base = {workspace: $("#shw", bg).value, alliance, org: org || null, expires: $("#she", bg).value || null};
      if (isSystem()) {
        const tools = $$("[data-tool]", bg).filter(x => x.checked).map(x => x.dataset.tool), fixed = {};
        for (const i of $$("[data-fix]", bg)) { const [t, p] = i.dataset.fix.split("|"); const v = i.value.trim();
          const type = i.dataset.ftype;
          if (v && tools.includes(t)) (fixed[t] ||= {})[p] = type === "integer" || type === "number" ? Number(v) : type === "boolean" ? v === "true" : v; }
        await api("POST", "/api/shares", {...base, tools, fixed});
      } else {
        const tables = $$("[data-tb]", bg).filter(x => x.checked).map(x => x.dataset.tb), columns = {};
        for (const t of tables) { const boxes = $$("[data-cl]", bg).filter(b => b.dataset.cl.startsWith(`${t}|`)), on = boxes.filter(b => b.checked);
          if (on.length < boxes.length) columns[t] = on.map(b => b.dataset.cl.split("|")[1]); }
        const rc = $("#shrc", bg).value, values = $("#shrv", bg).value.split(",").map(v => v.trim()).filter(Boolean);
        const dims = $("#shdim", bg).value.split(",").map(v => v.trim()).filter(Boolean);
        await api("POST", "/api/shares", {...base, tables, columns,
          rows: rc && values.length ? [{table: rc.split("|")[0], column: rc.split("|")[1], values}] : [],
          aggregate_only: $("#shag", bg).checked, k: Number($("#shk", bg).value) || 5, dimensions: $("#shag", bg).checked && dims.length ? dims : null});
      }
      bg.remove(); toast("Shared. Partners see it on their next request."); viewOrg(); }); };
  });
}

// ---------------------------------------------------------------- analytics
const PLANNER_LABEL = {rules: "Rules", llm: "Small LLM", memory: "Reused plan", slots: "Slots", tool: "System tool",
  glossary: "Glossary", orchestrator: "Cross-source", choice: "Chosen reading"};
const OUTCOME_TONE = {answer: 1, clarify: 2, refusal: 3, confirm: 0, unlock: 4, error: 3, other: 4};
const prettyAction = action => String(action).replace(/[._-]+/g, " ").replace(/^./, c => c.toUpperCase());

async function viewAnalytics() {
  const days = S.analyticsDays || 14;
  const controls = `<div class="row analytics-controls"><label class="sr-only" for="arange">Analytics period</label>
    <select id="arange" aria-label="Analytics period">${[7, 14, 30, 90].map(d => `<option value="${d}" ${d === days ? "selected" : ""}>Last ${d} days</option>`).join("")}</select>
    <button id="anrefresh" title="Refresh analytics">Refresh</button>
    <button id="anexport">Export CSV</button></div>`;
  const intro = `How ${esc(current()?.label || "this source")} is used, what gets answered and where time goes.`;
  loading("Analytics", intro, controls);
  const fresh = ticket(), ws = S.ws;
  const a = await guard(() => api("GET", `/api/workspaces/${ws}/analytics?days=${days}`));
  if (!a) { if (fresh() && S.ws === ws) loadError("Analytics", "Usage analytics couldn't be read.", viewAnalytics); return; }
  if (!fresh() || S.ws !== ws) return;
  const t = a.totals;
  const scopeText = a.scope === "workspace" ? "Workspace totals" : "Your activity";
  const outcomes = a.outcomes.filter(o => o.value > 0).map(o => ({...o, tone: OUTCOME_TONE[o.key] ?? 4}));
  const trend = t.questions ? lineChart(a.daily, {
    x: "label",
    series: [{key: "questions", label: "Questions", tone: "accent"}, {key: "answered", label: "Answered", tone: "ok"}],
    title: "Questions and answers",
    description: `${plural(t.questions,"question")} in ${days} days. LinkIQ answered ${fmtNum(t.answered)}.`,
  }) : emptyChart("Ask a question to start measuring this source.");
  const outcomeChart = t.questions ? donutChart(outcomes, {
    title: "Outcomes",
    description: `${t.answer_rate}% answered. ${fmtNum(t.asked_back)} asked back, ${fmtNum(t.refused)} refused and ${fmtNum(t.errors)} could not run.`,
  }) : emptyChart("No outcomes recorded in this period.");
  const sourceChart = a.sources.length ? barChart(a.sources, {
    title: "Most-used sources", description: "Tables and tools cited by answers in this period.",
  }) : emptyChart("No sources cited in this period.");
  const plannerChart = a.planners.length ? barChart(a.planners.map(p => ({...p, label: PLANNER_LABEL[p.label] || human(p.label)})), {
    title: "How answers were planned", description: "The planning path used for each answered question.",
  }) : emptyChart("No answered questions to break down yet.");
  const latencyChart = t.answered ? lineChart(a.daily, {
    x: "label",
    series: [{key: "median_ms", label: "Median response (ms)", tone: "accent"}],
    title: "Response time",
    description: `Median ${fmtNum(t.median_ms)} ms and p95 ${fmtNum(t.p95_ms)} ms across ${fmtNum(t.answered)} answered questions. Days without an answer are zero.`,
    format: v => `${fmtNum(Math.round(v))} ms`,
  }) : emptyChart("Response times appear after the first answered question.");
  const actionChart = a.actions.length ? barChart(a.actions.map(x => ({...x, label: prettyAction(x.label)})), {
    title: "Recorded activity", description: "Audited actions in this source, including questions, search, exports and changes.", maxItems: 8,
  }) : emptyChart("No audited actions in this period.");
  $("#view").innerHTML = `${head("Analytics", intro, controls)}
    <div class="analytics-meta"><span>${scopeText}, last ${days} days</span>
      <span class="sep"></span><span>Counted from stored answers and the audit log, nothing sampled</span></div>
    <div class="facts analytics-facts">
      <div><b>${fmtNum(t.questions)}</b><span>${t.questions===1?"question":"questions"}</span></div>
      <div><b>${t.answer_rate}%</b><span>answered · ${fmtNum(t.answered)}</span></div>
      <div><b>${fmtNum(t.asked_back)}</b><span>asked back · ${fmtNum(t.refused)} refused</span></div>
      <div><b>${fmtNum(t.median_ms)}<small> ms</small></b><span>median · p95 ${fmtNum(t.p95_ms)} ms</span></div>
    </div>
    ${t.questions ? `<div class="analytics-main"><div class="card chart-card">${trend}</div><div class="card chart-card">${outcomeChart}</div></div>
    <div class="grid2 analytics-secondary"><div class="card chart-card">${sourceChart}</div><div class="card chart-card">${plannerChart}</div></div>
    <div class="grid2 analytics-secondary"><div class="card chart-card">${latencyChart}</div><div class="card chart-card">${actionChart}</div></div>`
    : `<div class="card empty"><h2>No questions in the last ${days} days</h2><p class="muted">Ask a question to see volume, outcomes, source use and response times here. Nothing is sampled or estimated.</p>
      <div class="actions"><button class="primary" data-analytics-ask>Ask a question</button></div></div>`}`;
  $("#arange").onchange = e => { S.analyticsDays = +e.target.value; viewAnalytics(); };
  $("#anrefresh").onclick = () => viewAnalytics();
  $("#anexport").onclick = () => downloadRows({columns: ["date", "questions", "answered", "other", "median_ms"],
    rows: a.daily, question: `linkiq-analytics-${days}-days`});
  $$("[data-analytics-ask]").forEach(b => b.onclick = () => go("ask"));
}

async function viewActivity() {
  const intro = S.wsInfo.role === "owner" ? "Everything anyone did in this workspace. Questions from Claude or Cursor say “via token”." : "What you did in this workspace.";
  const viewAnalyticsBtn = `<button id="anlink">View analytics</button>`;
  loading("Activity", intro, viewAnalyticsBtn);
  const fresh = ticket();
  const rows = await guard(() => api("GET", `/api/workspaces/${S.ws}/activity`));
  if (!rows) { if (fresh()) loadError("Activity", "The activity log couldn't be read.", viewActivity); return; }
  if (!fresh()) return;
  const groups = S.wsInfo.role === "owner" ? await api("GET", `/api/workspaces/${S.ws}/insights`).catch(() => null) : null;
  const chain = S.wsInfo.role === "owner" ? await api("GET", `/api/workspaces/${S.ws}/decisions/verify`).catch(() => null) : null;
  if (!fresh()) return;
  const outcomeClass = o => ({ok: "ok", answer: "ok", right: "ok", error: "bad", wrong: "bad", failed: "bad", blocked: "warn", refusal: "warn"})[o] || "";
  $("#view").innerHTML = `${head("Activity", intro, viewAnalyticsBtn)}
    ${groups?.groups?.length ? `<section class="card flush"><div class="cardhead"><h2>Question themes</h2>
      <p>Questions grouped by meaning. A low answered share means people need something LinkIQ can't plan yet: share a table or save a tool.</p></div>
      ${tableHtml([
        {key: "label", label: "Theme"},
        {key: "count", label: "Asked", num: true},
        {key: "answered", label: "Answered", num: true, render: g => `<td class="num">${fmtNum(g.answered)} / ${fmtNum(g.count)}</td>`},
        {key: "examples", label: "Examples", sort: false, render: g => `<td class="small muted cellwrap">${g.examples.map(esc).join(" · ")}</td>`},
      ], groups.groups, {flush: true, unit: "themes"})}</section>` : ""}
    ${chain ? `<section class="card"><div class="cardhead"><h2>Decision records</h2>
      <p>${plural(chain.records, "record")} of answers, refusals, tool calls, approvals and alerts: plans, SQL and hashes, never rows. ${chain.ok ? "The hash chain verifies." : `<b class="bad-text">The hash chain breaks at record ${esc(chain.broken_at)}.</b>`}</p></div>
      <form class="row toolbar" id="dform"><label for="dfrom">From</label><input id="dfrom" type="date"><label for="dto">To</label><input id="dto" type="date">
        <button type="submit">Export JSONL</button></form></section>` : ""}
    <section class="card flush"><div class="cardhead"><h2>Events</h2></div><div class="row filterbar">
      <label class="sr-only" for="af">Filter activity</label><input id="af" type="search" class="grow" placeholder="Filter by person, action or question" autocomplete="off">
      <label class="sr-only" for="ao">Outcome</label><select id="ao"><option value="">Any outcome</option>${[...new Set(rows.map(r => r.outcome))].map(o => `<option>${esc(o)}</option>`).join("")}</select>
      <span class="small muted num" id="ac" aria-live="polite"></span></div><div id="atable"></div></section>`;
  const act = rows.map(r => { let d = {}; try { d = JSON.parse(r.detail || "{}"); } catch { /* malformed legacy detail stays visible as an event */ }
    return {...r, text: `${d.question || d.query || d.table || d.email || d.name || d.tool || ""}${d.via === "token" ? " · via token" : ""}${d.ms ? ` · ${d.ms} ms` : ""}`}; });
  const cols = [
    {key: "created", label: "When", num: false, value: r => r.created, render: r => `<td class="small muted nowrap">${when(r.created)}</td>`},
    {key: "actor", label: "Who", render: r => `<td>${esc(r.actor || "–")}</td>`},
    {key: "action", label: "What", render: r => `<td><span class="mono small">${esc(r.action)}</span></td>`},
    {key: "outcome", label: "Outcome", render: r => `<td>${r.outcome === "ok" ? `<span class="faint">ok</span>` : `<span class="pill ${outcomeClass(r.outcome)}">${esc(r.outcome)}</span>`}</td>`},
    {key: "text", label: "Detail", render: r => `<td class="small muted cellwrap">${esc(r.text)}</td>`},
  ];
  const draw = () => {
    const q = $("#af").value.trim().toLowerCase(), o = $("#ao").value;
    const shown = act.filter(r => (!o || r.outcome === o) && (!q || `${r.actor} ${r.action} ${r.text}`.toLowerCase().includes(q)));
    $("#ac").textContent = shown.length === act.length ? plural(act.length, "event") : `${fmtNum(shown.length)} of ${plural(act.length, "event")}`;
    $("#atable").innerHTML = tableHtml(cols, shown, {flush: true, unit: "events", empty: q || o ? "Nothing matches the filter." : "No activity yet."});
  };
  $("#af").oninput = draw; $("#ao").onchange = draw; draw();
  $("#anlink").onclick = () => go("analytics");
  $("#dform")?.addEventListener("submit", e => { e.preventDefault(); download(`/api/workspaces/${S.ws}/decisions/export?start=${$("#dfrom").value}&end=${$("#dto").value}`); });
}

// ---------------------------------------------------------------- models, AI clients, how it works
async function viewModels() {
  loading("Models");
  const fresh = ticket();
  const [m, c, b] = await guard(() => Promise.all([api("GET", "/api/models"), api("GET", "/api/costs"), api("GET", "/api/budgets").catch(() => null)])) || [];
  if (!m) { if (fresh()) loadError("Models", "Model and cost data couldn't be read.", viewModels); return; }
  if (!fresh()) return;
  const lat = m.latency || {};
  const latencyRows = Object.entries(lat).map(([k, v]) => ({label: k, value: v.p95, p50: v.p50, calls: v.calls}));
  const costRows = c ? Object.entries(c.by_feature).map(([k, v]) => ({label: k, value: v.calls, cost: v.usd})) : [];
  const roles = tableHtml([{key: "role", label: "Role"}, {key: "model", label: "Model", render: r => `<td class="mono small">${esc(r.model)}</td>`},
    {key: "use", label: "Used for", sort: false, render: r => `<td class="small cellwrap">${esc(r.use)}</td>`}], m.roles, {flush: true, unit: "models"});
  const latency = tableHtml([{key: "label", label: "Call"}, {key: "calls", label: "Count", num: true},
    {key: "p50", label: "p50", num: true, render: r => `<td class="num">${fmtNum(r.p50)} ms</td>`},
    {key: "value", label: "p95", num: true, render: r => `<td class="num">${fmtNum(r.value)} ms</td>`}], latencyRows, {flush: true, unit: "calls", empty: "No calls yet."});
  const costs = c && tableHtml([{key: "label", label: "Feature"}, {key: "calls", label: "Calls", num: true}, {key: "credits", label: "Credits", num: true},
    {key: "cost", label: "Cost", num: true, render: r => `<td class="num">$${r.cost.toFixed(4)}</td>`},
    {key: "per", label: "Per call", num: true, render: r => `<td class="num">$${r.per.toFixed(6)}</td>`}],
    Object.entries(c.by_feature).map(([k, v]) => ({label: k, calls: v.calls, credits: v.credits, cost: v.usd, per: v.usd_per_call})), {flush: true, unit: "features", empty: "No calls yet."});
  $("#view").innerHTML = `${head("Models", `${m.mode === "cloud" ? "Every model runs on Superlinked SIE Cloud: nothing is downloaded." : "Every model LinkIQ uses runs on your machine."} Server ${m.up ? "up" : "down"} · generation ${m.generation_up ? "up" : "down"} · ${m.available} models available, ${m.loaded.length} loaded.`,
      `<button class="primary" id="warm">Warm up every model</button>`)}<p id="wres" class="small muted" aria-live="polite"></p>
    <div class="grid2"><div class="card chart-card">${latencyRows.length ? barChart(latencyRows, {
      title: "Slowest model calls", description: "p95 latency by model role since the server started.",
      format: v => `${fmtNum(v)} ms`, maxItems: 6,
    }) : emptyChart("No model calls since the server started.")}</div>
    ${c ? `<div class="card chart-card">${costRows.length ? barChart(costRows, {
      title: "Model calls by feature", description: "Calls since the server started.", maxItems: 6,
    }) : emptyChart("No model calls billed since the server started.")}</div>` : ""}</div>
    <section class="card flush"><div class="cardhead"><h2>Roles</h2></div>${roles}</section>
    <section class="card flush"><div class="cardhead"><h2>Latency since start</h2></div>${latency}</section>
    ${c ? `<section class="card flush"><div class="cardhead"><h2>Cost since start</h2><p>${c.mode === "cloud" ? `SIE Cloud${c.balance ? ` · balance $${c.balance.available_usd}` : ""}` : "Local models: no per-call cost"} · total ${fmtNum(c.calls)} calls, ${fmtNum(c.credits)} credits, $${c.usd.toFixed(4)}</p></div>${costs}</section>` : ""}
    ${budgetCard(b)}`;
  $$("[data-budget]").forEach(f => f.onsubmit = e => { e.preventDefault();
    const v = f.elements.cap.value.trim(), body = JSON.parse(f.dataset.budget);
    guard(async () => { await api("PUT", "/api/budgets", {...body, cap: v === "" ? null : Number(v)}); toast(v === "" ? "Cap removed." : "Daily cap saved."); viewModels(); }); });
  $("#warm").onclick = () => guard(async () => { $("#warm").disabled = true; $("#wres").innerHTML = spinner("Loading models…");
    const r = await api("POST", "/api/models/warm");
    $("#wres").textContent = Object.entries(r).map(([k, v]) => `${k} ${typeof v === "number" ? v + " ms" : v}`).join(" · "); },
    () => { $("#wres").textContent = "Warm-up failed."; }).finally(() => { const b = $("#warm"); if (b) b.disabled = false; });
}

// F37: today's (UTC) model credits against the daily cap, for the workspaces you own, their members and your org.
function budgetCard(b) {
  if (!b || (!Object.keys(b.workspaces).length && !b.org)) return "";
  const label = id => (S.me.workspaces.find(w => w.id === id) || {}).label || id;
  const row = (name, line, scope, sub = false) => `<tr><td${sub ? ' class="small subrow"' : ""}>${esc(name)}</td>
    <td class="num">${fmtNum(line.spent)}</td><td class="num">${line.cap == null ? "no cap" : fmtNum(line.cap)}</td>
    <td>${line.reached ? `<span class="pill warn">Cap reached: no models</span>` : line.cap != null && line.spent >= line.cap * 0.8 ? `<span class="pill warn">Over 80%</span>` : `<span class="pill ok">Models on</span>`}</td>
    <td class="cellact"><form class="row capform" data-budget='${esc(JSON.stringify(scope))}'><label class="sr-only" for="bc-${esc(JSON.stringify(scope))}">Daily cap for ${esc(name)} (credits)</label>
      <input id="bc-${esc(JSON.stringify(scope))}" name="cap" type="number" min="0" step="any" inputmode="decimal" placeholder="no cap" value="${line.cap ?? ""}" class="w8">
      <button class="small" type="submit">Save</button></form></td></tr>`;
  const rows = Object.entries(b.workspaces).map(([ws, line]) => row(label(ws), line, {workspace: ws})
    + Object.entries(line.members).map(([email, m]) => row(email, m, {workspace: ws, email}, true)).join("")).join("");
  return `<section class="card flush"><div class="cardhead"><h2>Daily model budget</h2><p>Credits today (${esc(b.day)}, UTC). At the cap, that scope answers without models (rules, plan memory, asking back) until midnight UTC; owners are alerted at 80% and 100%.</p></div>
    <div class="dtable flush"><div class="tablewrap"><table><thead><tr><th>Scope</th><th class="num">Spent</th><th class="num">Cap</th><th>Status</th><th class="cellact">Daily cap (credits)</th></tr></thead><tbody>
    ${b.org ? row(`${b.org.name} (organization)`, b.org, {org: true}) : ""}${rows}</tbody></table></div></div></section>`;
}

async function viewAI() {
  const fresh = ticket(), title = "Claude & Cursor";
  const intro = "An MCP server and a personal token that can only read: Claude or Cursor sees exactly what you can see, runs only read-only system tools, and every question shows in Activity.";
  const create = `<button class="primary" id="mk">Create a token</button>`;
  loading(title, intro, create);
  const [toks, wa, sk] = await Promise.all([guard(() => api("GET", "/api/tokens")), api("GET", "/api/whatsapp").catch(() => null), api("GET", "/api/slack").catch(() => null)]);
  if (!toks) { if (fresh()) loadError(title, "Your tokens couldn't be read.", viewAI); return; }
  if (!fresh()) return;
  const cfg = tok => JSON.stringify({mcpServers: {linkiq: {command: "/ABSOLUTE/PATH/TO/LinkIQ/.venv/bin/python", args: ["-m", "linkiq.mcp_server"],
    env: {LINKIQ_URL: location.origin, LINKIQ_TOKEN: tok}}}}, null, 2);
  const channel = (id, name, how, linked) => `<section class="card"><div class="cardhead"><h2>Ask from ${name}</h2><p>${how}</p></div>
      <p class="small muted">${linked}</p><div id="${id}code"></div><div class="actions"><button id="${id}mk">Create a ${name} code</button></div></section>`;
  $("#view").innerHTML = `${head(title, intro, create)}
    <div id="tk"></div>
    <section class="card flush" id="tokens"><div class="cardhead"><h2>Your tokens</h2></div>${tableHtml([
      {key: "label", label: "Token"},
      {key: "created", label: "Created", num: false, render: t => `<td class="small muted nowrap">${when(t.created)}</td>`},
      {key: "actions", label: "", sort: false, render: t => actionsCell(`<button class="small ghost danger" data-rv="${t.id}">Revoke</button>`)},
    ], toks, {flush: true, unit: "tokens", empty: "No tokens yet."})}</section>
    <section class="card"><div class="cardhead"><h2>The tools Claude and Cursor get</h2><p>Fixed tools, plus one per shared table, saved tool and read-only system tool (see Tools, For Claude &amp; Cursor).</p></div>
      <div class="cols">${["workspaces", "describe", "ask", "search", "find_columns", "match_values", "suggest_questions", "saved_tools", "run_saved_tool", "system_tools", "call_system_tool", "ask_anything", "refresh_tools", "export_answer", "report_wrong"].map(n => `<span class="col">${n}</span>`).join("")}</div></section>
    ${wa ? channel("wa", "WhatsApp", "Create a one-time code (valid 10 minutes) and send <code>link CODE</code> to LinkIQ's WhatsApp number. The number can then ask what you can see, read-only. Send <code>unlink</code> to disconnect it.",
      wa.links.length ? `Linked: ${wa.links.map(l => esc(l.phone)).join(", ")}` : "No number linked yet.") : ""}
    ${sk ? channel("sk", "Slack", "Create a one-time code (valid 10 minutes) and send <code>link CODE</code> to the LinkIQ app in a Slack direct message. Your Slack account can then ask what you can see, read-only, in direct messages or by mentioning the app; answers come in a thread. Send <code>unlink</code> to disconnect it.",
      sk.links.length ? `Linked: ${sk.links.map(l => esc(l.user)).join(", ")}` : "No Slack account linked yet.") : ""}`;
  if ($("#wamk")) $("#wamk").onclick = () => guard(async () => {
    const r = await api("POST", "/api/whatsapp/code");
    $("#wacode").innerHTML = `<div class="okbox">Send this from WhatsApp within 10 minutes: <code>link ${esc(r.code)}</code></div>`;
  });
  if ($("#skmk")) $("#skmk").onclick = () => guard(async () => {
    const r = await api("POST", "/api/slack/code");
    $("#skcode").innerHTML = `<div class="okbox">Send this to the LinkIQ app in a Slack direct message within 10 minutes: <code>link ${esc(r.code)}</code></div>`;
  });
  $("#mk").onclick = () => guard(async () => {
    const r = await api("POST", "/api/tokens", {label: "MCP client"});
    $("#tk").innerHTML = `<section class="card"><div class="okbox">Copy it now: it's shown once. It can read and ask; it can't change anything.</div>
      <p class="small">Add this to Claude Desktop (<code>claude_desktop_config.json</code>) or Cursor (<code>.cursor/mcp.json</code>):</p>${codeBlock(cfg(r.token), {id: "cfg", label: "Copy config"})}
      <p class="small">Claude Code: <code>claude mcp add linkiq -e LINKIQ_URL=${esc(location.origin)} -e LINKIQ_TOKEN=… -- .venv/bin/python -m linkiq.mcp_server</code></p></section>`;
  });
  on($("#tokens"), "click", "[data-rv]", async b => { if (await confirmDialog({title: "Revoke this token?", body: "Claude, Cursor or anything else using it stops working at once. This can't be undone; create a new token if you need one.", action: "Revoke token", danger: true}))
    guard(async () => { await api("DELETE", `/api/tokens/${b.dataset.rv}`); viewAI(); }); });
}

function viewGuide() {
  $("#view").innerHTML = `${head("Guide", `Every feature of LinkIQ and how to use it. The models behind it run on <a href="https://superlinked.com/" rel="noopener">Superlinked SIE</a>; this page is also public at <a href="/guide">/guide</a>.`)}${guideHtml()}`;
  mountGuide($("#view"));
}

boot();
