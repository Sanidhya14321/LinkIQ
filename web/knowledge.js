// The Knowledge base page (F30: links between sources, notes) and the Results page (stored demo and check runs).
import { $, $$, api, esc, toast, modal, tableHtml, listPager, codeBlock, when, fmtNum } from "./ui.js";

const KB_INTRO = "What LinkIQ knows across your sources: columns in different sources that hold the same values (found from the values, no model call) and notes people wrote. Answers that read a table show its notes.";

export async function viewKnowledge(ctx) {
  const {head, guard, ticket, loading} = ctx;
  loading("Knowledge base", KB_INTRO);
  const fresh = ticket();
  const [k, g] = await guard(() => Promise.all([api("GET", "/api/knowledge"), api("GET", "/api/knowledge/graph")])) || []; if (!k || !fresh()) return;
  const side = x => `<b>${esc(x.label)}</b> <span class="muted">· ${esc(x.table)}.</span><span class="mono">${esc(x.column)}</span>`;
  const label = id => (k.sources.find(s => s.id === id) || {}).label || "";
  $("#view").innerHTML = `${head("Knowledge base", KB_INTRO)}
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

// F45: the Connections graph. Sources on a circle, grouped by kind; one edge per pair of linked sources, labelled with
// how many values they share. Selecting a node lists what it offers (tables or tools) and what it links to.
const KIND = {database: "Database", dataset: "Dataset", system: "API / MCP"};
function graphCard(g) {
  if (!g || !g.nodes.length) return "";
  const W = 600, H = 520, cx = W / 2, cy = H / 2, n = g.nodes.length;
  const pairs = {};
  for (const l of g.links) {
    const key = [l.a.workspace, l.b.workspace].sort().join("|");
    (pairs[key] ||= {a: l.a.workspace, b: l.b.workspace, shared: 0, cols: []});
    pairs[key].shared = Math.max(pairs[key].shared, l.shared || 0);
    pairs[key].cols.push(`${l.a.column} = ${l.b.column}`);
  }
  const pos = layout(g.nodes, Object.values(pairs), W, H);
  const edges = Object.values(pairs).filter(e => pos[e.a] && pos[e.b]).map(e => {
    const [x1, y1] = pos[e.a], [x2, y2] = pos[e.b], mx = (x1 + x2) / 2 + (y2 - y1) * .12, my = (y1 + y2) / 2 - (x2 - x1) * .12;
    return `<g class="gedge" data-a="${esc(e.a)}" data-b="${esc(e.b)}"><path d="M${x1},${y1} Q${mx},${my} ${x2},${y2}" stroke-width="${Math.min(6, 1.2 + Math.log10(1 + e.shared))}"/>
      <title>${esc(e.cols.join("; "))} · ${fmtNum(e.shared)} shared values</title>
      <text x="${(x1 + 2 * mx + x2) / 4}" y="${(y1 + 2 * my + y2) / 4}">${fmtNum(e.shared)}</text></g>`;
  }).join("");
  const degree = id => Object.values(pairs).filter(e => e.a === id || e.b === id).length;
  const nodes = g.nodes.map(d => {
    const [x, y] = pos[d.id], right = x <= cx, r = 11 + Math.min(9, 2 * degree(d.id));
    return `<g class="gnode k-${esc(d.kind)}" data-id="${esc(d.id)}" tabindex="0" role="button" aria-label="${esc(d.label)}, ${esc(KIND[d.kind] || d.kind)}">
      <circle cx="${x}" cy="${y}" r="${r}"/><text x="${x + (right ? r + 6 : -r - 6)}" y="${y + 4}" text-anchor="${right ? "start" : "end"}">${esc(d.label)}</text></g>`;
  }).join("");
  const counts = Object.entries(KIND).map(([k, v]) => `<span class="glegend k-${k}"><i></i>${v} · ${g.nodes.filter(d => d.kind === k).length}</span>`).join("");
  return `<section class="card" id="graph"><div class="cardhead"><h2>Connections</h2>
      <p>Every source you can read, and which ones hold the same values (codes, names, ids), found by LinkIQ from the values with no model call. Select a source to see what it offers.</p></div>
    <div class="glegends">${counts}<span class="small muted">${fmtNum(Object.keys(pairs).length)} linked pairs · numbers are shared values</span></div>
    <div class="gwrap"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Graph of ${n} sources and ${Object.keys(pairs).length} links">${edges}${nodes}</svg>
      <aside id="gside" aria-live="polite"><p class="muted small">Select a source.</p></aside></div></section>`;
}

function wireGraph(g) {
  const svg = $("#graph svg"); if (!svg) return;
  const show = id => {
    const d = g.nodes.find(x => x.id === id); if (!d) return;
    $$(".gnode", svg).forEach(el => el.classList.toggle("on", el.dataset.id === id));
    $$(".gedge", svg).forEach(el => el.classList.toggle("on", el.dataset.a === id || el.dataset.b === id));
    const links = g.links.filter(l => l.a.workspace === id || l.b.workspace === id)
      .map(l => { const [me, other] = l.a.workspace === id ? [l.a, l.b] : [l.b, l.a]; return `<li><span class="mono">${esc(me.column)}</span> = <b>${esc(other.label)}</b> <span class="mono">${esc(other.column)}</span> <span class="muted">(${fmtNum(l.shared)})</span></li>`; });
    const offers = d.tools ? `<h3>Tools · ${d.tools.length}</h3><ul>${d.tools.slice(0, 12).map(t => `<li>${esc(t.title)}${t.read_only ? "" : ` <span class="pill warn">changes data</span>`}</li>`).join("")}${d.tools.length > 12 ? `<li class="muted">and ${d.tools.length - 12} more</li>` : ""}</ul>`
      : `<h3>Tables · ${d.tables.length}</h3><ul>${d.tables.slice(0, 12).map(t => `<li><span class="mono">${esc(t.name)}</span> <span class="muted">${t.rows != null ? fmtNum(t.rows) + " rows · " : ""}${t.columns} columns${t.protected ? ` · ${t.protected} protected` : ""}</span></li>`).join("")}${d.tables.length > 12 ? `<li class="muted">and ${d.tables.length - 12} more</li>` : ""}</ul>`;
    $("#gside").innerHTML = `<h3 class="gtitle">${esc(d.label)}</h3><p class="small muted">${esc(KIND[d.kind] || d.kind)} · ${esc(d.engine)}${d.role === "partner" ? " · shared by a partner" : ""}</p>
      ${offers}<h3>Links · ${links.length}</h3>${links.length ? `<ul>${links.join("")}</ul>` : `<p class="small muted">No shared values with other sources.</p>`}`;
  };
  svg.addEventListener("click", e => { const n = e.target.closest(".gnode"); if (n) show(n.dataset.id); });
  svg.addEventListener("keydown", e => { const n = e.target.closest(".gnode"); if (n && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); show(n.dataset.id); } });
  const busiest = [...g.nodes].sort((a, b) => g.links.filter(l => [l.a.workspace, l.b.workspace].includes(b.id)).length - g.links.filter(l => [l.a.workspace, l.b.workspace].includes(a.id)).length)[0];
  if (busiest) show(busiest.id);
}

// A small deterministic force layout: linked sources pull together, all sources push apart, everything stays in frame.
function layout(nodes, edges, W, H) {
  const P = {}, pad = 90;
  nodes.forEach((d, i) => { const a = 2 * Math.PI * i / nodes.length; P[d.id] = [W / 2 + 150 * Math.cos(a), H / 2 + 130 * Math.sin(a)]; });
  for (let it = 0; it < 400; it++) {
    const F = Object.fromEntries(nodes.map(d => [d.id, [0, 0]]));
    for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {
      const a = P[nodes[i].id], b = P[nodes[j].id], dx = a[0] - b[0], dy = a[1] - b[1], d2 = Math.max(dx * dx / 4 + dy * dy, 100), f = 16000 / d2;  // labels are wide: crowding sideways counts more
      const d = Math.sqrt(d2); F[nodes[i].id][0] += f * dx / d; F[nodes[i].id][1] += f * dy / d; F[nodes[j].id][0] -= f * dx / d; F[nodes[j].id][1] -= f * dy / d;
    }
    for (const e of edges) {
      const a = P[e.a], b = P[e.b]; if (!a || !b) continue;
      const dx = b[0] - a[0], dy = b[1] - a[1], f = 0.02 * (Math.sqrt(dx * dx + dy * dy) - 210);
      F[e.a][0] += f * dx / 100; F[e.a][1] += f * dy / 100; F[e.b][0] -= f * dx / 100; F[e.b][1] -= f * dy / 100;
    }
    const step = 1 - it / 400;
    for (const d of nodes) {
      const p = P[d.id], f = F[d.id];
      p[0] += step * (f[0] + 0.01 * (W / 2 - p[0])); p[1] += step * (f[1] + 0.01 * (H / 2 - p[1]));
      p[0] = Math.max(pad, Math.min(W - pad, p[0])); p[1] = Math.max(24, Math.min(H - 24, p[1])); 
    }
  }
  return P;
}
