// The Knowledge base page (F30: links between sources, notes) and the Results page (stored demo and check runs).
import { $, $$, api, esc, toast, modal, tableHtml, listPager, codeBlock, when, fmtNum } from "./ui.js";

const KB_INTRO = "What LinkIQ knows across your sources: columns in different sources that hold the same values (found from the values, no model call) and notes people wrote. Answers that read a table show its notes.";

export async function viewKnowledge(ctx) {
  const {head, guard, ticket, loading} = ctx;
  loading("Connections", KB_INTRO);
  const fresh = ticket();
  const [k, g] = await guard(() => Promise.all([api("GET", "/api/knowledge"), api("GET", "/api/knowledge/graph")])) || []; if (!k || !fresh()) return;
  const side = x => `<b>${esc(x.label)}</b><br><span class="mono small muted" title="${esc(x.table)}.${esc(x.column)}">${esc(col(x))}</span>`;
  const label = id => (k.sources.find(s => s.id === id) || {}).label || "";
  $("#view").innerHTML = `${head("Connections", KB_INTRO)}
    <div class="facts"><div><b>${fmtNum(k.sources.length)}</b><span>sources read</span></div><div><b>${fmtNum(k.links.length)}</b><span>links between sources</span></div><div><b>${fmtNum(k.notes.length)}</b><span>notes</span></div></div>
    ${graphCard(g)}
    <div class="card flush"><div class="cardhead"><h2>Links between sources</h2></div>
      ${tableHtml([{key: "a", label: "Column", value: l => l.a.label + l.a.column, render: l => `<td class="cellwrap">${side(l.a)}</td>`},
                   {key: "b", label: "Holds the same values as", value: l => l.b.label + l.b.column, render: l => `<td class="cellwrap">${side(l.b)}</td>`},
                   {key: "examples", label: "For example", sort: false, render: l => `<td class="small mono cellwrap">${esc((l.examples || []).join(", "))}</td>`},
                   {key: "shared", label: "Shared values", num: true, value: l => l.shared ?? 0, render: l => `<td class="num">${l.shared != null ? fmtNum(l.shared) : ""}</td>`}],
                  k.links, {flush: true, unit: "links", empty: "No links yet: connect two sources that share keys (codes, names, ids)."})}</div>
    <section class="card" id="notes"><div class="cardhead"><h2>Notes</h2></div>
      <form id="nf" class="noteform"><label class="sr-only" for="nws">Source</label><select id="nws" required>${k.sources.map(s => `<option value="${s.id}">${esc(s.label)}</option>`).join("")}</select>
        <label class="sr-only" for="ntx">Note</label><input id="ntx" maxlength="1000" required placeholder="What should everyone know about this source?">
        <button class="primary" type="submit">Add note</button></form>
      <ul class="notes">${k.notes.map(n => `<li><div class="grow"><p>${esc(n.text)}</p><p class="small muted">${esc(label(n.ws))}${n.tbl ? ` · ${esc(n.tbl)}` : ""}${n.author ? ` · ${esc(n.author)}` : ""} · ${when(n.created)}</p></div>
        <button type="button" class="small ghost danger" data-dn="${n.id}">Delete</button></li>`).join("") || `<li class="muted small">No notes yet.</li>`}</ul></section>`;
  wireGraph(g);
  listPager("#notes .notes > li", {unit: "notes"});
  $("#nf").onsubmit = e => { e.preventDefault(); guard(async () => { await api("POST", "/api/knowledge/notes", {workspace: $("#nws").value, text: $("#ntx").value}); toast("Note added."); viewKnowledge(ctx); }); };
  $("#notes").addEventListener("click", e => { const b = e.target.closest("[data-dn]"); if (b) guard(async () => { await api("DELETE", `/api/knowledge/notes/${b.dataset.dn}`); viewKnowledge(ctx); }); });
}

const MARK = {right: ["ok", "Right"], ok: ["ok", "Passed"], asked: ["accent", "Asked back"], wrong: ["bad", "Wrong"], failed: ["bad", "Failed"]};
const KEEP = {all: () => true, questions: r => ["right", "asked", "wrong"].includes(r.status), checks: r => ["ok", "failed"].includes(r.status),
              problems: r => !["right", "ok"].includes(r.status)};

export async function viewResults(ctx, id) {
  const {head, guard, ticket, loading} = ctx;
  const intro = "Every question and check of a run, with the answer LinkIQ gave and how it was checked: against SQL on the same databases, the files, or the live APIs.";
  loading("Results", intro);
  const fresh = ticket();
  const list = await guard(() => api("GET", "/api/findings")); if (!list || !fresh()) return;
  if (!list.findings.length) {
    $("#view").innerHTML = `${head("Results", intro)}<div class="card"><p class="muted">No runs stored yet. Run <code>make demo</code> to prove every feature on this account.</p></div>`;
    return;
  }
  const pick = id || list.findings[0].id;
  const f = await guard(() => api("GET", `/api/findings/${pick}`)); if (!f || !fresh()) return;
  const s = f.summary;
  const draw = which => {
    $("#ritems").innerHTML = tableHtml([
      {key: "status", label: "Result", render: r => `<td><span class="pill ${MARK[r.status][0]}">${MARK[r.status][1]}</span></td>`},
      {key: "feature", label: "Feature", render: r => `<td class="small nowrap">${esc(r.feature)}</td>`},
      {key: "what", label: "Question or check", render: r => `<td class="cellwrap"><button type="button" class="linkbtn" data-ri="${f.items.indexOf(r)}">${esc(r.what)}</button></td>`},
      {key: "ms", label: "Time", num: true, render: r => `<td class="num small">${r.ms ? fmtNum(r.ms) + " ms" : ""}</td>`},
      {key: "credits", label: "Credits", num: true, render: r => `<td class="num small">${r.ms ? (r.credits ? fmtNum(r.credits) : "free") : ""}</td>`}],
      f.items.filter(KEEP[which]), {flush: true, unit: "results", empty: "Nothing here."});
  };
  $("#view").innerHTML = `${head("Results", intro)}
    ${list.findings.length > 1 ? `<p class="row toolbar"><label for="rsel">Run</label><select id="rsel" class="auto">${list.findings.map(x => `<option value="${x.id}" ${x.id === pick ? "selected" : ""}>${esc(x.title)}</option>`).join("")}</select></p>` : ""}
    <div class="facts">
      <div><b>${s.right}<small> / ${s.questions}</small></b><span>questions right</span></div>
      <div><b>${s.wrong}</b><span>wrong · ${s.asked} asked back</span></div>
      <div><b>${s.checks_ok}<small> / ${s.checks}</small></b><span>checks passed</span></div>
      <div><b>${s.free}</b><span>answers with no model call</span></div>
      <div><b>$${Number(s.usd || 0).toFixed(3)}</b><span>${fmtNum(s.credits || 0)} SIE credits</span></div></div>
    <div class="card flush"><div class="cardhead wrapgap"><h2>${esc(f.title)}</h2><div class="seg" role="group" aria-label="Show">${[["all", "All"], ["questions", "Questions"], ["checks", "Checks"], ["problems", "Not right"]].map(([k, l], i) => `<button type="button" class="${i ? "" : "on"}" data-rf="${k}" aria-pressed="${!i}">${l}</button>`).join("")}</div></div>
      <div id="ritems"></div></div>`;
  draw("all");
  $("#rsel")?.addEventListener("change", e => viewResults(ctx, e.target.value));
  $$("[data-rf]").forEach(b => b.onclick = () => { $$("[data-rf]").forEach(x => { x.classList.toggle("on", x === b); x.setAttribute("aria-pressed", String(x === b)); }); draw(b.dataset.rf); });
  $("#ritems").addEventListener("click", e => {
    const b = e.target.closest("[data-ri]"); if (!b) return;
    const r = f.items[+b.dataset.ri];
    const res = t => typeof t === "string" ? t : JSON.stringify(t);
    modal(`<h2>${esc(r.what)}</h2><p class="small">${esc(r.feature)} · ${MARK[r.status][1]}${r.source ? ` · ${esc(r.source)}` : ""}${r.planner ? ` · planner: ${esc(r.planner)}` : ""}${r.ms ? ` · ${fmtNum(r.ms)} ms` : ""}</p>
      ${r.message ? `<p>${esc(r.message)}</p>` : ""}
      ${r.columns && r.rows?.length ? tableHtml(r.columns, r.rows) + `<p class="small muted">${fmtNum(r.row_count)} rows in the answer${r.row_count > r.rows.length ? `; the first ${r.rows.length} are kept here` : ""}.</p>` : ""}
      ${r.sql ? codeBlock(r.sql, {label: "Copy SQL"}) : ""}
      ${r.steps?.length ? `<h3>Steps</h3><ol class="small">${r.steps.map(x => `<li>${esc(x.label || "")}: ${esc(x.question || res(x.call || ""))}</li>`).join("")}</ol>` : ""}
      ${r.trace?.length ? `<h3>How it was answered</h3><ol class="small trace">${r.trace.map(t => `<li><b>${esc(t.step)}</b> ${esc(t.how || "")}${t.result ? ` → ${esc(res(t.result))}` : ""}</li>`).join("")}</ol>` : ""}
      ${r.detail != null && !["right", "ok"].includes(r.status) ? `<h3>Detail</h3>${codeBlock(JSON.stringify(r.detail, null, 2))}` : ""}
      <div class="foot"><button type="button" data-close>Close</button></div>`, null, "wide");
  });
}

// F45: the Connections graph, drawn on a canvas by Cytoscape.js (web/vendor). Rings by number of links; edge width shows how many values two sources share. Selecting a source
// (click, or the picker for keyboards) lists what it offers and what it links to.
const KIND = {database: "Database", dataset: "Dataset", system: "API / MCP"};
const col = end => `${(end.table || "").split(".").pop()}.${end.column}`;  // the same column name is in several tables
const pairsOf = g => {
  const pairs = {};
  for (const l of g.links) {
    const key = [l.a.workspace, l.b.workspace].sort().join("|");
    (pairs[key] ||= {a: l.a.workspace, b: l.b.workspace, shared: 0, cols: []});
    pairs[key].shared = Math.max(pairs[key].shared, l.shared || 0);
    pairs[key].cols.push(`${l.a.column} = ${l.b.column}`);
  }
  return Object.values(pairs);
};
export function graphCard(g) {
  if (!g || !g.nodes.length) return "";
  const pairs = pairsOf(g);
  const counts = Object.entries(KIND).map(([k, v]) => `<span class="glegend k-${k}"><i></i>${v} · ${g.nodes.filter(d => d.kind === k).length}</span>`).join("");
  return `<section class="card" id="graph"><div class="cardhead"><h2>Source map</h2>
      <p>Every source you can read, and which ones hold the same values (codes, names, ids), found by LinkIQ from the values with no model call. Thicker lines share more values. Select a source to see what it offers.</p></div>
    <div class="glegends">${counts}<span class="small muted">${fmtNum(pairs.length)} linked pairs</span><span class="grow"></span>
      <label class="small muted" for="gpick">Source</label><select id="gpick">${[...g.nodes].sort((a, b) => a.label.localeCompare(b.label)).map(d => `<option value="${esc(d.id)}">${esc(d.label)}</option>`).join("")}</select></div>
    <div class="gwrap"><div class="gstage"><div id="gcanvas" role="img" aria-label="Graph of ${g.nodes.length} sources and ${pairs.length} links"></div>
      <div class="gzoom"><button class="ghost small" data-z="in" aria-label="Zoom in">+</button><button class="ghost small" data-z="out" aria-label="Zoom out">−</button><button class="ghost small" data-z="fit">Fit</button></div></div>
      <aside id="gside" aria-live="polite"><p class="muted small">Select a source.</p></aside></div></section>`;
}

let cyLoad;
const loadCy = () => cyLoad ||= window.cytoscape ? Promise.resolve() : new Promise((ok, no) => {
  const s = document.createElement("script"); s.src = "/static/vendor/cytoscape.min.js"; s.onload = ok; s.onerror = no; document.head.append(s);
});

export async function wireGraph(g) {
  const box = $("#gcanvas"); if (!box) return;
  try { await loadCy(); } catch { box.innerHTML = `<p class="muted small">The graph couldn't load; the table below lists every link.</p>`; return; }
  // Cytoscape reads only hex/rgb, and the theme uses oklch: paint each variable on a 1-px canvas and read it back.
  // light-dark() resolves only on an element, so a hidden probe takes each variable as its colour first.
  const px = document.createElement("canvas").getContext("2d", {willReadFrequently: true}), probe = document.createElement("i");
  probe.hidden = true; box.append(probe);
  const v = n => { probe.style.color = `var(${n})`; const c = getComputedStyle(probe).color;
    px.clearRect(0, 0, 1, 1); px.fillStyle = "#000"; px.fillStyle = c; px.fillRect(0, 0, 1, 1);
    const [r, g2, b] = px.getImageData(0, 0, 1, 1).data; return `rgb(${r},${g2},${b})`; };
  const styles = () => { const color = {database: v("--plot"), dataset: v("--warn"), system: v("--g-system")}, other = v("--muted"); return [
      {selector: "node", style: {"background-color": ele => color[ele.data("kind")] || other, "background-opacity": .3, "border-width": 2,
        "border-color": ele => color[ele.data("kind")] || other, width: "data(size)", height: "data(size)", label: "data(label)", color: v("--text"),
        "font-size": 15, "font-family": getComputedStyle(document.body).fontFamily, "text-valign": "bottom", "text-margin-y": 6,
        "text-outline-color": v("--sunk") || v("--surface"), "text-outline-width": 3, "transition-property": "background-opacity, opacity", "transition-duration": "150ms"}},
      {selector: "edge", style: {width: "data(w)", "line-color": v("--line-2") || v("--line"), "curve-style": "bezier", opacity: .85,
        label: "data(label)", "font-size": 12, color: v("--muted"), "text-outline-color": v("--sunk") || v("--surface"), "text-outline-width": 3, "text-rotation": "autorotate"}},
      {selector: ".dim", style: {opacity: .15}},
      {selector: "node.on", style: {"background-opacity": .95, "font-weight": 600, "border-width": 3}},
      {selector: "edge.on", style: {"line-color": v("--accent"), color: v("--text"), opacity: 1, "font-weight": 600}},
  ]; };
  const pairs = pairsOf(g), degree = id => pairs.filter(e => e.a === id || e.b === id).length;
  const ids = new Set(g.nodes.map(d => d.id));
  const cy = window.cytoscape({
    container: box, userZoomingEnabled: false, boxSelectionEnabled: false, minZoom: .4, maxZoom: 2.5,  // wheel scrolls the page
    elements: [
      ...g.nodes.map(d => ({data: {id: d.id, label: d.label, kind: d.kind, size: 26 + 6 * Math.min(5, degree(d.id))}})),
      ...pairs.filter(e => ids.has(e.a) && ids.has(e.b)).map(e => ({data: {id: `${e.a}|${e.b}`, source: e.a, target: e.b, shared: e.shared, label: fmtNum(e.shared),
        w: Math.min(8, 1.5 + 1.6 * Math.log10(1 + e.shared)), tip: e.cols.join("; ")}})),
    ],
    style: styles(),
  });
  // Linked sources by a force layout in the middle; sources with no links evenly on a ring around them.
  const linked = cy.nodes().filter(n => n.degree() > 0), alone = cy.nodes().filter(n => n.degree() === 0);
  linked.union(linked.connectedEdges()).layout({name: "circle", animate: false}).run();
  linked.union(linked.connectedEdges()).layout({name: "cose", randomize: false, animate: false, idealEdgeLength: () => 150, nodeRepulsion: () => 600000, nodeOverlap: 30, padding: 20}).run();
  const bb = linked.boundingBox(), cx = (bb.x1 + bb.x2) / 2, cyy = (bb.y1 + bb.y2) / 2, r = Math.max(bb.w, bb.h) / 2 + 90;
  alone.forEach((n, i) => { const a = -Math.PI / 2 + 2 * Math.PI * i / alone.length; n.position({x: cx + r * Math.cos(a), y: cyy + r * Math.sin(a) * .7}); });
  cy.fit(undefined, 24);
  // the theme switch changes data-theme on <html>; "system" follows the OS: repaint with the new colours
  const repaint = () => box.isConnected ? cy.style(styles()) : (seen.disconnect(), media.removeEventListener("change", repaint));
  const seen = new MutationObserver(repaint), media = matchMedia("(prefers-color-scheme: dark)");
  seen.observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]}); media.addEventListener("change", repaint);
  const focus = id => { const n = cy.getElementById(id);
    cy.elements().removeClass("on dim"); cy.elements().not(n.closedNeighborhood()).addClass("dim"); n.addClass("on"); n.connectedEdges().addClass("on"); };
  const show = id => {
    const d = g.nodes.find(x => x.id === id); if (!d) return;
    focus(id); $("#gpick").value = id;
    const links = g.links.filter(l => l.a.workspace === id || l.b.workspace === id)
      .map(l => { const [me, other] = l.a.workspace === id ? [l.a, l.b] : [l.b, l.a]; return `<li><span class="mono">${esc(col(me))}</span> = <b>${esc(other.label)}</b> <span class="mono">${esc(col(other))}</span> <span class="muted">(${fmtNum(l.shared)})</span></li>`; });
    const offers = d.tools ? `<h3>Tools · ${d.tools.length}</h3><ul>${d.tools.slice(0, 12).map(t => `<li>${esc(t.title)}${t.read_only ? "" : ` <span class="pill warn">changes data</span>`}</li>`).join("")}${d.tools.length > 12 ? `<li class="muted">and ${d.tools.length - 12} more</li>` : ""}</ul>`
      : `<h3>Tables · ${d.tables.length}</h3><ul>${d.tables.slice(0, 12).map(t => `<li><span class="mono">${esc(t.name)}</span> <span class="muted">${t.rows != null ? fmtNum(t.rows) + " rows · " : ""}${t.columns} columns${t.protected ? ` · ${t.protected} protected` : ""}</span></li>`).join("")}${d.tables.length > 12 ? `<li class="muted">and ${d.tables.length - 12} more</li>` : ""}</ul>`;
    $("#gside").innerHTML = `<h3 class="gtitle">${esc(d.label)}</h3><p class="small muted">${esc(KIND[d.kind] || d.kind)} · ${esc(d.engine)}${d.role === "partner" ? " · shared by a partner" : ""}</p>
      <div>${offers}</div><div><h3>Links · ${links.length}</h3>${links.length ? `<ul>${links.join("")}</ul>` : `<p class="small muted">No shared values with other sources.</p>`}</div>`;
  };
  let picked = null;
  cy.on("tap", "node", e => { picked = e.target.id(); show(picked); });
  cy.on("mouseover", "node", e => { focus(e.target.id()); box.style.cursor = "pointer"; });
  cy.on("mouseout", "node", () => { box.style.cursor = ""; if (picked) focus(picked); });
  cy.on("mouseover", "edge", e => { box.title = `${e.target.data("tip")} · ${fmtNum(e.target.data("shared"))} shared values`; });
  cy.on("mouseout", "edge", () => { box.title = ""; });
  $("#gpick").onchange = e => { picked = e.target.value; show(picked); };
  $$("#graph [data-z]").forEach(b => b.onclick = () => b.dataset.z === "fit" ? cy.fit(undefined, 40)
    : cy.zoom({level: cy.zoom() * (b.dataset.z === "in" ? 1.25 : .8), renderedPosition: {x: box.clientWidth / 2, y: box.clientHeight / 2}}));
  const busiest = [...g.nodes].sort((a, b) => degree(b.id) - degree(a.id))[0];
  if (busiest) { picked = busiest.id; show(picked); }
}
