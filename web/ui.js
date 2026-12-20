// Shared UI helpers: DOM, API, toasts, dialogs, tables, redaction marks. No framework, no build step.
import { icon } from "./icons.js";
import { fmtNum } from "./narrate.js";

export { icon, fmtNum };
export const $ = (s, el = document) => el.querySelector(s);
export const $$ = (s, el = document) => [...el.querySelectorAll(s)];
export const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
export const human = k => String(k).replace(/_/g, " ");
// A column heading: "avg_price_eur" reads "Avg price EUR"; short codes (EUR, USD, ID, ISO, IATA) in capitals.
const CODES = /\b(eur|usd|gbp|inr|id|iso|iata|icao|url|ml|sql|api|mcp)\b/gi;
export const heading = k => { const h = human(k).replace(CODES, w => w.toUpperCase()); return h.charAt(0).toUpperCase() + h.slice(1); };
export const plural = (n, word, many = word + "s") => `${fmtNum(n)} ${n === 1 ? word : many}`;

// What a failed request says when the server gives no message of its own.
const FALLBACK = {401: "Your session ended. Sign in again.", 403: "You don't have access to that.", 404: "That isn't there any more. Reload the page.",
  413: "That's too large to send.", 429: "Too many requests. Wait a moment and try again."};

export async function api(method, path, body) {
  let r;
  try { r = await fetch(path, { method, headers: body ? {"Content-Type": "application/json"} : {}, body: body ? JSON.stringify(body) : undefined }); }
  catch { const e = new Error(navigator.onLine === false ? "You're offline. Reconnect and try again." : "Can't reach LinkIQ. Check your connection and try again."); e.status = 0; e.code = "network"; throw e; }
  const isJson = (r.headers.get("content-type") || "").includes("json");
  let data = null, unreadable = false;
  try { data = isJson ? await r.json() : await r.text(); } catch { unreadable = true; }  // an empty or cut-off body
  if (!r.ok) {
    const e = new Error(data?.error?.message || FALLBACK[r.status] || (r.status >= 500 ? `LinkIQ hit a server error (${r.status}). Try again in a moment.` : `Request failed (${r.status}).`));
    e.code = data?.error?.code; e.status = r.status;
    // A session that ended mid-use sends the person back to sign in once, whichever call noticed it (app.js listens).
    if (r.status === 401 && e.code === "signed_out" && path !== "/api/me") window.dispatchEvent(new Event("linkiq:signedout"));
    throw e;
  }
  if (unreadable) throw Object.assign(new Error("LinkIQ sent a reply it couldn't read. Try again."), {status: r.status, code: "bad_reply"});
  // What this request cost in Superlinked SIE credits (the server measures every model call): shown under answers
  const credits = r.headers.get("x-linkiq-sie-credits");
  if (credits != null && data && typeof data === "object" && !Array.isArray(data)) data.sie_credits = Number(credits);
  return data;
}

export function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("on");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("on"), 3600);
}

// ---------------------------------------------------------------- dialogs
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type=hidden]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
let dialogSeq = 0;

/** A dialog for tasks that need protected focus (connecting, confirming). Esc and the backdrop close it; Tab stays inside;
 *  focus goes back to whatever opened it. `onClose` runs once however it closes. */
export function modal(html, onMount, cls = "", onClose) {
  const opener = document.activeElement;
  const bg = document.createElement("div"); bg.className = "modal-bg";
  const id = `dlg${++dialogSeq}`;
  bg.innerHTML = `<div class="modal ${cls}" role="dialog" aria-modal="true" id="${id}">${html}</div>`;
  const box = bg.firstElementChild, title = $("h2", box);
  if (title) { title.id ||= `${id}-t`; box.setAttribute("aria-labelledby", title.id); }
  else box.setAttribute("aria-label", cls === "palette" ? "Jump to" : "Dialog");
  let open = true;
  const close = () => {
    if (!open) return; open = false;
    bg.remove(); document.removeEventListener("keydown", onKey, true); onClose?.();
    if (opener?.isConnected) opener.focus({preventScroll: true});
  };
  const onKey = e => {
    if ($$(".modal-bg").at(-1) !== bg) return;  // only the top dialog listens
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); return; }
    if (e.key !== "Tab") return;
    const f = $$(FOCUSABLE, box).filter(x => x.offsetParent !== null);
    if (!f.length) { e.preventDefault(); return; }
    const [first, last] = [f[0], f.at(-1)];
    if (!box.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
    else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  };
  bg.addEventListener("click", e => { if (e.target === bg || e.target.closest("[data-close]")) close(); });
  document.addEventListener("keydown", onKey, true);
  document.body.append(bg);
  // a removed dialog (bg.remove() from a handler) still has to give focus back
  new MutationObserver((_, o) => { if (!bg.isConnected) { o.disconnect(); if (open) close(); } }).observe(document.body, {childList: true});
  onMount?.(bg, close);
  setTimeout(() => ($("[autofocus]", bg) || $("input:not([type=hidden]):not([type=checkbox]), select, textarea", bg) || $(FOCUSABLE, box))?.focus(), 30);
  return bg;
}

/** In-app confirmation (replaces window.confirm for app actions). Resolves true only when the action button is pressed. */
export function confirmDialog({title, body = "", action = "Confirm", danger = false}) {
  return new Promise(resolve => {
    let ok = false;
    modal(`<h2>${esc(title)}</h2>${body ? `<p>${body}</p>` : ""}
      <div class="foot"><button class="${danger ? "danger solid" : "primary"}" id="dlg-ok" autofocus>${esc(action)}</button><button data-close>Cancel</button></div>`,
      (bg, close) => { $("#dlg-ok", bg).onclick = () => { ok = true; close(); }; }, "narrow", () => resolve(ok));
  });
}

/** In-app text prompt (replaces window.prompt). Resolves the trimmed value, or null when cancelled. */
export function promptDialog({title, label, value = "", action = "Save", body = ""}) {
  return new Promise(resolve => {
    let out = null;
    modal(`<h2>${esc(title)}</h2>${body ? `<p>${body}</p>` : ""}<form id="dlg-f"><label for="dlg-v">${esc(label)}</label>
      <input id="dlg-v" value="${esc(value)}" required maxlength="120" autocomplete="off">
      <div class="foot"><button class="primary" type="submit">${esc(action)}</button><button type="button" data-close>Cancel</button></div></form>`,
      (bg, close) => {
        const inp = $("#dlg-v", bg); setTimeout(() => inp.select(), 40);
        $("#dlg-f", bg).onsubmit = e => { e.preventDefault(); const v = inp.value.trim(); if (!v) return inp.focus(); out = v; close(); };
      }, "narrow", () => resolve(out));
  });
}

export const spinner = (text = "") => `<span class="spin" aria-hidden="true"></span>${text ? ` <span class="muted small">${esc(text)}</span>` : ""}`;
export const skeleton = () => `<div class="skel" aria-hidden="true"><i></i><i></i><i></i></div>`;

const MASKED = /\[(email|phone number|person|street address|credit card number|iban)\]/g;
/** Escaped text, with LinkIQ's masked spans drawn as redaction marks. */
export const redacted = v => esc(v).replace(MASKED, (_, kind) => `<span class="redact" title="${kind} masked by LinkIQ">${icon("eye-off", 11)}${kind}</span>`);

/** A code block with a copy button. Keeps an id on the <pre> so callers and tests can read it. */
export const codeBlock = (text, {id = "", label = "Copy"} = {}) =>
  `<div class="codeblock"><button type="button" class="copybtn small ghost" data-copy aria-label="${esc(label)}">${icon("copy", 13)}${esc(label)}</button><pre${id ? ` id="${id}"` : ""}>${esc(text)}</pre></div>`;

export function cell(v, plain = false) {
  if (typeof v === "number") return `<td class="num">${esc(plain ? String(v) : fmtNum(v))}</td>`;
  return `<td>${v == null ? `<span class="faint" aria-label="empty">–</span>` : redacted(v)}</td>`;
}

// ---------------------------------------------------------------- the one pager
// Every list or table that can run past 10 items pages the same way: "1–10 of 57", a page size, previous / "Page 2 of 6" /
// next. Tables (tableHtml), repeated lists (listPager) and the Conversations page all draw it with pagerHtml.
const SIZES = [10, 25, 50, 100];
const prevIcon = () => icon("chevron-right", 14).replace('class="ico"', 'class="ico flip"');

/** total items, zero-based page, page size; `unit` names the items for the page-size label. Empty when one page holds them all. */
export function pagerHtml({total, page, size, unit = "rows", sizes = SIZES}) {
  if (total <= sizes[0]) return "";
  const pages = Math.max(1, Math.ceil(total / size)), from = page * size;
  return `<div class="pager" role="navigation" aria-label="${esc(unit)} pages">
    <span class="range num" aria-live="polite">${fmtNum(from + 1)}–${fmtNum(Math.min(total, from + size))} of ${fmtNum(total)}</span>
    <label class="pgsize">Per page <select data-size aria-label="${esc(unit)} per page">${sizes.map(n => `<option ${n === size ? "selected" : ""}>${n}</option>`).join("")}</select></label>
    ${pages > 1 ? `<span class="pgnav"><button type="button" class="small icon-only" data-page="prev" ${page ? "" : "disabled"} aria-label="Previous page">${prevIcon()}</button>
      <span class="num">Page ${fmtNum(page + 1)} of ${fmtNum(pages)}</span>
      <button type="button" class="small icon-only" data-page="next" ${page < pages - 1 ? "" : "disabled"} aria-label="Next page">${icon("chevron-right", 14)}</button></span>` : ""}
  </div>`;
}

/** The next page for a pager button, clamped. */
export const turnPage = (which, page, total, size) => Math.max(0, Math.min(Math.ceil(total / size) - 1, page + (which === "next" ? 1 : -1)));

/** Pages repeated items already in the DOM (list rows, notes, tool cards): hidden, not removed, so filters and ids keep
 *  working. `filter` narrows the items; pager.refresh(fn) re-filters and goes back to page 1; pager.show(el) opens its page. */
export function listPager(selector, {size = 10, unit = "items", filter = null, root = document} = {}) {
  const items = $$(selector, root);
  if (!items.length) return null;
  let page = 0, pageSize = size, predicate = filter || (() => true);
  const pager = document.createElement("div");
  items.at(-1).after(pager);
  const draw = () => {
    const shown = items.filter(predicate), pages = Math.max(1, Math.ceil(shown.length / pageSize));
    page = Math.min(page, pages - 1);
    const visible = new Set(shown.slice(page * pageSize, (page + 1) * pageSize));
    for (const el of items) el.hidden = !visible.has(el);
    pager.innerHTML = pagerHtml({total: shown.length, page, size: pageSize, unit, sizes: SIZES.slice(0, 3)});
    return shown.length;
  };
  pager.addEventListener("click", e => {
    const b = e.target.closest("[data-page]"); if (!b) return;
    page = turnPage(b.dataset.page, page, items.filter(predicate).length, pageSize);
    draw(); ($(`[data-page="${b.dataset.page}"]:not([disabled])`, pager) || $("[data-page]:not([disabled])", pager))?.focus({preventScroll: true});
  });
  pager.addEventListener("change", e => { if (!e.target.matches("[data-size]")) return; pageSize = +e.target.value; page = 0; draw(); $("[data-size]", pager)?.focus({preventScroll: true}); });
  pager.refresh = fn => { if (fn) predicate = fn; page = 0; return draw(); };
  pager.show = el => { const index = items.filter(predicate).indexOf(el); if (index >= 0) { page = Math.floor(index / pageSize); draw(); } };
  draw();
  return pager;
}

// ---------------------------------------------------------------- data tables: sort and paginate on the client
// Results come back whole (at most 1,000 rows, capped by query.py), so paging is local and instant. The DOM holds one page.
const TABLES = new Map();
let tableSeq = 0;

/**
 * cols: column names, or {key, label, num, render(row) -> "<td>…</td>", sort: false, value(row)} objects.
 * A column with key "actions" is the right-aligned action column; render its cells with actionsCell().
 * opts: {pageSize = 10, flush = false, empty = "No rows.", unit = "rows"}
 */
export function tableHtml(cols, rows, opts = {}) {
  const now = Date.now();
  for (const [k, t] of TABLES) if (now - t.made > 4000 && !document.getElementById(k)) TABLES.delete(k);
  const spec = cols.map(c => typeof c === "string" ? {key: c, label: heading(c)} : {label: heading(c.key), ...c});
  for (const c of spec) if (c.num == null) c.num = rows.some(r => typeof r[c.key] === "number") && rows.every(r => r[c.key] == null || typeof r[c.key] === "number");
  // A year reads as 2020, not 2,020: a year-named column of whole numbers in 1000-9999 is shown without grouping.
  for (const c of spec) c.year = c.num && /(^|[_\s])(year|yr)$/i.test(c.key) && rows.every(r => r[c.key] == null || (Number.isInteger(r[c.key]) && r[c.key] >= 1000 && r[c.key] <= 9999));
  const id = `dt${++tableSeq}`;
  const st = {id, spec, rows, page: 0, size: opts.pageSize || SIZES[0], sort: -1, dir: 1, made: now, opts};
  TABLES.set(id, st);
  return `<div class="dtable${opts.flush ? " flush" : ""}" id="${id}">${drawTable(st)}</div>`;
}

/** A cell of a table's action column: right-aligned, never wrapping. */
export const actionsCell = (html = "") => `<td class="cellact">${html}</td>`;

function sortedRows(st) {
  if (st.sort < 0) return st.rows;
  const c = st.spec[st.sort], get = c.value || (r => r[c.key]);
  const coll = new Intl.Collator(undefined, {numeric: true, sensitivity: "base"});
  return [...st.rows].sort((a, b) => {
    const x = get(a), y = get(b);
    if (x == null && y == null) return 0; if (x == null) return 1; if (y == null) return -1;  // empty cells last, either way
    return st.dir * (typeof x === "number" && typeof y === "number" ? x - y : coll.compare(String(x), String(y)));
  });
}

function drawTable(st) {
  const {spec, rows, size, opts} = st, n = rows.length, pages = Math.max(1, Math.ceil(n / size));
  st.page = Math.min(st.page, pages - 1);
  const from = st.page * size, view = sortedRows(st).slice(from, from + size);
  const canSort = n > 1;
  const head = spec.map((c, i) => {
    const on = st.sort === i, aria = on ? (st.dir > 0 ? "ascending" : "descending") : "none";
    const cls = c.key === "actions" ? "cellact" : c.num ? "num" : "";
    const label = c.label ? esc(c.label) : `<span class="sr-only">${esc(c.sr || "Actions")}</span>`;
    if (!canSort || c.sort === false || !c.label) return `<th scope="col" class="${cls}">${label}</th>`;
    return `<th scope="col" class="${cls}" aria-sort="${aria}"><button type="button" class="sortbtn${on ? " on" : ""}" data-sort="${i}" title="Sort by ${esc(c.label)}">${label}<span class="sorticon" aria-hidden="true">${on ? (st.dir > 0 ? "↑" : "↓") : "↕"}</span></button></th>`;
  }).join("");
  const body = view.map(r => `<tr>${spec.map(c => c.render ? c.render(r) : cell(r[c.key], c.year)).join("")}</tr>`).join("")
    || `<tr><td colspan="${spec.length}" class="muted">${esc(opts.empty || "No rows.")}</td></tr>`;
  return `<div class="tablewrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>${pagerHtml({total: n, page: st.page, size, unit: opts.unit || "rows"})}`;
}

function redraw(el, st, focusSel) {
  el.innerHTML = drawTable(st);
  const f = focusSel && ($(focusSel, el) || $("[data-page]:not([disabled])", el));
  f?.focus({preventScroll: true});
}
document.addEventListener("click", e => {
  const t = e.target.closest(".dtable [data-sort], .dtable [data-page]"); if (!t) return;
  const el = t.closest(".dtable"), st = TABLES.get(el.id); if (!st) return;
  if (t.dataset.sort != null) {
    const i = +t.dataset.sort;
    if (st.sort !== i) { st.sort = i; st.dir = st.spec[i].num ? -1 : 1; }      // numbers start biggest-first, text A–Z
    else if (st.dir === (st.spec[i].num ? -1 : 1)) st.dir = -st.dir; else st.sort = -1;  // third click: back to the source order
    st.page = 0; redraw(el, st, `[data-sort="${i}"]`);
  } else {
    const p = t.dataset.page;
    st.page = turnPage(p, st.page, st.rows.length, st.size);
    redraw(el, st, `[data-page="${p}"]:not([disabled])`);
  }
});
document.addEventListener("change", e => {
  const s = e.target.closest(".dtable [data-size]"); if (!s) return;
  const el = s.closest(".dtable"), st = TABLES.get(el.id); if (!st) return;
  st.size = +s.value; st.page = 0; redraw(el, st, "[data-size]");
});
document.addEventListener("click", e => {
  const b = e.target.closest("[data-copy]"); if (!b) return;
  const pre = b.parentElement.querySelector("pre"); if (pre) copy(pre.textContent);
});

export function copy(text) { navigator.clipboard.writeText(text).then(() => toast("Copied."), () => toast("Couldn't copy. Select the text instead.")); }
export const ago = t => {
  const s = Math.max(0, Date.now() / 1000 - t);
  return s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : new Date(t * 1000).toLocaleDateString();
};
/** A relative time with the exact time on hover and in the markup. */
export const when = t => `<time datetime="${new Date(t * 1000).toISOString()}" title="${esc(new Date(t * 1000).toLocaleString())}">${ago(t)}</time>`;
