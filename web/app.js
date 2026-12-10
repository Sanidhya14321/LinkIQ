import { narrate, fmtNum } from "./narrate.js";

const $ = (s, el = document) => el.querySelector(s);
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const human = k => String(k).replace(/_/g, " ");
const S = { me: null, ws: localStorage.getItem("linkiq:ws"), view: "ask", conv: null, thread: [], convs: [], busy: false,
            style: localStorage.getItem("linkiq:answerStyle") || "text", suggestions: [], wsInfo: null };

async function api(method, path, body) {
  const r = await fetch(path, { method, headers: body ? {"Content-Type": "application/json"} : {}, body: body ? JSON.stringify(body) : undefined });
  const isJson = (r.headers.get("content-type") || "").includes("json");
  const data = isJson ? await r.json() : await r.text();
  if (!r.ok) { const e = new Error(data?.error?.message || `Request failed (${r.status})`); e.code = data?.error?.code; e.status = r.status; throw e; }
  return data;
}
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.classList.add("on"); clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("on"), 3200); }
async function guard(fn) { try { return await fn(); } catch (e) { toast(e.message); if (e.status === 401) boot(); } }

function modal(html, onMount) {
  const bg = document.createElement("div"); bg.className = "modal-bg";
  bg.innerHTML = `<div class="modal">${html}</div>`;
  bg.addEventListener("click", e => { if (e.target === bg || e.target.closest("[data-close]")) bg.remove(); });
  document.body.append(bg); onMount?.(bg); return bg;
}

// ---------------------------------------------------------------- boot / auth
async function boot() {
  const invite = (location.hash.match(/^#invite=(liq_inv_[\w-]+)/) || [])[1];
  if (invite) sessionStorage.setItem("linkiq:invite", invite);
  try { S.me = await api("GET", "/api/me"); } catch { S.me = null; }
  if (!S.me) return renderAuth(location.hash === "#login" ? "login" : "signup");
  const code = sessionStorage.getItem("linkiq:invite");
  if (code) {
    sessionStorage.removeItem("linkiq:invite"); history.replaceState(null, "", location.pathname);
    await guard(async () => { const r = await api("POST", "/api/invites/accept", {code}); toast(`You joined ${r.label} as ${r.role}.`);
      S.ws = r.workspace; S.me = await api("GET", "/api/me"); });
  }
  const ids = S.me.workspaces.map(w => w.id);
  if (!ids.includes(S.ws)) S.ws = ids[0] || null;
  await loadWorkspace();
  render();
}

function renderAuth(mode) {
  $("#root").innerHTML = `<div class="auth">
    <div class="brand"><span class="dot"></span>LinkIQ</div>
    <h1>${mode === "signup" ? "Create your account" : "Welcome back"}</h1>
    <p class="muted small">Ask your databases in plain English. Small models on Superlinked SIE, running on your machine.</p>
    <form id="auth">
      ${mode === "signup" ? `<label for="n">Your name</label><input id="n" name="name" autocomplete="name" required>` : ""}
      <label for="e">Work email</label><input id="e" name="email" type="email" autocomplete="email" required>
      <label for="p">Password</label><input id="p" name="password" type="password" minlength="8" autocomplete="${mode === "signup" ? "new-password" : "current-password"}" required>
      <button class="primary" type="submit">${mode === "signup" ? "Create account" : "Sign in"}</button>
    </form>
    <p class="small muted" style="margin-top:14px">${mode === "signup" ? `Have an account? <a href="#login" id="sw">Sign in</a>` : `New here? <a href="#signup" id="sw">Create an account</a>`}</p>
  </div>`;
  $("#sw").onclick = e => { e.preventDefault(); location.hash = mode === "signup" ? "login" : "signup"; renderAuth(mode === "signup" ? "login" : "signup"); };
  $("#auth").onsubmit = e => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target));
    guard(async () => { await api("POST", mode === "signup" ? "/api/signup" : "/api/login", f); S.view = "ask"; await boot(); });
  };
}

async function loadWorkspace() {
  S.wsInfo = null; S.suggestions = [];
  if (S.ws) {
    localStorage.setItem("linkiq:ws", S.ws);
    [S.wsInfo, S.convs] = await Promise.all([api("GET", `/api/workspaces/${S.ws}`), api("GET", `/api/conversations?ws=${S.ws}`)]);
    api("GET", `/api/workspaces/${S.ws}/suggestions`).then(s => { S.suggestions = s; if (S.view === "ask" && !S.thread.length) render(); }).catch(() => {});
  } else S.convs = [];
}

// ---------------------------------------------------------------- shell
const VIEWS = [["ask", "Ask"], ["search", "Search"], ["data", "Data"], ["datasets", "Datasets"], ["tools", "Saved tools"],
               ["team", "Team"], ["activity", "Activity"], ["models", "Models"], ["ai", "Use in Claude / Cursor"], ["how", "How it works"]];

function render() {
  const me = S.me, ws = me.workspaces.find(w => w.id === S.ws);
  const sie = me.sie;
  $("#root").innerHTML = `<div class="shell">
    <aside class="side">
      <div class="brand"><span class="dot"></span>LinkIQ</div>
      <button class="primary" id="newconn">+ Connect</button>
      <nav class="nav">${VIEWS.map(([k, l]) => `<button data-view="${k}" class="${S.view === k ? "on" : ""}">${l}</button>`).join("")}</nav>
      ${S.ws ? `<div><h4>Conversations</h4><div class="nav convs">
        <button data-newconv>+ New conversation</button>
        ${S.convs.slice(0, 30).map(c => `<button data-conv="${c.id}" class="${S.conv === c.id ? "on" : ""}" title="${esc(c.title)}">${c.pinned ? "📌 " : ""}${esc(c.title)}</button>`).join("")}
      </div></div>` : ""}
      <div class="foot">
        <div><span class="pill ${sie.up ? "ok" : "off"}">SIE ${sie.up ? "on" : "off"}</span> <span class="pill ${sie.generation_up ? "ok" : "off"}">LLM ${sie.generation_up ? "on" : "off"}</span></div>
        <p style="margin-top:8px">${esc(me.name)} · <button class="link" id="out">Sign out</button></p>
      </div>
    </aside>
    <main>
      <div class="top">
        ${me.workspaces.length ? `<select id="ws" aria-label="Workspace">${me.workspaces.map(w => `<option value="${w.id}" ${w.id === S.ws ? "selected" : ""}>${esc(w.label)}${w.kind === "dataset" ? " (dataset)" : w.kind === "system" ? " (system)" : ""} · ${w.role}</option>`).join("")}</select>` : ""}
        <div class="grow"></div>
        ${ws ? `<span class="muted small">${ws.kind === "system" ? `${ws.tools} tool${ws.tools === 1 ? "" : "s"} on` : `${ws.tables} shared table${ws.tables === 1 ? "" : "s"}`}</span>` : ""}
      </div>
      <div id="view"></div>
    </main>
  </div>`;
  $("#out").onclick = () => guard(async () => { await api("POST", "/api/logout"); location.hash = "login"; boot(); });
  $("#newconn").onclick = connectDialog;
  $("#ws")?.addEventListener("change", e => guard(async () => { S.ws = e.target.value; S.conv = null; S.thread = []; await loadWorkspace(); render(); }));
  document.querySelectorAll("[data-view]").forEach(b => b.onclick = () => { S.view = b.dataset.view; render(); });
  document.querySelectorAll("[data-conv]").forEach(b => b.onclick = () => openConv(b.dataset.conv));
  $("[data-newconv]")?.addEventListener("click", () => { S.conv = null; S.thread = []; S.view = "ask"; render(); });
  if (!S.ws && !["how", "ai", "models"].includes(S.view)) return welcome();
  ({ask: viewAsk, search: viewSearch, data: viewData, datasets: viewDatasets, tools: viewTools, team: viewTeam,
    activity: viewActivity, models: viewModels, ai: viewAI, how: viewHow})[S.view]();
}

function welcome() {
  $("#view").innerHTML = `<div class="card empty">
    <h2>Connect your first database or system</h2>
    <p>Paste a read-only PostgreSQL URL, or the HTTPS address of a system your company already runs (an MCP server or a REST API with an OpenAPI spec). LinkIQ withholds personal data, and you can start asking.</p>
    <button class="primary" id="go">Connect</button></div>
    <div class="card"><h3>What happens when you connect</h3><ol class="steps">
      <li>LinkIQ lists the tables your login can read and the keys between them.</li>
      <li>Personal columns (emails, phones, addresses, names) are withheld, by name and by what their values look like (GLiNER on SIE).</li>
      <li>Short text columns are profiled so “Brazil” finds <span class="mono">billing_country</span>.</li>
      <li>The URL is stored encrypted. LinkIQ only ever runs read-only transactions.</li></ol></div>`;
  $("#go").onclick = connectDialog;
}

function connectDialog() {
  modal(`<div class="tabs"><button class="on" data-tab="db">PostgreSQL database</button><button data-tab="sys">Company system (HTTPS)</button></div>
    <div data-pane="sys" hidden>${systemForm()}</div>
    <div data-pane="db"><h2>Connect a PostgreSQL database</h2>
    <form id="cf"><label for="cl">Name</label><input id="cl" name="label" placeholder="Sales warehouse" required>
    <label for="cu">Connection URL</label><input id="cu" name="url" placeholder="postgresql://reader@host:5432/db" required>
    <p class="small muted" style="margin-top:8px">Use a login that can only read. The URL is encrypted at rest and never shown again.</p>
    <div class="row" style="margin-top:12px"><button class="primary" type="submit">Connect</button><button type="button" data-close>Cancel</button><span id="cs"></span></div></form></div>`,
    bg => { bg.querySelectorAll("[data-tab]").forEach(b => b.onclick = () => {
      bg.querySelectorAll("[data-tab]").forEach(x => x.classList.toggle("on", x === b));
      bg.querySelectorAll("[data-pane]").forEach(p => p.hidden = p.dataset.pane !== b.dataset.tab); });
    mountSystemForm(bg);
    $("#cf", bg).onsubmit = e => {
      e.preventDefault();
      const f = Object.fromEntries(new FormData(e.target));
      $("#cs", bg).innerHTML = `<span class="spin"></span> <span class="small muted">Reading schema and checking for personal data…</span>`;
      guard(async () => {
        const r = await api("POST", "/api/workspaces", f);
        bg.remove();
        const withheld = Object.values(r.withheld).flat().length;
        toast(`Connected ${r.label}: ${r.tables} table${r.tables === 1 ? "" : "s"}, ${withheld} personal column${withheld === 1 ? "" : "s"} withheld.`);
        if (r.warning) setTimeout(() => toast(r.warning), 3400);
        S.ws = r.id; S.conv = null; S.thread = []; S.view = "ask";
        S.me = await api("GET", "/api/me"); await loadWorkspace(); render();
      }).finally(() => { const s = $("#cs", bg); if (s) s.textContent = ""; });
    }; });
}

// ---------------------------------------------------------------- company systems over HTTPS
function systemForm() {
  return `<h2>Connect a company system</h2>
    <p class="small muted">Use the tools a system already has: an <b>MCP server</b> (Streamable HTTP) or a <b>REST API</b> with an OpenAPI 3 spec. Read-only tools are switched on; tools that change data stay off until an owner reviews them.</p>
    <form id="sysf"><label for="sl">Name</label><input id="sl" name="label" placeholder="Helpdesk" required>
    <label for="sk">Type</label><select id="sk" name="kind"><option value="mcp">MCP server</option><option value="openapi">REST API (OpenAPI spec)</option></select>
    <label for="su" id="sul">MCP endpoint URL</label><input id="su" name="url" placeholder="https://tools.example.com/mcp" required>
    <div id="sbase" hidden><label for="sb">API base URL (optional, if the spec doesn't say)</label><input id="sb" name="base_url" placeholder="https://api.example.com/v1"></div>
    <label for="sa">Authentication</label><select id="sa" name="auth_type"><option value="bearer">Bearer token</option><option value="header">API key header</option><option value="basic">Username and password</option><option value="none">None</option></select>
    <div id="sauth"></div>
    <p class="small muted" style="margin-top:8px">HTTPS only. Credentials are encrypted at rest and never shown again. Use a key that can only read where possible.</p>
    <div class="row" style="margin-top:12px"><button class="primary" type="submit">Connect system</button><button type="button" data-close>Cancel</button><span id="ss"></span></div></form>`;
}

function mountSystemForm(bg) {
  const authFields = {bearer: `<label for="st">Token</label><input id="st" name="token" type="password" autocomplete="off" required>`,
    header: `<div class="row"><div class="grow"><label for="sh">Header</label><input id="sh" name="header" value="X-API-Key" required></div>
      <div class="grow"><label for="sv">Value</label><input id="sv" name="value" type="password" autocomplete="off" required></div></div>`,
    basic: `<div class="row"><div class="grow"><label for="sn2">Username</label><input id="sn2" name="username" required></div>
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
    const f = Object.fromEntries(new FormData(e.target));
    const auth = {type: f.auth_type, token: f.token, header: f.header, value: f.value, username: f.username, password: f.password};
    $("#ss", bg).innerHTML = `<span class="spin"></span> <span class="small muted">Reading the system's tools…</span>`;
    guard(async () => {
      const r = await api("POST", "/api/systems", {label: f.label, kind: f.kind, url: f.url, base_url: f.base_url || null, auth});
      bg.remove();
      toast(`Connected ${r.label}: ${r.tools} tools, ${r.enabled} read-only switched on${r.needs_review ? `, ${r.needs_review} that change data waiting for review` : ""}.`);
      S.ws = r.id; S.conv = null; S.thread = []; S.view = r.needs_review ? "data" : "ask";
      S.me = await api("GET", "/api/me"); await loadWorkspace(); render();
    }).finally(() => { const s = $("#ss", bg); if (s) s.textContent = ""; });
  };
}

/** Form fields for a tool's JSON schema; values prefilled. Objects and arrays are edited as JSON. */
function fieldsHtml(schema, values = {}, prefix = "f") {
  const props = schema?.properties || {}, req = new Set(schema?.required || []);
  const names = Object.keys(props);
  if (!names.length) return `<p class="small muted">This tool takes no inputs.</p>`;
  return names.map(n => {
    const p = props[n] || {}, v = values[n], id = `${prefix}-${n}`.replace(/[^\w-]/g, "_");
    const lab = `<label for="${id}">${esc(n)}${req.has(n) ? " *" : ""}${p.description ? ` <span class="muted small">· ${esc(p.description)}</span>` : ""}</label>`;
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

async function runTool(name, args, opts = {}) {
  return api("POST", `/api/workspaces/${S.ws}/system/call`, {tool: name, arguments: args, ...opts});
}

function viewSystem() {
  const w = S.wsInfo, owner = w.role === "owner", sys = w.system;
  $("#view").innerHTML = `<div class="grid3">
      <div class="card stat"><b>${w.tools.length}</b><span class="muted small">tools offered</span></div>
      <div class="card stat"><b>${w.tools.filter(t => t.enabled).length}</b><span class="muted small">switched on</span></div>
      <div class="card stat"><b>${w.tools.filter(t => !t.read_only).length}</b><span class="muted small">may change data</span></div></div>
    <div class="card"><div class="row"><h3 class="grow">${esc(w.label)}</h3>${owner ? `<button id="rf">Refresh tools</button>` : ""}</div>
      <p class="small muted">${esc(sys.kind === "mcp" ? "MCP server" : "REST API")} · <span class="mono">${esc(sys.url)}</span>${sys.base ? ` · base <span class="mono">${esc(sys.base)}</span>` : ""} · ${esc(sys.server || "")} · auth: ${esc(sys.auth)}</p>
      <p class="small muted">Ask in plain English on the Ask page: LinkIQ picks a tool, fills its inputs only with values from your question, and shows you the form whenever it would have to guess. Tools that change data always need your confirmation and never run from Claude or Cursor.</p></div>
    ${w.tools.map((t, i) => `<div class="card"><div class="row"><h3 class="grow">${esc(t.title)} <span class="mono small muted">${esc(t.name)}</span></h3>
      <span class="pill ${t.read_only ? "ok" : ""}">${t.read_only ? "read-only" : "may change data"}</span>
      ${owner ? `<label class="small" style="margin:0"><input type="checkbox" data-en="${i}" ${t.enabled ? "checked" : ""}> on</label>` : `<span class="pill">${t.enabled ? "on" : "off"}</span>`}
      ${t.enabled ? `<button class="small" data-try="${i}">Try</button>` : ""}</div>
      <p class="small muted">${esc(t.description || "")}</p><div id="try-${i}"></div></div>`).join("")}
    ${owner ? `<div class="card"><h3>Remove</h3><p class="small muted">Removes the connection and its stored credentials from LinkIQ. The system isn't touched.</p><button class="danger" id="rm">Remove ${esc(w.label)}</button></div>` : ""}`;
  $("#rf")?.addEventListener("click", () => guard(async () => { const r = await api("POST", `/api/workspaces/${S.ws}/system/refresh`);
    toast(`${r.tools.length} tools.`); await loadWorkspace(); render(); }));
  document.querySelectorAll("[data-en]").forEach(b => b.onchange = () => guard(async () => {
    const t = w.tools[+b.dataset.en];
    let ack = false;
    if (b.checked && !t.read_only) {
      ack = confirm(`“${t.title}” may change data in ${w.label}. Let the team use it? Every call will still need confirmation, and it never runs from Claude or Cursor.`);
      if (!ack) { b.checked = false; return; }
    }
    await api("PATCH", `/api/workspaces/${S.ws}/system/tools`, {name: t.name, enabled: b.checked, acknowledge: ack});
    S.me = await api("GET", "/api/me"); await loadWorkspace(); render();
  }).catch(() => { b.checked = !b.checked; }));
  document.querySelectorAll("[data-try]").forEach(b => b.onclick = () => {
    const i = +b.dataset.try, t = w.tools[i], box = $(`#try-${i}`);
    box.innerHTML = `<form data-tf>${fieldsHtml(t.input_schema, {}, `t${i}`)}<div class="row" style="margin-top:10px"><button class="primary" type="submit">${t.read_only ? "Run" : "Confirm and run"}</button></div><div data-out></div></form>`;
    $("[data-tf]", box).onsubmit = e => { e.preventDefault(); guard(async () => {
      if (!t.read_only && !confirm(`Run “${t.title}”? It may change data in ${w.label}.`)) return;
      const r = await runTool(t.name, readFields(box), {confirmed: !t.read_only});
      $("[data-out]", box).innerHTML = `<p>${esc(narrate({result: {rows: r.rows}}))}</p>${tableHtml(r.columns, r.rows)}${resultNotes(r)}`;
    }); };
  });
  $("#rm")?.addEventListener("click", () => { if (confirm(`Remove ${w.label} from LinkIQ?`)) guard(async () => {
    await api("DELETE", `/api/workspaces/${S.ws}`); S.conv = null; S.thread = []; S.me = await api("GET", "/api/me");
    S.ws = S.me.workspaces[0]?.id || null; await loadWorkspace(); render(); }); });
}

function resultNotes(r) {
  return `${r.withheld_columns?.length ? `<p class="small muted">Withheld as personal data: ${r.withheld_columns.map(esc).join(", ")}</p>` : ""}${
    r.masked?.length ? `<p class="small muted">Personal details masked inside: ${r.masked.map(esc).join(", ")}</p>` : ""}`;
}

// ---------------------------------------------------------------- ask
async function openConv(id) {
  await guard(async () => {
    const c = await api("GET", `/api/conversations/${id}`);
    if (c.workspace !== S.ws) { S.ws = c.workspace; await loadWorkspace(); }
    S.conv = id; S.thread = c.turns; S.view = "ask"; render();
  });
}

function cell(v) { return typeof v === "number" ? `<td class="num">${esc(fmtNum(v))}</td>` : `<td>${esc(v ?? "–")}</td>`; }
function tableHtml(cols, rows) {
  return `<div class="tablewrap"><table><thead><tr>${cols.map(c => `<th>${esc(human(c))}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(r => `<tr>${cols.map(c => cell(r[c])).join("")}</tr>`).join("")}</tbody></table></div>`;
}
function traceHtml(trace) {
  return `<div class="trace">${trace.map(t => `<div><b>${esc(t.step)}</b><span>${esc(t.how || "")}${t.result ? ` → ${esc(t.result)}` : ""}${
    t.tables ? ` → ${esc(t.tables.join(", "))}` : ""}${t.filters ? ` → ${esc(t.filters.join("; "))}` : ""}${
    t.understood_as ? `“${esc(t.understood_as)}”` : ""}${t.table ? esc(t.table) : ""}${t.ms != null ? ` <span class="muted">(${t.ms} ms)</span>` : ""}</span></div>`).join("")}</div>`;
}

function turnHtml(t, i) {
  let body = "";
  const kind = t.kind;
  if (kind === "answer") {
    const asTable = S.style === "table" || (t.rows.length > 1 && t.columns.length > 2);
    // tool results are records (tickets, accounts): a count reads better than a ranking of their numeric columns
    const text = t.tool && t.rows.length === 1 && t.columns.length === 1 && typeof t.rows[0][t.columns[0]] === "string"
      ? t.rows[0][t.columns[0]] : null;  // a tool that answers in prose (wiki pages, summaries)
    const sentence = text != null ? `“${t.tool.title}” answered:` : t.tool && t.columns.length > 2
      ? `${t.rows.length} result${t.rows.length === 1 ? "" : "s"} from “${t.tool.title}”.` : narrate({result: {rows: t.rows}});
    const withheld = Object.entries(t.withheld || {}).flatMap(([tb, cs]) => cs.map(c => `${tb.split(".")[1]}.${c}`));
    body = `${t.interpreted ? `<div class="understood">Understood as: “${esc(t.interpreted)}”</div>` : ""}
      <div class="answer">${esc(sentence)}${t.capped ? ` <span class="muted small">(first ${t.rows.length} rows)</span>` : ""}</div>
      ${text != null ? `<div class="tooltext">${esc(text)}</div>` : ""}
      ${text == null && (asTable || t.rows.length > 1) ? `<details ${asTable ? "open" : ""}><summary>${t.rows.length} row${t.rows.length === 1 ? "" : "s"}</summary>${tableHtml(t.columns, t.rows)}</details>` : ""}
      <div class="meta">
        ${t.sources.map(s => `<span class="pill">${esc(s.table)}${s.rows != null ? ` · ${fmtNum(s.rows)} rows` : ""}</span>`).join("")}
        <span class="pill">${PLANNED[t.planner] || "planned by rules"} · ${t.ms} ms</span>
        ${t.masked?.length ? `<span class="pill" title="Emails, phone numbers and similar spans inside these columns are masked">${t.masked.length} column${t.masked.length === 1 ? "" : "s"} masked</span>` : ""}
        ${withheld.length ? `<span class="pill" title="${esc(withheld.join(", "))}">${withheld.length} personal column${withheld.length === 1 ? "" : "s"} withheld</span>` : ""}
      </div>
      ${t.tool ? `<details><summary>Tool call that ran</summary><pre>${esc(t.call)}\n${esc(JSON.stringify(t.tool.arguments, null, 2))}</pre></details>`
        : `<details><summary>SQL that ran (read-only)</summary><pre>${esc(t.sql)}</pre></details>`}
      <details><summary>How LinkIQ answered</summary>${traceHtml(t.trace)}</details>
      <div class="row" style="margin-top:8px">
        ${S.wsInfo?.role === "owner" && !t.tool ? `<button class="small" data-save="${i}">Save as a tool</button>` : ""}
        <button class="small" data-csv="${i}">Download CSV</button>
        ${t.tool ? "" : `<button class="small" data-good="${i}" title="Mark as right: reused for this question and given to the small LLM as an example">${t.helpful ? "✓ Marked helpful" : "👍 Helpful"}</button>
        <button class="small" data-insight="${i}" title="One sentence from the small LLM, shown only if every number in it is in these rows">Takeaway</button>`}
      </div>
      ${t.insight ? `<div class="okbox small" style="margin-top:8px">${esc(t.insight)} <span class="muted">· numbers checked against the rows</span></div>` : ""}`;
  } else if (kind === "confirm") {
    body = `<div class="answer">${esc(t.message)}</div>
      <form data-cf="${i}" class="card" style="margin-top:10px"><h3>${esc(t.tool.title)} <span class="pill ${t.tool.read_only ? "ok" : ""}">${t.tool.read_only ? "read-only" : "not marked read-only"}</span></h3>
        ${fieldsHtml(t.tool.input_schema, t.arguments, `c${i}`)}
        <div class="row" style="margin-top:10px"><button class="primary" type="submit">${t.tool.read_only ? "Run" : "Confirm and run"}</button></div></form>
      ${t.alternatives?.length > 1 ? `<p class="small muted">Other tools: ${t.alternatives.slice(1).map(a => `<button class="link" data-alt="${i}:${esc(a.name)}">${esc(a.title)}</button>`).join(" · ")}</p>` : ""}
      ${t.trace?.length ? `<details><summary>How LinkIQ decided</summary>${traceHtml(t.trace)}</details>` : ""}`;
  } else {
    body = `${t.interpreted ? `<div class="understood">Understood as: “${esc(t.interpreted)}”</div>` : ""}<div class="answer">${esc(t.message)}</div>
      ${t.kind === "unlock" ? (t.can_unlock ? `<div class="row" style="margin-top:10px"><button class="primary" data-unlock="${esc(t.table)}">Share ${esc(t.table)} and ask again</button></div>` : `<p class="small muted">Ask an owner of this workspace to share it.</p>`) : ""}
      ${t.choices?.length ? `<div class="chips" style="margin-top:10px">${t.choices.map((c, k) => typeof c === "string"
        ? `<button data-ask="${esc(c)}">${esc(c)}</button>` : `<button data-choice="${i}:${k}">${esc(c.label)}</button>`).join("")}</div>` : ""}
      ${t.trace?.length ? `<details><summary>How LinkIQ decided</summary>${traceHtml(t.trace)}</details>` : ""}`;
  }
  return `<div class="q">${esc(t.question)}</div><div class="a ${kind}">${body}</div>`;
}

function viewAsk() {
  const empty = !S.thread.length;
  $("#view").innerHTML = `
    ${S.conv ? `<div class="row" style="margin-bottom:12px"><div class="grow"></div>
      <button class="small" id="sum">Summarize</button><button class="small" id="pin">Pin</button>
      <button class="small" id="ren">Rename</button><button class="small danger" id="del">Delete</button>
      <select id="style" style="width:auto"><option value="text">Answers as text</option><option value="table" ${S.style === "table" ? "selected" : ""}>Answers as tables</option></select></div>` : ""}
    ${empty ? `<div class="empty"><h2>Ask ${esc(S.wsInfo?.label || "your data")} anything</h2>
      <p>${S.wsInfo?.kind === "system" ? "Plain English. LinkIQ picks one of this system's tools, fills it only with values from your question and shows its work." : "Plain English. LinkIQ picks the tables, writes safe SQL and shows its work."}</p></div>` : ""}
    <div class="thread">${S.thread.map(turnHtml).join("")}</div>
    <div class="composer"><div style="max-width:1020px">
      ${S.suggestions.length && empty ? `<div class="chips" style="margin-bottom:8px">${S.suggestions.map(s => `<button data-ask="${esc(s)}">${esc(s)}</button>`).join("")}</div>` : ""}
      <form id="askf"><input id="qi" placeholder="${S.wsInfo?.kind === "system" ? `e.g. ${(S.wsInfo.tools.find(x => x.enabled) || {title: "ask what its tools can answer"}).title.replace(/\.$/, "").toLowerCase()}…` : S.thread.length ? "Ask a follow-up: “only Brazil”, “by year instead”, “top 5”…" : "e.g. top 5 genres by revenue"}" autocomplete="off" maxlength="500">
      <button class="primary" type="submit" ${S.busy ? "disabled" : ""}>${S.busy ? `<span class="spin"></span>` : "Ask"}</button></form></div></div>`;
  $("#askf").onsubmit = e => { e.preventDefault(); const q = $("#qi").value.trim(); if (q) ask(q); };
  document.querySelectorAll("[data-ask]").forEach(b => b.onclick = () => ask(b.dataset.ask));
  document.querySelectorAll("[data-cf]").forEach(f => f.onsubmit = e => { e.preventDefault();
    const i = +f.dataset.cf, t = S.thread[i];
    let args; try { args = readFields(f); } catch { return toast("One of the JSON inputs isn't valid JSON."); }
    if (!t.tool.read_only && !confirm(`Run “${t.tool.title}”? It may change data.`)) return;
    guard(async () => {
      const r = await runTool(t.tool.name, args, {question: t.question, conversation: S.conv, confirmed: true});
      S.thread[i] = r; render();
    });
  });
  document.querySelectorAll("[data-alt]").forEach(b => b.onclick = () => {
    const [i, name] = [+b.dataset.alt.split(":")[0], b.dataset.alt.split(":").slice(1).join(":")];
    const tool = S.wsInfo.tools.find(x => x.name === name); if (!tool) return;
    Object.assign(S.thread[i], {tool, arguments: {}, message: `Fill in “${tool.title}” and run it.`}); viewAsk();
  });
  document.querySelectorAll("[data-save]").forEach(b => b.onclick = () => saveTool(S.thread[+b.dataset.save]));
  document.querySelectorAll("[data-csv]").forEach(b => b.onclick = () => downloadRows(S.thread[+b.dataset.csv]));
  document.querySelectorAll("[data-choice]").forEach(b => b.onclick = () => {
    const [ti, k] = b.dataset.choice.split(":").map(Number); const t = S.thread[ti];
    ask(t.question, t.choices[k].plan);
  });
  document.querySelectorAll("[data-good]").forEach(b => b.onclick = () => guard(async () => {
    const t = S.thread[+b.dataset.good];
    await api("POST", `/api/workspaces/${S.ws}/feedback`, {question: t.interpreted || t.question, plan: t.plan, helpful: true});
    t.helpful = true; toast("Thanks: LinkIQ will reuse this plan and learn from it."); viewAsk();
  }));
  document.querySelectorAll("[data-insight]").forEach(b => b.onclick = () => guard(async () => {
    const t = S.thread[+b.dataset.insight]; b.disabled = true; b.innerHTML = `<span class="spin"></span>`;
    const r = await api("POST", `/api/workspaces/${S.ws}/insight`, {question: t.interpreted || t.question, plan: t.plan});
    if (r.verified) t.insight = r.text; else toast(r.dropped ? `No takeaway: ${r.dropped}` : "No takeaway this time.");
    viewAsk();
  }));
  document.querySelectorAll("[data-unlock]").forEach(b => b.onclick = () => guard(async () => {
    const turn = S.thread.find(t => t.table === b.dataset.unlock);
    const r = await api("POST", `/api/workspaces/${S.ws}/unlock`, {table: b.dataset.unlock});
    toast(`Shared ${r.table}${r.withheld.length ? ` (withheld: ${r.withheld.join(", ")})` : ""}.`);
    S.me = await api("GET", "/api/me"); S.wsInfo = await api("GET", `/api/workspaces/${S.ws}`);
    ask(turn.question);
  }));
  $("#style")?.addEventListener("change", e => { S.style = e.target.value; localStorage.setItem("linkiq:answerStyle", S.style); viewAsk(); });
  $("#sum")?.addEventListener("click", summarize);
  $("#pin")?.addEventListener("click", () => guard(async () => { const c = S.convs.find(c => c.id === S.conv); await api("PATCH", `/api/conversations/${S.conv}`, {pinned: !c?.pinned}); await loadWorkspace(); render(); }));
  $("#ren")?.addEventListener("click", () => { const t = prompt("New name", S.convs.find(c => c.id === S.conv)?.title || ""); if (t) guard(async () => { await api("PATCH", `/api/conversations/${S.conv}`, {title: t}); await loadWorkspace(); render(); }); });
  $("#del")?.addEventListener("click", () => { if (confirm("Delete this conversation?")) guard(async () => { await api("DELETE", `/api/conversations/${S.conv}`); S.conv = null; S.thread = []; await loadWorkspace(); render(); }); });
  window.scrollTo(0, document.body.scrollHeight);
  $("#qi").focus();
}

const PLANNED = {llm: "planned by small LLM", rules: "planned by rules", memory: "reused a plan (SIE encode)",
  slots: "planned from GLiNER2 slots", choice: "your choice", tool: "ran a system tool"};

async function ask(question, choice) {
  if (S.busy) return;
  S.busy = true; S.thread.push({question, kind: "pending", message: "Thinking…"}); viewAsk();
  $(".thread .a:last-child").innerHTML = `<span class="spin"></span> <span class="muted">Routing with SIE, planning, running read-only…</span>`;
  try {
    const r = await api("POST", `/api/workspaces/${S.ws}/ask`, {question, conversation: S.conv, choice: choice || null});
    S.thread[S.thread.length - 1] = r;
    const fresh = !S.conv; S.conv = r.conversation;
    if (fresh) S.convs = await api("GET", `/api/conversations?ws=${S.ws}`);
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
  modal(`<h2>Save as a tool</h2><p class="muted small">Anyone in this workspace can run it from LinkIQ, Claude or Cursor. It runs the exact plan below, always read-only.</p>
    <form id="sf"><label for="sn">Name</label><input id="sn" name="name" value="${esc(t.question.slice(0, 48).replace(/[^A-Za-z0-9 _-]/g, ""))}" required>
    <pre>${esc(t.sql)}</pre><div class="row" style="margin-top:12px"><button class="primary" type="submit">Save tool</button><button type="button" data-close>Cancel</button></div></form>`,
    bg => $("#sf", bg).onsubmit = e => { e.preventDefault(); guard(async () => {
      const r = await api("POST", `/api/workspaces/${S.ws}/tools`, {name: $("#sn", bg).value, question: t.interpreted || t.question, plan: t.plan});
      bg.remove(); toast(`Saved “${r.name}”. It's in Saved tools and available over MCP.`); }); });
}

function summarize() {
  guard(async () => {
    const s = await api("GET", `/api/conversations/${S.conv}/summary`);
    modal(`<h2>${esc(s.title)}</h2><p class="muted small">${s.questions} question${s.questions === 1 ? "" : "s"} · built from the stored answers, so every number is one LinkIQ actually returned.</p>
      <ol>${s.points.map(p => `<li><b>${esc(p.question)}</b><br><span class="muted">${esc(p.found)}</span></li>`).join("")}</ol>
      ${s.tables.length ? `<p class="small muted">Tables used: ${s.tables.map(esc).join(", ")}</p>` : ""}
      <div class="row"><button id="cp">Copy as text</button><button data-close>Close</button></div>`,
      bg => $("#cp", bg).onclick = () => { navigator.clipboard.writeText(`${s.title}\n` + s.points.map(p => `- ${p.question}: ${p.found}`).join("\n")); toast("Copied."); });
  });
}

// ---------------------------------------------------------------- search
function viewSearch() {
  if (S.wsInfo?.kind === "system") { $("#view").innerHTML = `<div class="card"><h2>Search</h2><p>Search covers databases and datasets. For ${esc(S.wsInfo.label)}, ask on the Ask page or try its tools on the Data page.</p></div>`; return; }
  $("#view").innerHTML = `<div class="card"><h2>Search by meaning and exact words</h2>
    <p class="muted small">Every non-personal text column is embedded twice on Superlinked SIE: dense vectors for meaning, sparse vectors for exact words and names. The two rankings are fused, then a cross-encoder reranks the best. Try “songs about love”, “AC/DC” or “Op. 27”.</p>
    <form id="sf" class="row"><input id="sq" class="grow" placeholder="What are you looking for?" style="width:auto">
    <select id="smode" style="width:auto"><option value="hybrid">Both (hybrid)</option><option value="dense">Meaning only</option><option value="sparse">Exact words only</option></select>
    <button class="primary" type="submit">Search</button></form><p id="sst" class="small muted" style="margin-top:8px"></p></div>
    <div id="hits"></div>`;
  api("GET", `/api/workspaces/${S.ws}/search/status`).then(st => { const el = $("#sst"); if (!el) return;
    el.textContent = st.state === "ready" ? `Index ready: ${fmtNum(st.rows)} rows (stored, so restarts are instant).`
      : st.state === "encoding" ? `Building the index in the background: ${fmtNum(st.done)} of ${fmtNum(st.total)} rows…` : ""; }).catch(() => {});
  $("#sf").onsubmit = e => { e.preventDefault(); const q = $("#sq").value.trim(); if (!q) return;
    $("#hits").innerHTML = `<p class="muted"><span class="spin"></span> Searching…</p>`;
    guard(async () => {
      const r = await api("GET", `/api/workspaces/${S.ws}/search?q=${encodeURIComponent(q)}&mode=${$("#smode").value}`);
      $("#hits").innerHTML = `<div class="card"><p class="small muted">${r.hits.length} matches from ${fmtNum(r.indexed || 0)} indexed rows · ${r.ms} ms · exact words by ${esc(r.lexical || "")}</p>
        ${r.hits.map(h => `<div class="hit"><div class="row"><b class="grow">${esc(h.text)}</b><span class="pill small">${esc(h.matched_by)}</span><span class="score">${h.score}</span></div>
        <span class="small muted">${esc(h.table)} · ${esc(h.key)} ${esc(h.id)}</span></div>`).join("") || "<p>No matches.</p>"}</div>`;
    }).catch(() => { $("#hits").innerHTML = ""; });
  };
  $("#sq").focus();
}

// ---------------------------------------------------------------- data
function viewData() {
  const w = S.wsInfo; if (!w) return;
  if (w.kind === "system") return viewSystem();
  const withheld = w.tables.reduce((n, t) => n + t.columns.filter(c => c.withheld).length, 0);
  $("#view").innerHTML = `
    <div class="grid3">
      <div class="card stat"><b>${w.tables.length}</b><span class="muted small">shared tables</span></div>
      <div class="card stat"><b>${withheld}</b><span class="muted small">personal columns withheld</span></div>
      <div class="card stat"><b>${w.fks.length}</b><span class="muted small">links between tables</span></div></div>
    ${w.writable ? `<div class="warn">This login can change data. LinkIQ only runs read-only transactions, but a read-only login is safer.</div>` : ""}
    ${w.lineage ? `<div class="card"><h3>Dataset lineage</h3><p class="small">${esc(w.lineage.kind === "csv" ? "Uploaded CSV" : (w.lineage.plan?.inputs || []).map(i => i.source).join(" + "))}</p></div>` : ""}
    ${w.unlockable.length ? `<div class="card"><h3>Not shared yet</h3><p class="small muted">These tables appeared after you connected. Share one to make it askable.</p>
      <div class="row">${w.unlockable.map(t => `<button data-unlock="${esc(t)}">Share ${esc(t)}</button>`).join("")}</div></div>` : ""}
    ${w.tables.map(t => `<div class="card"><div class="row"><h3 class="grow">${esc(t.table)}</h3><span class="muted small">${t.rows != null ? fmtNum(t.rows) + " rows" : ""}</span>
      <a class="btn small" href="/api/workspaces/${S.ws}/export?table=${encodeURIComponent(t.table)}">CSV</a></div>
      <div class="cols">${t.columns.map(c => `<span class="col ${c.withheld ? "withheld" : ""}" title="${esc(c.type)}${c.withheld ? " · personal, withheld" : ""}">${esc(c.name)}</span>`).join("")}</div></div>`).join("")}
    ${w.role === "owner" ? `<div class="card"><h3>Remove</h3><p class="small muted">Removes it from LinkIQ for everyone. ${w.kind === "dataset" ? "The dataset's tables are deleted." : "Your database isn't touched."}</p><button class="danger" id="rm">Remove ${esc(w.label)}</button></div>` : ""}`;
  document.querySelectorAll("[data-unlock]").forEach(b => b.onclick = () => guard(async () => {
    await api("POST", `/api/workspaces/${S.ws}/unlock`, {table: b.dataset.unlock}); toast(`Shared ${b.dataset.unlock}.`);
    S.me = await api("GET", "/api/me"); await loadWorkspace(); render(); }));
  $("#rm")?.addEventListener("click", () => { if (confirm(`Remove ${w.label} from LinkIQ?`)) guard(async () => {
    await api("DELETE", `/api/workspaces/${S.ws}`); S.ws = null; S.conv = null; S.thread = []; S.me = await api("GET", "/api/me");
    S.ws = S.me.workspaces[0]?.id || null; await loadWorkspace(); render(); }); });
}

// ---------------------------------------------------------------- datasets
async function viewDatasets() {
  $("#view").innerHTML = `<p class="muted"><span class="spin"></span></p>`;
  const d = await guard(() => api("GET", "/api/datasets")); if (!d) return;
  if (!d.enabled) { $("#view").innerHTML = `<div class="card"><h2>Datasets are off</h2><p>Set <span class="mono">LINKIQ_DATASETS_URL</span> to a Postgres database LinkIQ may write to (<span class="mono">make dev</span> does this).</p></div>`; return; }
  const src = d.sources;
  const tablesOf = ws => [...new Set(src.filter(s => s.workspace === ws).map(s => s.table))];
  const colsOf = (ws, t) => (src.find(s => s.workspace === ws && s.table === t)?.columns || []);
  const wsOpts = [...new Map(src.map(s => [s.workspace, s.label])).entries()];
  $("#view").innerHTML = `
    <div class="card"><h2>Your datasets</h2>
      ${d.datasets.length ? `<table><thead><tr><th>Name</th><th>Built from</th><th>Rows</th><th>ML-ready</th><th></th></tr></thead><tbody>
        ${d.datasets.map(x => `<tr><td>${esc(x.name)}</td><td class="small">${esc(x.kind === "csv" ? "CSV upload" : (x.plan?.inputs || []).map(i => i.source).join(" + "))}</td>
          <td class="num">${fmtNum(x.rows ?? 0)}</td><td class="small">${(x.prepared || []).map(p => esc(p.table)).join(", ") || "–"}</td>
          <td><button class="small" data-open="${x.workspace}">Ask</button> <button class="small" data-prep="${x.workspace}">Prepare for ML</button></td></tr>`).join("")}</tbody></table>`
        : `<p class="muted">None yet. Combine two tables below, or upload a CSV.</p>`}</div>
    <div class="grid2">
      <div class="card"><h3>Combine two tables</h3><p class="small muted">Join tables you own, even across databases. Personal columns are never copied.</p>
        <form id="mf">
          <label>Name</label><input name="name" placeholder="Customer value" required>
          ${[0, 1].map(i => `<fieldset style="border:1px solid var(--line);border-radius:8px;margin-top:10px;padding:8px 10px"><legend class="small muted">${i ? "Join with" : "Start from"}</legend>
            <div class="row"><select data-w="${i}" style="width:auto">${wsOpts.map(([w, l]) => `<option value="${w}">${esc(l)}</option>`).join("")}</select>
            <select data-t="${i}" class="grow" style="width:auto"></select></div>
            <label>Columns ${i ? "(or summarise below)" : ""}</label><select data-c="${i}" multiple size="4"></select>
            ${i ? `<label>Summarise per key (optional)</label><div class="row"><select data-agg style="width:auto"><option value="">keep rows</option><option>sum</option><option>avg</option><option>count</option><option>max</option></select><select data-aggc class="grow" style="width:auto"></select></div>
            <label>Match on</label><div class="row"><select data-lk class="grow" style="width:auto"></select><span>=</span><select data-rk class="grow" style="width:auto"></select></div>` : ""}
            </fieldset>`).join("")}
          <div class="row" style="margin-top:12px"><button type="button" id="pv">Preview</button><button class="primary" type="submit" disabled id="mk">Build dataset</button></div>
          <div id="mres"></div></form></div>
      <div class="card"><h3>Upload a CSV</h3><p class="small muted">Types are inferred; NA, null and blanks count as missing. Up to 20 MB.</p>
        <form id="uf"><label>Name</label><input name="name" placeholder="Penguins" required>
          <label>File</label><input type="file" id="file" accept=".csv,text/csv" required>
          <label>Key column (optional)</label><input name="key" placeholder="id">
          <div class="row" style="margin-top:12px"><button class="primary" type="submit">Upload</button></div><div id="ures"></div></form></div>
    </div>`;
  document.querySelectorAll("[data-open]").forEach(b => b.onclick = () => guard(async () => { S.ws = b.dataset.open; S.view = "ask"; S.conv = null; S.thread = []; await loadWorkspace(); render(); }));
  document.querySelectorAll("[data-prep]").forEach(b => b.onclick = () => prepDialog(b.dataset.prep, d.datasets.find(x => x.workspace === b.dataset.prep)));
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
    $("#mres").innerHTML = `<p class="muted small"><span class="spin"></span> Previewing…</p>`;
    const p = await api("POST", "/api/datasets/preview", spec());
    const j = p.joins?.[0];
    $("#mres").innerHTML = `<div class="${j && j.matched < j.total ? "warn" : "okbox"}">${fmtNum(p.row_count)} rows · ${p.plan.columns.length} columns${j ? ` · ${fmtNum(j.matched)} of ${fmtNum(j.total)} rows matched` : ""}${j?.repeated_keys ? ` · ${fmtNum(j.repeated_keys)} keys repeat (up to ×${j.max_repeat}), so rows multiply. Summarise the right side to avoid that.` : ""}</div>
      <p class="small muted">Columns: ${p.plan.columns.map(esc).join(", ")}</p>`;
    $("#mk").disabled = false;
  }).catch(() => { $("#mres").innerHTML = ""; });
  $("#mf").onsubmit = e => { e.preventDefault(); guard(async () => {
    $("#mres").innerHTML = `<p class="muted small"><span class="spin"></span> Building…</p>`;
    const r = await api("POST", "/api/datasets", spec());
    toast(`Built ${r.label || r.workspace}. It's askable now.`); S.me = await api("GET", "/api/me"); viewDatasets(); }).catch(() => { $("#mres").innerHTML = ""; }); };
  $("#uf").onsubmit = e => { e.preventDefault(); const file = $("#file").files[0]; if (!file) return;
    guard(async () => {
      $("#ures").innerHTML = `<p class="muted small"><span class="spin"></span> Importing…</p>`;
      const text = await file.text();
      const r = await api("POST", "/api/datasets/csv", {name: e.target.name.value, key: e.target.key.value || null, text});
      $("#ures").innerHTML = `<div class="okbox">Imported ${fmtNum(r.rows ?? r.dataset?.rows ?? 0)} rows. Next: ask it a question, or prepare it for ML.</div>`;
      S.me = await api("GET", "/api/me"); setTimeout(viewDatasets, 1500);
    }).catch(() => { $("#ures").innerHTML = ""; }); };
}

function prepDialog(ws, ds) {
  const table = ds.table?.includes(".") ? ds.table : `${ds.schema}.${ds.table}`;
  modal(`<h2>Prepare ${esc(ds.name)} for ML</h2><p class="small muted">LinkIQ profiles every column and proposes a recipe: drop, impute, clip outliers, scale, one-hot, date parts, train/test split. Nothing changes until you apply it.</p>
    <label>Predict (target)</label><select id="tg"><option value="">(none, just clean)</option></select>
    <div id="rc"><p class="muted small"><span class="spin"></span> Profiling…</p></div>
    <div class="row" style="margin-top:12px"><button class="primary" id="ap" disabled>Apply recipe</button><button data-close>Close</button></div>`, async bg => {
    const load = async target => guard(async () => {
      const r = await api("POST", `/api/datasets/${ws}/recipe`, {table, target: target || null});
      const sel = $("#tg", bg);
      if (sel.options.length === 1) sel.innerHTML += (r.targets || r.columns.filter(c => c.action !== "drop" && c.action !== "keep_key").map(c => c.name))
        .map(c => `<option>${esc(c.name || c)}</option>`).join("");
      $("#rc", bg).innerHTML = `<table><thead><tr><th>Column</th><th>Action</th><th>Why</th></tr></thead><tbody>${r.columns.map(c =>
        `<tr><td>${esc(c.name)}</td><td>${esc(human(c.action))}</td><td class="small muted">${esc(c.why || c.reason || "")}</td></tr>`).join("")}</tbody></table>`;
      $("#ap", bg).disabled = false; $("#ap", bg).onclick = () => guard(async () => {
        $("#ap", bg).disabled = true;
        const out = await api("POST", `/api/datasets/${ws}/prepare`, {recipe: r});
        $("#rc", bg).innerHTML = `<div class="okbox">Wrote ${esc(out.table)}: ${fmtNum(out.rows_after ?? 0)} rows (${fmtNum(out.train ?? 0)} train / ${fmtNum(out.test ?? 0)} test).</div>
          <div class="row"><a class="btn" href="/api/workspaces/${ws}/export?table=${encodeURIComponent(out.table)}">Download CSV</a>
          <a class="btn" href="/api/datasets/${ws}/recipe.py?table=${encodeURIComponent(out.table)}">Python recipe</a></div>`;
      });
    });
    $("#tg", bg).onchange = e => load(e.target.value);
    load("");
  });
}

// ---------------------------------------------------------------- tools, team, activity
async function viewTools() {
  const tools = await guard(() => api("GET", `/api/workspaces/${S.ws}/tools`)); if (!tools) return;
  $("#view").innerHTML = `<div class="card"><h2>Saved tools</h2><p class="muted small">Questions an owner saved for the team. Each runs a fixed, checked plan; Claude and Cursor see them over MCP too.</p></div>
    ${tools.map(t => `<div class="card"><div class="row"><h3 class="grow">${esc(t.name)}</h3><button data-run="${t.slug}">Run</button>
      ${S.wsInfo.role === "owner" ? `<button class="danger" data-del="${t.slug}">Remove</button>` : ""}</div>
      <p class="small muted">“${esc(t.question)}” · saved by ${esc(t.author || "someone")}</p><div id="out-${t.slug}"></div></div>`).join("") || `<div class="card empty"><p>No saved tools yet. After an answer, click “Save as a tool”.</p></div>`}`;
  document.querySelectorAll("[data-run]").forEach(b => b.onclick = () => guard(async () => {
    const r = await api("POST", `/api/workspaces/${S.ws}/tools/${b.dataset.run}/run`);
    $(`#out-${b.dataset.run}`).innerHTML = `<p>${esc(narrate({result: {rows: r.rows}}))}</p>${tableHtml(r.columns, r.rows)}`; }));
  document.querySelectorAll("[data-del]").forEach(b => b.onclick = () => { if (confirm("Remove this tool?")) guard(async () => { await api("DELETE", `/api/workspaces/${S.ws}/tools/${b.dataset.del}`); viewTools(); }); });
}

function viewTeam() {
  const w = S.wsInfo;
  if (w.role !== "owner") { $("#view").innerHTML = `<div class="card"><h2>Team</h2><p>You're an analyst here: you can ask, search and export. Owners manage the team.</p></div>`; return; }
  $("#view").innerHTML = `<div class="card"><h2>Invite someone to ${esc(w.label)}</h2>
    <form id="inv" class="row"><input name="email" type="email" placeholder="colleague@company.com" required class="grow" style="width:auto">
    <select name="role" style="width:auto"><option value="analyst">Analyst: ask, search, export</option><option value="owner">Owner: also connect, share, build, invite</option></select>
    <button class="primary" type="submit">Send invite</button></form>
    <p class="small muted" style="margin-top:8px">LinkIQ makes a one-time invite link. Send it to them: it works only when they sign in with that email. Personal columns stay withheld for everyone.</p><div id="invlink"></div></div>
    <div class="card"><table><thead><tr><th>Person</th><th>Role</th><th>Status</th><th></th></tr></thead><tbody>
    ${w.members.map(m => `<tr><td>${esc(m.name || m.email)}<br><span class="small muted">${esc(m.email)}</span></td><td>${m.role}</td>
      <td class="small">${m.status === "active" ? "Active" : "Invited (link not used yet)"}</td><td>${m.email !== S.me.email ? `<button class="small danger" data-rmm="${esc(m.email)}">Remove</button>` : ""}</td></tr>`).join("")}</tbody></table></div>`;
  $("#inv").onsubmit = e => { e.preventDefault(); guard(async () => { const f = Object.fromEntries(new FormData(e.target));
    const r = await api("POST", `/api/workspaces/${S.ws}/members`, f);
    if (r.code) {
      const link = `${location.origin}/#invite=${r.code}`;
      await loadWorkspace(); render();
      $("#invlink").innerHTML = `<div class="okbox">Send this link to ${esc(r.email)}. It's shown once and works only for that email.<pre id="il">${esc(link)}</pre><button id="cpl">Copy link</button></div>`;
      $("#cpl").onclick = () => { navigator.clipboard.writeText(link); toast("Copied."); };
    } else { toast(`${f.email} is now ${r.role}.`); await loadWorkspace(); render(); } }); };
  document.querySelectorAll("[data-rmm]").forEach(b => b.onclick = () => guard(async () => {
    await api("DELETE", `/api/workspaces/${S.ws}/members/${encodeURIComponent(b.dataset.rmm)}`); await loadWorkspace(); render(); }));
}

async function viewActivity() {
  const rows = await guard(() => api("GET", `/api/workspaces/${S.ws}/activity`)); if (!rows) return;
  const groups = S.wsInfo.role === "owner" ? await api("GET", `/api/workspaces/${S.ws}/insights`).catch(() => null) : null;
  $("#view").innerHTML = `${groups?.groups?.length ? `<div class="card"><h2>What people ask</h2>
    <p class="small muted">${groups.questions} questions grouped by meaning (SIE encode). Low “answered” means people need something LinkIQ can't plan yet: share a table or save a tool.</p>
    <table><thead><tr><th>Group</th><th>Asked</th><th>Answered</th><th>Examples</th></tr></thead><tbody>
    ${groups.groups.map(g => `<tr><td>${esc(g.label)}</td><td>${g.count}</td><td>${g.answered}/${g.count}</td><td class="small muted">${g.examples.map(esc).join(" · ")}</td></tr>`).join("")}
    </tbody></table></div>` : ""}<div class="card"><h2>Activity</h2><p class="small muted">${S.wsInfo.role === "owner" ? "Everything anyone did in this workspace." : "What you did in this workspace."} Questions from Claude or Cursor show “via token”.</p>
    <table><thead><tr><th>When</th><th>Who</th><th>What</th><th>Detail</th></tr></thead><tbody>
    ${rows.map(r => { const d = JSON.parse(r.detail || "{}"); return `<tr><td class="small">${new Date(r.created * 1000).toLocaleString()}</td><td>${esc(r.actor || "–")}</td>
      <td>${esc(r.action)} <span class="muted small">${r.outcome !== "ok" ? esc(r.outcome) : ""}</span></td>
      <td class="small muted">${esc(d.question || d.query || d.table || d.email || d.name || "")}${d.via === "token" ? " · via token" : ""}${d.ms ? ` · ${d.ms} ms` : ""}</td></tr>`; }).join("")}</tbody></table></div>`;
}

// ---------------------------------------------------------------- models (Superlinked SIE)
async function viewModels() {
  const m = await guard(() => api("GET", "/api/models")); if (!m) return;
  const lat = m.latency || {};
  $("#view").innerHTML = `<div class="card"><h2>Models on Superlinked SIE</h2>
    <p class="small muted">Server ${esc(m.server)} ${m.up ? "is up" : "is down"} · generation ${esc(m.generation)} ${m.generation_up ? "is up" : "is down"} · ${m.available} models available, ${m.loaded.length} loaded.</p>
    <table><thead><tr><th>Role</th><th>Model</th><th>Used for</th></tr></thead><tbody>
    ${m.roles.map(r => `<tr><td>${esc(r.role)}</td><td class="mono small">${esc(r.model)}</td><td class="small">${esc(r.use)}</td></tr>`).join("")}</tbody></table>
    <h3 style="margin-top:16px">Latency since start</h3><table><thead><tr><th>Call</th><th>Count</th><th>p50</th><th>p95</th></tr></thead><tbody>
    ${Object.entries(lat).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${v.calls}</td><td>${v.p50} ms</td><td>${v.p95} ms</td></tr>`).join("") || `<tr><td colspan="4" class="muted">No calls yet.</td></tr>`}</tbody></table>
    <div class="row" style="margin-top:12px"><button class="primary" id="warm">Warm up every model</button><span id="wres" class="small muted"></span></div></div>`;
  $("#warm").onclick = () => guard(async () => { $("#warm").disabled = true; $("#wres").textContent = "Loading…";
    const r = await api("POST", "/api/models/warm");
    $("#wres").textContent = Object.entries(r).map(([k, v]) => `${k} ${typeof v === "number" ? v + " ms" : v}`).join(" · "); });
}

// ---------------------------------------------------------------- AI clients, how it works
async function viewAI() {
  const toks = await guard(() => api("GET", "/api/tokens")) || [];
  const cfg = tok => JSON.stringify({mcpServers: {linkiq: {command: "/ABSOLUTE/PATH/TO/LinkIQ/.venv/bin/python", args: ["-m", "linkiq.mcp_server"],
    env: {LINKIQ_URL: location.origin, LINKIQ_TOKEN: tok}}}}, null, 2);
  $("#view").innerHTML = `<div class="card"><h2>Use LinkIQ from Claude or Cursor</h2>
    <p class="muted small">LinkIQ runs an MCP server with eleven tools: <span class="mono">workspaces, describe, ask, search, find_columns, match_values, suggest_questions, saved_tools, run_saved_tool, system_tools, call_system_tool</span>. It uses a personal token that can only read: the AI sees exactly what you can see, and every question is in Activity.</p>
    <button class="primary" id="mk">Create a token</button><div id="tk"></div></div>
    <div class="card"><h3>Your tokens</h3>${toks.length ? `<table><tbody>${toks.map(t => `<tr><td>${esc(t.label)}</td><td class="small muted">${new Date(t.created * 1000).toLocaleDateString()}</td><td><button class="small danger" data-rv="${t.id}">Revoke</button></td></tr>`).join("")}</tbody></table>` : `<p class="muted small">None yet.</p>`}</div>`;
  $("#mk").onclick = () => guard(async () => {
    const r = await api("POST", "/api/tokens", {label: "MCP client"});
    $("#tk").innerHTML = `<div class="okbox">Copy it now: it's shown once. It can read and ask; it can't change anything.</div>
      <p class="small">Add this to Claude Desktop (<span class="mono">claude_desktop_config.json</span>) or Cursor (<span class="mono">.cursor/mcp.json</span>):</p><pre id="cfg">${esc(cfg(r.token))}</pre>
      <p class="small">Claude Code: <span class="mono">claude mcp add linkiq -e LINKIQ_URL=${esc(location.origin)} -e LINKIQ_TOKEN=… -- .venv/bin/python -m linkiq.mcp_server</span></p>
      <button id="cp">Copy config</button>`;
    $("#cp").onclick = () => { navigator.clipboard.writeText($("#cfg").textContent); toast("Copied."); };
  });
  document.querySelectorAll("[data-rv]").forEach(b => b.onclick = () => guard(async () => { await api("DELETE", `/api/tokens/${b.dataset.rv}`); viewAI(); }));
}

function viewHow() {
  const s = S.me.sie;
  $("#view").innerHTML = `<div class="card"><h2>How LinkIQ answers</h2>
    <p class="muted small">Cheapest step first. Most questions never reach the LLM. The model never writes SQL: it fills a plan, and LinkIQ checks it against your schema and writes the SQL itself.</p>
    <ol class="steps">
      <li><b>Guard.</b> Requests to change data or reveal personal data are refused by rule; GLiClass on SIE catches odd phrasings.</li>
      <li><b>Follow-ups.</b> “only Brazil”, “by year instead”, “top 5” are expanded from your last answer, and you see how it was understood.</li>
      <li><b>Route.</b> MiniLM embeddings (SIE <span class="mono">encode</span>) shortlist tables; a cross-encoder (SIE <span class="mono">score</span>) reranks them.</li>
      <li><b>Filters.</b> Values profiled at connect time are matched in your question; GLiNER (SIE <span class="mono">extract</span>) spans are matched by meaning.</li>
      <li><b>Plan.</b> Rules read measure, grouping, time grain and top-N. If they can't, a small Qwen model on SIE writes a JSON plan for the shortlisted tables only.</li>
      <li><b>Check and run.</b> Every column is checked (shared tables only, personal columns refused), joins follow your foreign keys, values are bound, and the query runs in a READ ONLY transaction with a timeout.</li>
    </ol></div>
    <div class="card"><h3>Models on Superlinked SIE</h3><table><tbody>
      ${Object.entries(s.models).map(([k, v]) => `<tr><td>${esc(k)}</td><td class="mono">${esc(v)}</td></tr>`).join("")}
      <tr><td>SIE server</td><td class="mono">${esc(s.server)} · ${s.up ? "up" : "down"}</td></tr>
      <tr><td>Generation</td><td class="mono">${esc(s.generation)} · ${s.generation_up ? "up" : "down"}</td></tr>
      <tr><td>Calls so far</td><td class="mono">${esc(Object.entries(s.calls).map(([k, v]) => `${k} ${v}`).join(" · "))}</td></tr></tbody></table>
      ${s.up ? "" : `<div class="warn">SIE is down, so LinkIQ is using keyword routing and rules only. Start it with <span class="mono">make sie</span>.</div>`}</div>`;
}

boot();
