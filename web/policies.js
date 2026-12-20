// F46: Policies. Ask the policy documents you read in full; answers cite numbered passages (GraphRAG on SIE).
import { $, api, esc, fmtNum } from "./ui.js";

const INTRO = "Questions about company policies, answered only from policy documents you read in full. Every answer cites its passages; if a number or citation can't be checked, you get the passages instead.";

export async function viewPolicies(ctx) {
  const {head, guard, ticket, loading} = ctx;
  loading("Policies", INTRO);
  const fresh = ticket();
  const g = await guard(() => api("GET", "/api/policies/graph")); if (!g || !fresh()) return;
  $("#view").innerHTML = `${head("Policies", INTRO)}
    <div class="facts"><div><b>${fmtNum(g.documents)}</b><span>documents</span></div><div><b>${fmtNum(g.chunks)}</b><span>passages</span></div>
      <div><b>${fmtNum(g.entities)}</b><span>entities</span></div><div><b>${fmtNum(g.edges)}</b><span>links between passages</span></div></div>
    <section class="card"><form id="pf" class="noteform"><label class="sr-only" for="pq">Question</label>
      <input id="pq" maxlength="500" required placeholder="${g.chunks ? "e.g. When can I cancel a flexible stay for free?" : "No policy documents you can read in full yet."}">
      <button class="primary" type="submit"${g.chunks ? "" : " disabled"}>Ask</button></form>
      <div id="pa" aria-live="polite"></div>
      <p class="small muted">${g.sources.length ? `From ${esc(g.sources.join(", "))}.` : ""} ${g.top_entities.length ? `Top entities: ${esc(g.top_entities.map(e => e.name).join(", "))}.` : ""}</p></section>`;
  $("#pf").onsubmit = e => { e.preventDefault(); guard(async () => {
    $("#pa").innerHTML = `<p class="muted small">Searching…</p>`;
    const r = await api("POST", "/api/policies/ask", {question: $("#pq").value});
    const cites = (r.citations || []).map((c, i) => `<details><summary>[${i + 1}] <b>${esc(c.title)}</b> <span class="muted small">· ${esc(c.label)}</span></summary><p class="small">${esc(c.text)}</p></details>`).join("");
    const lead = r.answer ? `<p>${esc(r.answer)}</p>` : `<p class="muted">${esc(r.message || "No checked answer; the closest passages are below.")}</p>`;
    $("#pa").innerHTML = lead + cites + `<details><summary class="small muted">How it was answered</summary><ul class="small">${(r.trace || []).map(t => `<li>${esc(t.step)}${t.model ? ` · ${esc(t.model)}` : ""}${t.ms != null ? ` · ${t.ms} ms` : ""}${t.result || t.how ? ` · ${esc(t.result || t.how)}` : ""}</li>`).join("")}</ul></details>`;
  }); };
}
