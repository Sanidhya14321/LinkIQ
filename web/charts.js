// Dependency-free, accessible analytics visuals. Inline SVG/CSS only: no network, Canvas, gradients or third-party code.
// Every chart has a text summary and a real data table fallback; colour is never the only carrier of meaning.
import { esc, fmtNum, human } from "./ui.js";

let chartSeq = 0;
const nf = new Intl.NumberFormat(undefined, {notation: "compact", maximumFractionDigits: 1});
const compact = n => nf.format(Number(n) || 0);
const number = v => typeof v === "number" && Number.isFinite(v) ? v : 0;
const sum = values => values.reduce((a, b) => a + b, 0);

function niceMax(value) {
  if (!(value > 0)) return 1;
  const magnitude = 10 ** Math.floor(Math.log10(value));
  const n = value / magnitude;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * magnitude;
}

function dataTable(headers, rows) {
  return `<details class="chart-data"><summary>View data</summary><div class="tablewrap"><table>
    <thead><tr>${headers.map((h, i) => `<th scope="col"${i ? ' class="num"' : ""}>${esc(h)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(row => `<tr>${row.map((v, i) => `<td${i ? ' class="num"' : ""}>${typeof v === "number" ? esc(fmtNum(v)) : esc(v)}</td>`).join("")}</tr>`).join("")}
    </tbody></table></div></details>`;
}

function frame({title, description, legend = "", body, table = "", id}) {
  return `<figure class="chart" aria-labelledby="${id}-title" aria-describedby="${id}-desc">
    <figcaption class="chart-head"><div><h2 id="${id}-title">${esc(title)}</h2><p id="${id}-desc">${esc(description)}</p></div>${legend}</figcaption>
    ${body}${table}</figure>`;
}

export function emptyChart(message = "No activity in this period yet.") {
  return `<div class="chart-empty"><span class="dot off" aria-hidden="true"></span><p>${esc(message)}</p></div>`;
}

/** A line/area-free trend chart. Supports one or more series, a responsive SVG and a data-table fallback. */
export function lineChart(data, {x = "label", series = [{key: "value", label: "Value", tone: "accent"}], title = "Trend",
  description = "", format = fmtNum, table = true, empty = "No activity in this period yet."} = {}) {
  const rows = (data || []).filter(d => d && d[x] != null);
  if (!rows.length || !series.length) return emptyChart(empty);
  const id = `ch${++chartSeq}`;
  const values = rows.flatMap(d => series.map(s => number(d[s.key])));
  const yMax = niceMax(Math.max(0, ...values));
  const W = 720, H = 252, m = {top: 14, right: 16, bottom: 38, left: 52};
  const pw = W - m.left - m.right, ph = H - m.top - m.bottom;
  const px = i => m.left + (rows.length === 1 ? pw / 2 : i * pw / (rows.length - 1));
  const py = v => m.top + ph - number(v) / yMax * ph;
  const ticks = [0, 0.25, 0.5, 0.75, 1];
  const grid = ticks.map(t => {
    const y = m.top + ph - t * ph;
    return `<line class="chart-grid" x1="${m.left}" y1="${y.toFixed(2)}" x2="${W - m.right}" y2="${y.toFixed(2)}"/>
      <text class="chart-tick" x="${m.left - 9}" y="${(y + 4).toFixed(2)}" text-anchor="end">${esc(format === fmtNum ? compact(yMax * t) : format(yMax * t))}</text>`;
  }).join("");
  const every = Math.max(1, Math.ceil(rows.length / 6));
  const xLabels = rows.map((d, i) => (i % every === 0 || i === rows.length - 1)
    ? `<text class="chart-tick" x="${px(i).toFixed(2)}" y="${H - 12}" text-anchor="middle">${esc(d[x])}</text>` : "").join("");
  const paths = series.map((s, si) => {
    const points = rows.map((d, i) => `${px(i).toFixed(2)},${py(d[s.key]).toFixed(2)}`).join(" ");
    const dots = rows.length <= 31 ? rows.map((d, i) => `<circle class="chart-point s${si}" cx="${px(i).toFixed(2)}" cy="${py(d[s.key]).toFixed(2)}" r="3"><title>${esc(d[x])} · ${esc(s.label)}: ${esc(format(number(d[s.key])))}</title></circle>`).join("") : "";
    return `<polyline class="chart-line s${si}" points="${points}"/>${dots}`;
  }).join("");
  const legend = series.length > 1 ? `<div class="chart-legend">${series.map((s, i) => `<span><i class="chart-swatch s${i}"></i>${esc(s.label)}</span>`).join("")}</div>` : "";
  const head = series[0]?.label || "Value";
  const auto = description || `${head}: ${rows.map(d => format(number(d[series[0].key]))).join(", ")}.`;
  const body = `<div class="chart-scroll" tabindex="0" role="group" aria-label="${esc(`${title} chart`)}">
    <svg class="chart-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(`${title}. ${auto}`)}">
    ${grid}${xLabels}${paths}</svg></div>`;
  const tableHtml = table ? dataTable([human(x), ...series.map(s => s.label)],
    rows.map(d => [d[x], ...series.map(s => number(d[s.key]))])) : "";
  return frame({title, description: auto, legend, body, table: tableHtml, id});
}

/** Horizontal bars are easier to compare than angled labels and never force the page wider. */
export function barChart(data, {label = "label", value = "value", title = "Breakdown", description = "",
  format = fmtNum, maxItems = 8, table = true, empty = "No activity in this period yet."} = {}) {
  const all = (data || []).filter(d => d && d[label] != null).map(d => ({label: String(d[label]), value: number(d[value])}));
  if (!all.length) return emptyChart(empty);
  const rows = all.slice(0, maxItems), max = Math.max(1, ...rows.map(d => d.value));
  const id = `ch${++chartSeq}`;
  const auto = description || `${rows[0].label} is highest at ${format(rows[0].value)}${all.length > rows.length ? `; showing ${rows.length} of ${all.length}` : ""}.`;
  const body = `<div class="hbar-chart" role="img" aria-label="${esc(`${title}. ${auto}`)}">${rows.map(d => {
    const pct = Math.max(0, Math.min(100, d.value / max * 100));
    return `<div class="hbar-row"><span class="hbar-label" title="${esc(d.label)}">${esc(d.label)}</span>
      <span class="hbar-track" aria-hidden="true"><span class="hbar-fill" style="width:${pct.toFixed(2)}%"></span></span>
      <span class="hbar-value">${esc(format(d.value))}</span></div>`;
  }).join("")}</div>`;
  const tableHtml = table ? dataTable([human(label), human(value)], all.map(d => [d.label, d.value])) : "";
  return frame({title, description: auto, body, table: tableHtml, id});
}

/** A compact part-to-whole chart with a textual legend and an accessible table. */
export function donutChart(data, {label = "label", value = "value", title = "Share", description = "",
  format = fmtNum, empty = "No activity in this period yet."} = {}) {
  const rows = (data || []).filter(d => d && number(d[value]) > 0).map((d, i) => ({label: String(d[label]), value: number(d[value]), tone: d.tone || i}));
  if (!rows.length) return emptyChart(empty);
  const total = sum(rows.map(d => d.value));
  const id = `ch${++chartSeq}`;
  let offset = 0;
  const circles = rows.map((d, i) => {
    const pct = d.value / total * 100;
    const circle = `<circle class="donut-seg t${Number.isInteger(d.tone) ? d.tone % 6 : 0}" cx="80" cy="80" r="58" pathLength="100"
      stroke-dasharray="${pct.toFixed(3)} ${(100 - pct).toFixed(3)}" stroke-dashoffset="${(-offset).toFixed(3)}" transform="rotate(-90 80 80)"><title>${esc(d.label)}: ${esc(format(d.value))} (${Math.round(pct)}%)</title></circle>`;
    offset += pct;
    return circle;
  }).join("");
  const auto = description || rows.map(d => `${d.label} ${format(d.value)} (${Math.round(d.value / total * 100)}%)`).join(", ") + ".";
  const body = `<div class="donut-wrap"><div class="donut" role="img" aria-label="${esc(`${title}. ${auto}`)}">
    <svg viewBox="0 0 160 160" aria-hidden="true"><circle class="donut-bg" cx="80" cy="80" r="58" pathLength="100"/>${circles}</svg>
    <div class="donut-center"><b>${esc(format(total))}</b><span>total</span></div></div>
    <ul class="donut-legend">${rows.map((d, i) => `<li><i class="chart-swatch t${Number.isInteger(d.tone) ? d.tone % 6 : i}"></i><span>${esc(d.label)}</span><b>${esc(format(d.value))}</b><span class="faint">${Math.round(d.value / total * 100)}%</span></li>`).join("")}</ul></div>`;
  return frame({title, description: auto, body, table: dataTable([human(label), human(value), "Share"],
    rows.map(d => [d.label, d.value, `${Math.round(d.value / total * 100)}%`])), id});
}

// ---------------------------------------------------------------- answer-level automatic chart selection
const isNumeric = (rows, key) => {
  const values = rows.map(r => r[key]).filter(v => v != null);
  return values.length > 0 && values.every(v => typeof v === "number" && Number.isFinite(v));
};
const isTime = (rows, key) => {
  const values = rows.map(r => r[key]).filter(v => v != null);
  if (!values.length) return false;
  if (/year|date|month|day|time/i.test(key)) {
    return values.every(v => (typeof v === "number" && Number.isInteger(v) && v >= 1000 && v <= 9999)
      || (typeof v === "string" && /^\d{4}([-/]\d{1,2}){0,2}/.test(v)));
  }
  return values.every(v => typeof v === "string" && /^\d{4}-\d{1,2}(-\d{1,2})?/.test(v));
};

/**
 * A conservative chart for an answer: a time series, or a categorical ranking with at most 24 rows.
 * Returns empty markup when a chart would be ambiguous or noisy; the table always remains the source of truth.
 */
export function resultChart(columns, rows) {
  if (!columns?.length || !rows || rows.length < 2 || rows.length > 120) return "";
  const metric = columns.find(c => c !== columns[0] && isNumeric(rows, c)) || (isNumeric(rows, columns.at(-1)) ? columns.at(-1) : null);
  if (!metric) return "";
  const dimension = columns.find(c => c !== metric && (isTime(rows, c) || !isNumeric(rows, c)));
  if (!dimension || isNumeric(rows, dimension) && !isTime(rows, dimension)) return "";
  const title = `${human(metric)} by ${human(dimension)}`;
  if (isTime(rows, dimension)) {
    return `<details class="answer-viz" open><summary>${esc(title)} chart</summary>${lineChart(rows, {
      x: dimension,
      series: [{key: metric, label: human(metric), tone: "accent"}],
      title,
      description: `${human(metric)} across ${rows.length} ${human(dimension)} values, in the order returned by the source.`,
      table: false,
    })}</details>`;
  }
  const distinct = new Set(rows.map(r => String(r[dimension] ?? "–"))).size;
  if (distinct > 24) return "";
  const ranked = [...rows].sort((a, b) => number(b[metric]) - number(a[metric])).slice(0, 10);
  return `<details class="answer-viz" open><summary>${esc(title)} chart</summary>${barChart(ranked, {
    label: dimension,
    value: metric,
    title,
    description: `${human(metric)} for ${ranked.length === rows.length ? "each" : `the top ${ranked.length} of ${rows.length}`} ${human(dimension)} values returned.`,
    table: false,
  })}</details>`;
}
