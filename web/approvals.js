// The Approvals page (F35): data-changing tool calls waiting for an owner, and the person's own requests.
import { $, $$, api, esc, toast, skeleton, tableHtml, codeBlock, when, icon, plural, promptDialog, redacted } from "./ui.js";

const STATUS = {pending: ["warn", "Waiting"], approved: ["ok", "Approved"], rejected: ["bad", "Rejected"], expired: ["", "Expired"], failed: ["bad", "Failed"]};
const VIA = {session: "the web app", token: "Claude / Cursor", whatsapp: "WhatsApp"};

function itemHtml(a, label) {
  const [cls, word] = STATUS[a.status] || ["", a.status];
  const loose = Object.keys(a.arguments).filter(k => !a.grounded.includes(k));
  return `<li><div class="grow">
    <p class="row wrapgap"><b>${esc(a.title)}</b><span class="muted small">· ${esc(label(a.workspace))}</span><span class="pill ${cls}">${word}</span></p>
    <p class="small muted">Asked by ${esc(a.mine ? "you" : a.asked_by)} from ${esc(VIA[a.via] || a.via)} · ${when(a.created)}${a.status === "pending" ? ` · expires ${new Date(a.expires * 1000).toLocaleString()}` : ""}</p>
    ${a.question ? `<p>“${esc(a.question)}”</p>` : ""}
    ${codeBlock(JSON.stringify(a.arguments, null, 2), {label: "Copy inputs"})}
    <p class="small muted">These inputs are frozen: exactly this call runs if it is approved.${loose.length ? ` Not stated word for word in the question: ${esc(loose.join(", "))}.` : ""}</p>
    ${a.decided_by ? `<p class="small">${a.status === "rejected" ? "Rejected" : "Approved"} by ${esc(a.decided_by)} · ${when(a.decided)}${a.reason ? `: ${esc(a.reason)}` : ""}</p>` : ""}
    ${a.error ? `<p class="small">${icon("triangle-alert", 13)} ${esc(a.error)}</p>` : ""}
    ${a.result ? (a.result.rows.length === 1 && a.result.columns.length === 1 ? `<div class="tooltext">${redacted(a.result.rows[0][a.result.columns[0]])}</div>` : tableHtml(a.result.columns, a.result.rows, {pageSize: 10})) : ""}
    ${a.can_decide ? `<div class="actions"><button type="button" class="primary small" data-approve="${esc(a.id)}">${icon("check", 14)}Approve and run</button>
      <button type="button" class="small danger" data-reject="${esc(a.id)}">${icon("x", 14)}Reject</button></div>` : ""}
  </div></li>`;
}

export async function viewApprovals(ctx) {
  const {head, guard, ticket, sources, onCount} = ctx;
  $("#view").innerHTML = `${head("Approvals", "")}<div class="card">${skeleton()}</div>`;
  const fresh = ticket();
  const data = await guard(() => api("GET", "/api/approvals")); if (!data || !fresh()) return;
  onCount(data.pending);
  const label = id => (sources.find(s => s.id === id) || {}).label || id;
  const mine = data.items.filter(a => a.can_decide), rest = data.items.filter(a => !a.can_decide);
  $("#view").innerHTML = `${head("Approvals", "Tool calls that may change data, asked by someone who can't run them alone: a member, Claude / Cursor, or WhatsApp. An owner of the source approves (the frozen call runs once) or rejects each one, from here only.")}
    <div class="card"><h2>Waiting for you <span class="muted small">· ${plural(mine.length, "request")}</span></h2>
      <ul class="notes">${mine.map(a => itemHtml(a, label)).join("") || `<li class="muted small">Nothing to approve.</li>`}</ul></div>
    <div class="card"><h2>All requests</h2>
      <ul class="notes">${rest.map(a => itemHtml(a, label)).join("") || `<li class="muted small">No other requests.</li>`}</ul></div>`;
  const again = () => viewApprovals(ctx);
  $$("[data-approve]").forEach(b => b.onclick = () => {
    const a = data.items.find(x => x.id === b.dataset.approve);
    if (!confirm(`Run “${a.title}” in ${label(a.workspace)} with these inputs? It may change data.`)) return;
    guard(async () => { const r = await api("POST", `/api/approvals/${a.id}/approve`); toast(r.status === "approved" ? "Approved: the call ran." : `The call failed: ${r.error}`); again(); });
  });
  $$("[data-reject]").forEach(b => b.onclick = async () => {
    const a = data.items.find(x => x.id === b.dataset.reject);
    const reason = await promptDialog({title: `Reject “${a.title}”?`, label: "Reason (the person who asked sees it)", action: "Reject"});
    if (reason == null) return;
    guard(async () => { await api("POST", `/api/approvals/${a.id}/reject`, {reason}); toast("Rejected."); again(); });
  });
}
