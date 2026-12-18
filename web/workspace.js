// Shared workspace pieces. All example data stays local until someone requests the import.
import { $, $$, api, esc, icon, plural, fmtNum } from "./ui.js";
import { contours, trend } from "./assembly.js";
import { sales } from "./sample-sales.js";
import { pauseIcon, ribbon } from "./story.js";

const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const mobile = matchMedia("(max-width: 820px)");
// Read the setting once and then only in its change listener: Chrome drops the change event when script reads
// .matches after the setting flips but before the next style recalc (as the animation loop below would).
let reducedNow = reduced.matches;
const isPaused = () => reducedNow || localStorage.getItem("linkiq:motion") === "off";
let stopWaves = () => {};

export function syncMotion() {
  const button = $(".shell #motion-control");
  if (!button) return;
  const paused = isPaused();
  $(".shell").classList.toggle("still",paused);
  button.title = paused ? "Enable animations" : "Pause animations";
  button.setAttribute("aria-label",button.title);
  button.innerHTML = paused ? icon("play",15) : pauseIcon;
  button.onclick = () => {
    localStorage.setItem("linkiq:motion",isPaused() ? "on" : "off");
    syncMotion();
  };
  mountWaves();
}
reduced.addEventListener("change",e => { reducedNow = e.matches; syncMotion(); });

// Reuse the homepage linework. Animate only in direct response to pointer movement.
export function mountWaves() {
  stopWaves();
  const area = $(".shell .desk-art");
  if (!area) return;
  const waves = $$(".contours",area).map(ribbon);
  if (isPaused()) { waves.forEach(w=>w.reset()); return; }
  const box = area.parentElement;
  let frame = 0, x = 0, y = 0, dx = 0, dy = 0;
  function draw() {
    frame = 0;
    if (!box.isConnected || document.hidden || isPaused() || $(".modal-bg")) return;
    x += (dx-x)*.14; y += (dy-y)*.14;
    waves.forEach(w=>w.draw(900+x*1200,x,y));
    if (Math.abs(dx-x)+Math.abs(dy-y)>.004) frame=requestAnimationFrame(draw);
  }
  function follow(e) {
    if (e.pointerType !== "mouse") return;
    const r = box.getBoundingClientRect();
    dx = e.type==="pointerleave" ? 0 : (e.clientX-r.left)/r.width-.5;
    dy = e.type==="pointerleave" ? 0 : (e.clientY-r.top)/r.height-.5;
    if (!frame) frame=requestAnimationFrame(draw);
  }
  box.addEventListener("pointermove",follow);
  box.addEventListener("pointerleave",follow);
  stopWaves = () => {
    cancelAnimationFrame(frame);
    box.removeEventListener("pointermove",follow);
    box.removeEventListener("pointerleave",follow);
  };
}

export function setMenu(open, focus=false) {
  const side = $(".shell .side");
  if (!side) return;
  const button = $("#menubtn",side);
  const shown = open && mobile.matches;
  side.classList.toggle("open",shown);
  $(".shell main").inert = shown;
  button.setAttribute("aria-expanded",String(shown));
  button.innerHTML = icon(shown ? "x" : "menu",18) + (shown ? "Close" : "Menu");
  if (focus) button.focus({preventScroll:true});
}
mobile.addEventListener("change",()=>setMenu(false));
document.addEventListener("keydown",e=>{
  if (e.key==="Escape" && $(".shell .side.open") && !$(".modal-bg")) setMenu(false,true);
});

export function greeting(name,first=false) {
  const firstName = name.trim().split(/\s+/)[0];
  return `<header class="desk-intro">
    <div class="desk-art" aria-hidden="true">${contours("east")}</div>
    <h1 tabindex="-1">${first?"Welcome":"Welcome back"}${firstName?`, <em>${esc(firstName)}.</em>`:"."}</h1>
    ${first ? "<p>Try the sales example or connect your first source.</p>" : ""}
  </header>`;
}

export function startHere(me,hosted) {
  const money = n => "$" + fmtNum(n);
  const weeks = sales.map(row=>[row[5], row[4]]).sort((a,b)=>a[0]-b[0]);
  const options = [
    ["go","database","PostgreSQL","Connect with a read-only URL."],
    ["golite","hard-drive","Database file","SQLite, DuckDB or Parquet"],
    ...(me.datasets_enabled ? [["gofile","file-up","Spreadsheet or file","Google Sheets, CSV, Excel or JSON"]] : []),
    ["gosys","plug-zap","Company system","MCP, REST or GraphQL over HTTPS"],
  ];
  return `${greeting(me.name,true)}
    <div class="start-layout">
      <section class="sample-sheet">
        <div class="sheet-label">${icon("database",16)} Sample sales <span>${plural(sales.length,"row")}</span></div>
        <h2>How is weekly revenue trending?</h2>
        <p>From <strong>${money(weeks[0][1])}</strong> in week 1 to <strong>${money(weeks.at(-1)[1])}</strong> in week 8.</p>
        <div class="product sample-plot">${trend(weeks,money)}</div>
        <div class="sample-action">
          <button id="loadsample" class="primary">Use sample data ${icon("arrow-right",16)}</button>
          <span id="sample-status" role="status">Adds a copy to your workspace.</span>
        </div>
      </section>
      <section class="connect-list"><h2>Connect your data</h2>
        ${options.map(([id,ic,title,text])=>`<button id="${id}" type="button">${icon(ic,20)}
          <span>${title}<small>${text}</small></span>${icon("chevron-right",16)}</button>`).join("")}
        <p>${icon("shield-check",17)}<span>${hosted ? "This public demo uses Superlinked SIE Cloud. Only use sample or non-sensitive data." : 'LinkIQ checks for personal data when a source connects. <a href="/guide">Read the guide</a>'}</span></p>
      </section>
    </div>
    ${hosted ? "" : `<details class="local-note"><summary>Try the Wayfare travel demo locally</summary>
      <p>Run <code>make travel-data</code>, then connect <code>postgresql://flights_reader@127.0.0.1:55432/flights</code>.</p></details>`}`;
}

export function quickAsk(ws,all) {
  const label = all ? "all your sources" : ws?.label || "your data";
  return `<form id="quick-ask" class="question-field">
    ${icon("message-square",21)}
    <label class="sr-only" for="home-question">Ask about ${esc(label)}</label>
    <input id="home-question" placeholder="Ask about ${esc(label)}…" maxlength="500" autocomplete="off" required>
    <button class="primary" type="submit">Ask ${icon("arrow-right",17)}</button>
  </form>`;
}

// The overview uses the same source-specific totals as Analytics, including its visibility rules.
export async function showActivity(node,ws) {
  if (!ws) return;
  const data=await api("GET",`/api/workspaces/${ws.id}/analytics?days=14`).catch(()=>null);
  if (!node.isConnected) return;
  if (!data) { node.innerHTML='<p class="muted small">Activity is unavailable right now.</p>'; return; }
  const daily=data.daily, max=Math.max(1,...daily.map(d=>d.questions));
  const t=data.totals;
  const period=`${ws.label} · Last 14 days`;
  node.innerHTML=`<p class="range-copy">${esc(period)}</p>
    <div class="usage-readout"><strong>${fmtNum(t.questions)}</strong><span>${t.questions===1?"question":"questions"}</span>
      ${t.questions ? `<span class="answer-total">${t.answer_rate}% answered</span>`:""}</div>
    ${t.questions && daily.length ? `<div class="usage-plot" role="group" aria-label="Questions each day">
      ${daily.map((d,i)=>`<button style="--value:${100*d.questions/max}%;--pos:${i}" type="button" aria-label="${esc(d.label)}, ${plural(d.questions,"question")}, ${fmtNum(d.answered)} answered" aria-pressed="false"><i></i></button>`).join("")}</div>
      <div class="period-ends"><span>${esc(daily[0].label)}</span><span>Today</span></div>`:
      `<p class="quiet-copy">Ask your first question to see activity here.</p>`}`;
  const buttons=$$("button",node);
  let chosen=-1;
  function show(i) {
    const day=daily[i];
    $(".range-copy",node).textContent=day ? day.label : period;
    $(".usage-readout strong",node).textContent=fmtNum((day||t).questions);
    $(".usage-readout span",node).textContent=(day||t).questions===1?"question":"questions";
    $(".answer-total",node).textContent=day ? fmtNum(day.answered)+" answered" : t.answer_rate+"% answered";
  }
  buttons.forEach((b,i)=>{
    b.onclick=()=>{
      chosen=chosen===i?-1:i;
      buttons.forEach((btn,j)=>btn.setAttribute("aria-pressed",String(chosen===j)));
      show(chosen);
    };
    b.onfocus=b.onpointerenter=()=>show(i);
    b.onblur=b.onpointerleave=()=>show(chosen);
  });
}
