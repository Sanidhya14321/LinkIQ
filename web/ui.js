// Shared UI helpers: DOM, API, toasts, dialogs, tables, redaction marks. No framework, no build step.
import { icon } from "./icons.js";
import { fmtNum } from "./narrate.js";

export { icon, fmtNum };
export const $ = (s, el = document) => el.querySelector(s);
export const $$ = (s, el = document) => [...el.querySelectorAll(s)];
export const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
export const human = k => String(k).replace(/_/g, " ");
export const plural = (n, word, many = word + "s") => `${fmtNum(n)} ${n === 1 ? word : many}`;

export async function api(method, path, body) {
  const r = await fetch(path, { method, headers: body ? {"Content-Type": "application/json"} : {}, body: body ? JSON.stringify(body) : undefined });
  const isJson = (r.headers.get("content-type") || "").includes("json");
  const data = isJson ? await r.json() : await r.text();
  if (!r.ok) { const e = new Error(data?.error?.message || `Request failed (${r.status})`); e.code = data?.error?.code; e.status = r.status; throw e; }
  const credits = r.headers.get("x-linkiq-sie-credits");  // what this request's Superlinked SIE calls cost
  if (credits && data && typeof data === "object" && !Array.isArray(data)) data._sie = {credits: +credits, calls: +r.headers.get("x-linkiq-sie-calls")};
  return data;
}

export function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("on");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("on"), 3600);
}

/** A dialog for tasks that need protected focus (connecting, confirming). Esc and the backdrop close it. */
export function modal(html, onMount, cls = "") {
  const bg = document.createElement("div"); bg.className = "modal-bg";
  bg.innerHTML = `<div class="modal ${cls}" role="dialog" aria-modal="true">${html}</div>`;
  const close = () => { bg.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = e => { if (e.key === "Escape") close(); };
  bg.addEventListener("click", e => { if (e.target === bg || e.target.closest("[data-close]")) close(); });
  document.addEventListener("keydown", onKey);
  document.body.append(bg); onMount?.(bg, close);
  setTimeout(() => $("input:not([type=hidden]):not([type=checkbox]), select, textarea", bg)?.focus(), 30);
  return bg;
}

export const spinner = (text = "") => `<span class="spin" aria-hidden="true"></span>${text ? ` <span class="muted small">${esc(text)}</span>` : ""}`;
export const skeleton = () => `<div class="skel" aria-hidden="true"><i></i><i></i><i></i></div>`;

const MASKED = /\[(email|phone number|person|street address|credit card number|iban)\]/g;
/** Escaped text, with LinkIQ's masked spans drawn as redaction marks. */
export const redacted = v => esc(v).replace(MASKED, (_, kind) => `<span class="redact" title="${kind} masked by LinkIQ">${icon("eye-off", 11)}${kind}</span>`);

export function cell(v) {
  if (typeof v === "number") return `<td class="num">${esc(fmtNum(v))}</td>`;
  return `<td>${v == null ? `<span class="faint">–</span>` : redacted(v)}</td>`;
}
export function tableHtml(cols, rows) {
  const numeric = cols.map(c => rows.length && rows.every(r => r[c] == null || typeof r[c] === "number"));
  return `<div class="tablewrap"><table><thead><tr>${cols.map((c, i) => `<th class="${numeric[i] ? "num" : ""}">${esc(human(c))}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(r => `<tr>${cols.map(c => cell(r[c])).join("")}</tr>`).join("")}</tbody></table></div>`;
}

export function copy(text) { navigator.clipboard.writeText(text).then(() => toast("Copied."), () => toast("Couldn't copy. Select the text instead.")); }
export const ago = t => {
  const s = Math.max(0, Date.now() / 1000 - t);
  return s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : new Date(t * 1000).toLocaleDateString();
};
