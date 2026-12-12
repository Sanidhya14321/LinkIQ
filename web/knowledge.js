// The Knowledge base page (F30: links between sources, notes) and the Results page (stored demo and check runs).
import { $, $$, api, esc, toast, modal, skeleton, tableHtml, codeBlock, when, icon, fmtNum } from "./ui.js";

export async function viewKnowledge({head, guard, ticket}) {
  $("#view").innerHTML = `${head("Knowledge base", "")}<div class="card">${skeleton()}</div>`;
  const fresh = ticket();
  const k = await guard(() => api("GET", "/api/knowledge")); if (!k || !fresh()) return;
  const side = x => `<b>${esc(x.label)}</b> <span class="muted">· ${esc(x.table)}.</span><span class="mono">${esc(x.column)}</span>`;
  const label = id => (k.sources.find(s => s.id === id) || {}).label || "";
  $("#view").innerHTML = `${head("Knowledge base", "What LinkIQ knows across your sources: columns in different sources that hold the same values, found from the values themselves with no model call, and notes people wrote. Answers that read a table show its notes, and a place named in a question finds its coordinates here.")}
    <div class="facts"><div><b>${fmtNum(k.sources.length)}</b><span>sources read</span></div><div><b>${fmtNum(k.links.length)}</b><span>links between sources</span></div><div><b>${fmtNum(k.notes.length)}</b><span>notes</span></div></div>
    <div class="card flush"><div class="cardhead"><h2>Links between sources</h2></div>
      ${tableHtml([{key: "a", label: "Column", value: l => l.a.label + l.a.column, render: l => `<td class="cellwrap">${side(l.a)}</td>`},
                   {key: "b", label: "Holds the same values as", value: l => l.b.label + l.b.column, render: l => `<td class="cellwrap">${side(l.b)}</td>`},
                   {key: "examples", label: "For example", sort: false, render: l => `<td class="small mono cellwrap">${esc((l.examples || []).join(", "))}</td>`},
                   {key: "shared", label: "Shared values", num: true, value: l => l.shared ?? 0, render: l => `<td class="num">${l.shared != null ? fmtNum(l.shared) : ""}</td>`}],
                  k.links, {pageSize: 10, flush: true, empty: "No links yet: connect two sources that share keys (codes, names, ids)."})}</div>
    <div class="card"><h2>Notes</h2>
      <form id="nf" class="noteform"><label class="sr-only" for="nws">Source</label><select id="nws" required>${k.sources.map(s => `<option value="${s.id}">${esc(s.label)}</option>`).join("")}</select>
        <label class="sr-only" for="ntx">Note</label><input id="ntx" maxlength="1000" required placeholder="What should everyone know about this source?">
        <button class="primary" type="submit">${icon("plus", 14)}Add note</button></form>
      <ul class="notes">${k.notes.map(n => `<li><div class="grow"><p>${esc(n.text)}</p><p class="small muted">${esc(label(n.ws))}${n.tbl ? ` · ${esc(n.tbl)}` : ""}${n.author ? ` · ${esc(n.author)}` : ""} · ${when(n.created)}</p></div>
        <button type="button" class="small ghost danger" data-dn="${n.id}" aria-label="Delete note">${icon("trash-2", 14)}</button></li>`).join("") || `<li class="muted small">No notes yet.</li>`}</ul></div>`;
  $("#nf").onsubmit = e => { e.preventDefault(); guard(async () => { await api("POST", "/api/knowledge/notes", {workspace: $("#nws").value, text: $("#ntx").value}); toast("Note added."); viewKnowledge({head, guard, ticket}); }); };
  $$("[data-dn]").forEach(b => b.onclick = () => guard(async () => { await api("DELETE", `/api/knowledge/notes/${b.dataset.dn}`); viewKnowledge({head, guard, ticket}); }));
}

const MARK = {right: ["ok", "Right"], ok: ["ok", "Passed"], asked: ["accent", "Asked back"], wrong: ["bad", "Wrong"], failed: ["bad", "Failed"]};
const KEEP = {all: () => true, questions: r => ["right", "asked", "wrong"].includes(r.status), checks: r => ["ok", "failed"].includes(r.status),
              problems: r => !["right", "ok"].includes(r.status)};

export async function viewResults(ctx, id) {
  const {head, guard, ticket} = ctx;
  $("#view").innerHTML = `${head("Results", "")}<div class="card">${skeleton()}</div>`;
  const fresh = ticket();
  const list = await guard(() => api("GET", "/api/findings")); if (!list || !fresh()) return;
  const intro = "Every question and check of a run, with the answer LinkIQ gave and how it was checked: against SQL on the same databases, the files, or the live APIs.";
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
      f.items.filter(KEEP[which]), {pageSize: 25, flush: true, empty: "Nothing here."});
  };
  $("#view").innerHTML = `${head("Results", intro)}
    ${list.findings.length > 1 ? `<p class="row"><label class="small muted" for="rsel">Run</label><select id="rsel" class="auto">${list.findings.map(x => `<option value="${x.id}" ${x.id === pick ? "selected" : ""}>${esc(x.title)}</option>`).join("")}</select></p>` : ""}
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
      ${r.columns && r.rows?.length ? tableHtml(r.columns, r.rows, {pageSize: 10}) + `<p class="small muted">${fmtNum(r.row_count)} rows in the answer${r.row_count > r.rows.length ? `; the first ${r.rows.length} are kept here` : ""}.</p>` : ""}
      ${r.sql ? codeBlock(r.sql, {label: "Copy SQL"}) : ""}
      ${r.steps?.length ? `<h3>Steps</h3><ol class="small">${r.steps.map(x => `<li>${esc(x.label || "")}: ${esc(x.question || res(x.call || ""))}</li>`).join("")}</ol>` : ""}
      ${r.trace?.length ? `<h3>How it was answered</h3><ol class="small trace">${r.trace.map(t => `<li><b>${esc(t.step)}</b> ${esc(t.how || "")}${t.result ? ` → ${esc(res(t.result))}` : ""}</li>`).join("")}</ol>` : ""}
      ${r.detail != null && !["right", "ok"].includes(r.status) ? `<h3>Detail</h3>${codeBlock(JSON.stringify(r.detail, null, 2))}` : ""}
      <div class="foot"><button type="button" data-close>Close</button></div>`, null, "wide");
  });
}
