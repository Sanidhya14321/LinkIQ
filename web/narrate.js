// Plain-language answers and conversation summaries, computed in the browser from the governed result rows.
// No model call: every sentence restates numbers that are in the table, so a readable answer can't drift from it.

const isNum = v => typeof v === "number" && Number.isFinite(v);
const DATEISH = /^\d{4}(-\d{2}(-\d{2})?)?([T ].*)?$/;
const human = k => String(k).replace(/_/g, " ").replace(/\s+/g, " ").trim();
export const fmtNum = v => {
  if (!isNum(v)) return String(v ?? "–");
  const abs = Math.abs(v);
  const digits = Number.isInteger(v) ? 0 : abs >= 100 ? 2 : abs >= 1 ? 2 : 4;
  return v.toLocaleString("en-US", {maximumFractionDigits: digits, minimumFractionDigits: Number.isInteger(v) ? 0 : Math.min(2, digits)});
};
const label = v => {
  const s = String(v ?? "(blank)");
  const m = s.match(/^(\d{4})-01-01(?:[T ]00:00(?::00)?)?/);  // a year bucket reads as the year
  return m ? m[1] : s.length > 60 ? s.slice(0, 57) + "…" : s;
};
const list = items => items.length < 2 ? items.join("") : items.slice(0, -1).join(", ") + " and " + items.at(-1);
const pct = (a, b) => b ? `${a >= b ? "up" : "down"} ${Math.abs(Math.round((a - b) / Math.abs(b) * 1000) / 10)}%` : "";

/** Columns split into one label column and the numeric columns. */
export function shape(rows) {
  const keys = [...new Set(rows.flatMap(r => Object.keys(r || {})))].filter(k => !k.startsWith("_"));
  const numeric = keys.filter(k => rows.every(r => r[k] == null || isNum(r[k])) && rows.some(r => isNum(r[k])));
  const text = keys.filter(k => !numeric.includes(k));
  // An id-like numeric column with a text column beside it is still a label (e.g. support_rep_id + title).
  const idLike = k => /(^|_)(id|year|month|code|number|no)$/i.test(k);
  let labels = text;
  if (!labels.length && numeric.length > 1 && idLike(numeric[0])) labels = [numeric[0]];
  // Identifiers are never measurements; with text beside them they only tell same-named rows apart.
  const ids = numeric.filter(k => idLike(k) && !labels.includes(k) && numeric.some(n => !idLike(n)));
  if (labels.length && ids.length) {
    const named = rows.map(r => labels.map(k => r[k]).join("|"));
    if (new Set(named).size < named.length) labels = [...labels, ...ids];
  }
  return {keys, labels, metrics: numeric.filter(k => !labels.includes(k) && !ids.includes(k))};
}

/** One short paragraph describing the result rows. */
export function narrate(turn) {
  const r = turn?.result || {};
  const rows = r.rows || r.predictions;
  if (!Array.isArray(rows)) return turn?.answer || "";
  const total = r.row_count ?? rows.length;
  if (!rows.length) return "No rows matched this question with your access.";
  const {labels, metrics} = shape(rows);
  const name = (row) => labels.length ? labels.map((k, i) => i && isNum(row[k]) ? `#${row[k]}` : label(row[k])).join(" ").replace(/ #/g, " #") : "";
  if (!metrics.length) {
    const sample = rows.slice(0, 3).map(name).filter(Boolean);
    return `${fmtNum(total)} row${total === 1 ? "" : "s"} matched${sample.length ? `, for example ${list(sample)}` : ""}.`;
  }
  const m = metrics[0];
  const metricName = human(m);
  if (rows.length === 1) {
    const row = rows[0];
    const parts = metrics.map(k => `${human(k)} is ${fmtNum(row[k])}`);
    const who = name(row);
    return `${who ? `For ${who}, the ` : "The "}${list(parts)}.`;
  }
  const values = rows.filter(row => isNum(row[m]));
  const sum = values.reduce((a, row) => a + row[m], 0);
  const sumNote = /(count|total|revenue|sum|amount|payout|sales|quantity)/i.test(m) && !/(avg|average|rate|ratio|pct|percent|share)/i.test(m)
    ? ` Together they add up to ${fmtNum(Math.round(sum * 100) / 100)}.` : "";
  const more = total > rows.length ? ` Showing ${fmtNum(rows.length)} of ${fmtNum(total)} rows.` : "";
  const timeline = labels.length === 1 && rows.every(row => DATEISH.test(String(row[labels[0]] ?? "")));
  if (timeline) {
    const sorted = [...values].sort((a, b) => String(a[labels[0]]).localeCompare(String(b[labels[0]])));
    const first = sorted[0], last = sorted.at(-1);
    const peak = sorted.reduce((a, b) => b[m] > a[m] ? b : a);
    const low = sorted.reduce((a, b) => b[m] < a[m] ? b : a);
    return `From ${label(first[labels[0]])} to ${label(last[labels[0]])}, ${metricName} went from ${fmtNum(first[m])} to ${fmtNum(last[m])} `
      + `(${pct(last[m], first[m])}). The highest was ${label(peak[labels[0]])} at ${fmtNum(peak[m])}; the lowest was `
      + `${label(low[labels[0]])} at ${fmtNum(low[m])}.${sumNote}${more}`;
  }
  const ranked = [...values].sort((a, b) => b[m] - a[m]);
  const top = ranked[0], rest = ranked.slice(1, 3), low = ranked.at(-1);
  let text = `${name(top) || "The first row"} has the highest ${metricName} at ${fmtNum(top[m])}`;
  if (rest.length) text += `, followed by ${list(rest.map(row => `${name(row)} (${fmtNum(row[m])})`))}`;
  text += ".";
  if (ranked.length > 3) text += ` The lowest is ${name(low)} at ${fmtNum(low[m])}.`;
  if (ranked.length > 1 && top[m] && sum > 0 && sumNote) text += ` ${name(top)} accounts for ${Math.round(top[m] / sum * 100)}% of the total.`;
  if (metrics.length > 1) text += ` The table also has ${list(metrics.slice(1).map(human))}.`;
  return text + sumNote + more;
}

/** A plain summary of a conversation: what was asked, what was found, what was refused or pending. */
export function summarize(turns) {
  const done = (turns || []).filter(e => e.turn);
  if (!done.length) return {headline: "Nothing asked yet.", findings: [], notes: [], tables: []};
  const findings = [], notes = [], tables = new Set();
  for (const {question, turn} of done) {
    for (const t of turn.sources || turn.result?.sources || []) tables.add(typeof t === "string" ? t : t.name || t.object_name || t.object || t.dataset);
    for (const t of turn.datasets || []) tables.add(t);
    if (turn.status === "success" && Array.isArray(turn.result?.rows || turn.result?.predictions)) {
      findings.push({question, text: narrate(turn).split(/(?<=\.)\s/)[0]});
    } else if (turn.status === "success") {
      findings.push({question, text: turn.answer || "Answered."});
    } else if (turn.status === "approval_required") notes.push(`Waiting for approval: ${question}`);
    else if (turn.status === "clarification") notes.push(`Needed more detail or was declined: ${question}${turn.answer ? ` (${turn.answer.split(/(?<=\.)\s/)[0]})` : ""}`);
    else notes.push(`Didn't complete: ${question}${turn.error?.message ? ` (${turn.error.message})` : ""}`);
  }
  const answered = findings.length;
  return {
    headline: `${done.length} question${done.length === 1 ? "" : "s"} asked, ${answered} answered${notes.length ? `, ${notes.length} need${notes.length === 1 ? "s" : ""} attention` : ""}.`,
    findings, notes, tables: [...tables].filter(Boolean),
  };
}

/** The conversation as Markdown, for download or pasting into a report. */
export function toMarkdown(turns, title = "LinkIQ conversation") {
  const lines = [`# ${title}`, ""];
  for (const {question, turn} of turns || []) {
    if (!turn) continue;
    lines.push(`## ${question}`, "");
    const rows = turn.result?.rows || turn.result?.predictions;
    lines.push(Array.isArray(rows) ? narrate(turn) : (turn.answer || turn.status), "");
    if (Array.isArray(rows) && rows.length) {
      const keys = [...new Set(rows.flatMap(r => Object.keys(r)))].filter(k => !k.startsWith("_"));
      const cell = v => String(v ?? "").replace(/\|/g, "\\|").replace(/\n/g, " ");
      lines.push(`| ${keys.map(human).join(" | ")} |`, `| ${keys.map(() => "---").join(" | ")} |`,
        ...rows.slice(0, 50).map(r => `| ${keys.map(k => cell(isNum(r[k]) ? fmtNum(r[k]) : r[k])).join(" | ")} |`), "");
      if (rows.length > 50) lines.push(`_${rows.length - 50} more rows in the CSV export._`, "");
    }
  }
  return lines.join("\n");
}
