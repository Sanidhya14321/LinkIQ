// Public examples use the same local rows that a new user can import. All motion runs in the browser.
import { $, $$, icon } from "./ui.js";
import { sales } from "./sample-sales.js";
import { contours } from "./assembly.js";

const usd = n => "$" + Math.round(n).toLocaleString("en-US");
const sum = rows => rows.reduce((total, row) => total + row[4], 0);
const west = sales.filter(([region]) => region === "West");
const total = sum(west);
const products = [...new Set(sales.map(row => row[1]))];
const channels = ["All orders", "Online", "Retail"];
const steps = [
  ["Start with a question", "Ask how much the West region earned. LinkIQ matches “earned” to revenue and “West” to the region column."],
  ["Find the matching rows", "A read-only query checks your sales table. Two rows match the West region, one for keyboards and one for headphones."],
  ["Check the calculation", `The two sales add up to ${usd(total)}. Open the SQL to check the filter and see exactly what was added.`],
];

export const pauseIcon = '<svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true"><path d="M6 4v10m6-10v10" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>';
export const motionControl = `<button id="motion-control" aria-label="Pause animations" title="Pause animations" type="button">${pauseIcon}</button>`;

// Draw a family of Bézier curves between each pair of related numbers.
function traces(fromX, fromY, toX, toY) {
  const mid = (fromY + toY)/2;
  return Array.from({length:7},(_,i)=>{
    const bend = (i-3)*10;
    return `<path d="M${fromX} ${fromY}C${fromX} ${mid+bend} ${toX} ${mid-bend} ${toX} ${toY}" pathLength="1" style="--i:${i}"/>`;
  }).join("");
}

function proof() {
  const question = "How much did the West region earn?";
  return `<section id="how" class="proof" aria-labelledby="proof-title"><div class="frame split">
    <div class="proof-copy">
      <h2 id="proof-title">Where did that <em>number come from?</em></h2>
      <div class="proof-steps" role="group" aria-label="Explore the calculation">
        ${steps.map(([name, detail], i) => `<button type="button" data-stage="${i}" aria-pressed="${i===0}">
          <span class="step-n">${i+1}</span><span><strong>${name}</strong><span class="step-txt">${detail}</span></span></button>`).join("")}
      </div>
    </div>
    <div class="proof-visual" data-part="0">
      <div class="proof-switch">
        <span>${icon("database",16)} Sample sales</span>
        <button type="button" id="replay">${icon("refresh-cw",15)} Replay</button>
        <button type="button" id="inspect" aria-pressed="false">${icon("code",16)} View SQL</button>
      </div>
      <div class="calculation">
        <svg viewBox="0 0 540 430" role="img" aria-label="${question} ${west.map(r => r[1] + ' ' + usd(r[4])).join(' plus ')} totals ${usd(total)}.">
          <g class="math-paths first-paths">${traces(270,79,136,170)}${traces(270,79,404,170)}</g>
          <g class="math-paths last-paths">${traces(136,252,270,328)}${traces(404,252,270,328)}</g>
          <g class="math-question">
            <rect x="48" y="20" width="444" height="59" rx="14"/>
            <text x="270" y="57">${question}</text>
          </g>
          ${west.map((row,i)=>`<g transform="translate(${i?404:136} 170)">
            <g class="math-row"><rect x="-106" width="212" height="82" rx="13"/>
              <text y="30">${row[1]}</text>
              <text y="61" class="math-value">${usd(row[4])}</text>
            </g></g>`).join("")}
          <g class="math-final"><circle cx="270" cy="328" r="4" fill="currentColor"/>
            <text x="270" y="399" id="exact-total">${usd(total)}</text>
          </g>
        </svg>
        <pre class="proof-code" hidden><code><b>SELECT</b> SUM(revenue)
  <b>AS</b> west_revenue
<b>FROM</b> sales
<b>WHERE</b> region = 'West';</code><span>2 matching rows</span><strong>${usd(total)}</strong></pre>
      </div>
    </div>
  </div></section>`;
}

function productMix(index) {
  const rows = sales.filter(row => !index || row[2]===channels[index]);
  return products.map(name => sum(rows.filter(row=>row[1]===name)));
}

function followups() {
  const mix = productMix(0);
  return `<section id="followups" class="frame split followups" aria-labelledby="follow-title">
    <div class="section-copy">
      <h2 id="follow-title">Keep asking <em>follow-ups.</em></h2>
      <p>Start with revenue by product. Then ask “Only online?” LinkIQ keeps the original question in context and uses your new filter.</p>
      <div class="follow-choices" role="group" aria-label="Filter the sales example">
        ${channels.map((channel,i)=>`<button type="button" data-channel="${i}" aria-pressed="${i===0}">${i ? channel+" only" : channel}</button>`).join("")}
      </div>
    </div>
    <div class="mix" role="group" aria-label="Sample revenue by product">
      <div class="mix-heading">${icon("message-square",17)} <span id="follow-question">How much did each product earn?</span></div>
      <div class="mix-content">
        <div class="mix-wheel">
          <svg viewBox="0 0 220 220" aria-hidden="true">
            ${products.map((_,i)=>`<circle pathLength="100" r="94" cx="110" cy="110" class="mix-sector tone-${i}" fill="none" stroke-width="22" transform="rotate(-90 110 110)"/>`).join("")}
          </svg>
          <div><span>Revenue</span><strong id="mix-number">${usd(sum(sales))}</strong></div>
        </div>
        <div class="mix-key">${products.map((product,i)=>`<div><i class="tone-${i}"></i>${product}<span>${usd(mix[i])}</span></div>`).join("")}</div>
      </div>
      <span class="sr-only" aria-live="polite" id="mix-announce"></span>
    </div>
  </section>`;
}

const privacyRows = [
  ["Avery Chen","avery@example.com","West","$5,120"],
  ["Jo Taylor","jo@example.com","East","$3,360"],
  ["Kiran Roy","kiran@example.com","North","$4,800"],
  ["Sam Park","sam@example.com","West","$8,500"],
];

function privacy() {
  return `<section id="privacy" class="frame split privacy" aria-labelledby="privacy-title">
    <div class="section-copy">
      <h2 id="privacy-title">Share the result. <em>Keep names out.</em></h2>
      <p>LinkIQ checks column names and sample values for personal details. In this example the team can compare revenue by region without seeing customer names or emails.</p>
      <div class="privacy-choices" role="group" aria-label="Compare the views of fictional records">
        <button type="button" data-mask="no" aria-pressed="false">${icon("table",16)} Source</button>
        <button type="button" data-mask="yes" aria-pressed="true">${icon("eye-off",16)} Team view</button>
      </div>
    </div>
    <div class="mask-demo" data-protected="yes">
      <div class="mix-heading">${icon("shield-check",18)} Fictional customer data</div>
      <table><thead><tr><th>Name</th><th>Email</th><th>Region</th><th>Revenue</th></tr></thead>
        <tbody>${privacyRows.map((row,i)=>`<tr>${row.map((cell,j)=>`<td>${j<2?
          `<span class="mask-cell" style="--order:${2*i+j}"><span aria-hidden="true">${cell.replace("@","@<wbr>")}</span><i>Hidden</i></span>` :cell}</td>`).join("")}</tr>`).join("")}</tbody>
      </table>
      <p aria-live="polite" class="mask-status">Two personal columns withheld</p>
    </div>
  </section>`;
}

const faq = [
  ["Can I try it without connecting my database?", 'Yes. The <a href="#demo">homepage demo</a> runs in your browser. After signup, choose “Use sample data” to import the same eight sales rows and ask your own questions.'],
  ["Do I need to know SQL?", "No. Ask in plain English. LinkIQ checks your request against the source, builds a query, and shows you the SQL or API call so you or a teammate can check it."],
  ["Can LinkIQ change my data?", "Database questions run in read-only mode. For connected services, an owner has to enable tools that can make changes. Those calls require confirmation."],
  ["How can I check LinkIQ on real data?", 'The <a href="https://github.com/Sanidhya14321/LinkIQ#for-judges-see-it-in-two-minutes">Wayfare demo</a> uses public travel data and live services. See the <a href="https://github.com/Sanidhya14321/LinkIQ#measured-on-real-data">published checks</a> or open Results in a workspace with saved runs.'],
  ["Where does my data go?", $('meta[name="linkiq-demo"]')
    ? 'This public demo uses Superlinked SIE Cloud. Use the sample or other non-sensitive data here. For your own infrastructure, follow the <a href="https://github.com/Sanidhya14321/LinkIQ#run-it">self-hosting guide</a>.'
    : 'The homepage examples run in your browser. In a workspace, processing depends on whether your host runs Superlinked SIE locally or uses SIE Cloud. Check with your administrator before connecting sensitive data.'],
  ["Can I share answers with a team?", "Invite teammates to a workspace as owners or analysts. Save a checked question as a tool they can run again. Each person’s access rules still apply."],
  ["Can I run LinkIQ myself?", 'Yes. LinkIQ is open source under Apache 2.0. You can run it with local models on Superlinked SIE or use SIE Cloud. Hosting and cloud inference may have separate costs.'],
];

export function story({start,logo,repo,themeSwitch}) {
  return `${proof()}${followups()}${privacy()}
    <section id="faq" class="faq" aria-labelledby="faq-heading">
      <div class="frame split">
        <div class="section-copy">
          <h2 id="faq-heading">Common <em>questions.</em></h2>
          <a href="/guide" class="guide-link">Read the guide ${icon("arrow-right",17)}</a>
        </div>
        <div class="faq-list">${faq.map(([q,a],i)=>`<details name="questions" ${i===0?"open":""}><summary>${q}${icon("plus",19)}</summary><p>${a}</p></details>`).join("")}</div>
      </div>
    </section>
    <section class="invitation">${contours()}<h2>Ask your first <em>question.</em></h2>${start}</section>
    </main>
    <footer class="frame"><div class="footer-home">${logo}<p>Open source under <a href="${repo}/blob/main/LICENSE">Apache 2.0</a>.</p></div>
      <nav aria-label="More about LinkIQ">
        <div><strong>Product</strong><a href="#demo">Demo</a><a href="#how">How it works</a><a href="#integrations">Integrations</a></div>
        <div><strong>Resources</strong><a href="/guide">Docs</a><a href="${repo}">GitHub</a><a href="#faq">FAQ</a></div>
      </nav>
      <div class="footer-mode">Appearance ${themeSwitch()}</div>
    </footer>`;
}

// Deform the control points of the original curves, keeping both ends anchored.
// Curves offscreen, behind the account dialog or in background tabs do no work.
export function ribbon(svg) {
  const sign = svg.classList.contains("east") ? -1 : 1;
  const curves = $$("path",svg).map(path => {
    const original = path.getAttribute("d");
    const pts = original.match(/-?[\d.]+/g).map(Number);
    return {path, pts, original};
  });
  return {
    reset() { for (const {path,original} of curves) path.setAttribute("d",original); },
    draw(time,x,y) {
      const t = time * .00072, sway = Math.sin(t*.61);
      curves.forEach(({path,pts:p},i) => {
        const ratio = i / curves.length, phase = ratio*3.7 + sign*t;
        const dy = 28*Math.sin(phase) + 12*sway + y*48;
        const dx = sign * (x*36 + 19*Math.cos(phase*.8));
        path.setAttribute("d",`M-20 ${p[1]+12*sway}C${p[2]+dx} ${p[3]+dy} ${p[4]+dx} ${p[5]+dy*1.6} ${p[6]+dx} ${p[7]+dy}
          ${p[8]+dx} ${p[9]+dy*.4} ${p[10]} ${p[11]} ${p[12]} ${p[13]}`);
      });
    }
  };
}

export function mountStory(root) {
  const aborter = new AbortController(), eventOptions = {signal:aborter.signal};
  const media = matchMedia("(prefers-reduced-motion: reduce)");
  const motionButton = $("#motion-control",root);
  const visual = $(".proof-visual",root), art = $(".calculation svg",root);
  const sql = $(".proof-code",root), inspect = $("#inspect",root), replay = $("#replay",root);
  const stepButtons = $$("[data-stage]",root), meter = $("#exact-total",root);
  const mix = $(".mix",root), circle = $$(".mix-sector",root), legend = $$(".mix-key span",root);
  const number = $("#mix-number",root), mask = $(".mask-demo",root);
  const lines = new Map($$(".contours",root).map(svg=>[svg,ribbon(svg)]));
  const visible = new Set(), account = $("#account",root);
  // Read media.matches only here and in its change event: Chrome evaluates the query lazily, so a read between an OS
  // change and the next style recalc takes the new value and the change event never fires.
  let reduced = media.matches;
  const paused = () => reduced || localStorage.getItem("linkiq:motion")==="off";
  const moving = () => !paused();
  let frame=0, last=0, elapsed=0, ribbonTime=0, targetX=0, targetY=0, x=0, y=0;
  let stage=-1, proofPlaying=false, proofStarted=false, proofTime=0, countTime=0;
  let values = productMix(0), tween=null, mixStarted=false;

  function setStage(n,animate=true) {
    if(stage===n && animate) return;
    stage=n;
    visual.dataset.part=String(n);
    stepButtons.forEach((button,i)=>button.setAttribute("aria-pressed",String(i===n)));
    const counting = animate && moving() && n===2;
    countTime=counting?0:780;
    meter.textContent=usd(counting?0:total);
    if(counting) start();
  }
  function closeCode() {
    art.removeAttribute("hidden");
    sql.hidden=true;
    inspect.innerHTML=icon("code",16)+" View SQL";
    inspect.setAttribute("aria-pressed","false");
  }
  function play() {
    closeCode(); proofStarted=true; proofTime=0; proofPlaying=moving();
    setStage(proofPlaying ? 0 : 2, false);
    start();
  }
  replay.onclick=play;
  stepButtons.forEach((button,i)=>button.onclick=()=>{
    proofStarted=true; proofPlaying=false;
    closeCode(); setStage(i);
  });
  inspect.onclick=()=>{
    if(!sql.hidden) return closeCode();
    proofStarted=true; proofPlaying=false; setStage(2,false);
    art.setAttribute("hidden",""); sql.hidden=false;
    inspect.setAttribute("aria-pressed","true");
    inspect.innerHTML=icon("git-merge",16)+" Diagram";
  };

  function paintMix(next,reveal=1) {
    values=next;
    const current=next.reduce((s,n)=>s+n,0);
    let offset=0;
    next.forEach((value,i)=>{
      const width=current ? value*100/current : 0;
      const length=Math.max(0, width-1)*reveal;
      circle[i].setAttribute("stroke-dasharray",`${length} ${100-length}`);
      circle[i].setAttribute("stroke-dashoffset",String(-offset));
      legend[i].textContent=usd(value);
      offset+=width;
    });
    number.textContent=usd(current);
  }
  function filter(i,entry=false) {
    const next=productMix(i), channel=channels[i].toLowerCase();
    for(const button of $$("[data-channel]",root))
      button.setAttribute("aria-pressed",String(Number(button.dataset.channel)===i));
    $("#follow-question",root).textContent=i ? `Only ${channel} orders?` : "How much did each product earn?";
    $("#mix-announce",root).textContent=`${channels[i]} revenue ${usd(next.reduce((a,b)=>a+b,0))}`;
    mixStarted=true;
    if (!moving()) { tween=null; paintMix(next); return; }
    tween={from:entry ? next.map(()=>0) : values, next, entry, ms:0};
    start();
  }
  for(const b of $$("[data-channel]",root)) b.onclick=()=>filter(Number(b.dataset.channel));
  paintMix(values);

  function redact(active) {
    mask.dataset.protected=active?"yes":"no";
    for (const b of $$("[data-mask]",root))
      b.setAttribute("aria-pressed",String(active===(b.dataset.mask==="yes")));
    for(const cell of $$(".mask-cell",root)) {
      $("span",cell).setAttribute("aria-hidden",String(active));
      $("i",cell).setAttribute("aria-hidden",String(!active));
    }
    $(".mask-status",mask).textContent=active ? "Two personal columns withheld" : "Source preview with fictional names and emails";
  }
  for(const b of $$("[data-mask]",root)) b.onclick=()=>redact(b.dataset.mask==="yes");

  const ready = () => root.isConnected && !document.hidden && !account.open && moving();
  const working = () => (visible.has(visual)&&(proofPlaying || countTime<780)) ||
    (visible.has(mix)&&tween) || [...lines.keys()].some(svg=>visible.has(svg));
  function start(){
    if(!frame && ready() && working()) {last=0; frame=requestAnimationFrame(tick);}
  }
  function tick(now) {
    frame=0;
    if(!ready() || !working()) return;
    const dt=last ? Math.min(55, now-last) : 16;
    last=now; elapsed+=dt;
    if(visible.has(visual)) {
      if(proofPlaying) {
        proofTime+=dt;
        if(proofTime>=3900) { setStage(2); proofPlaying=false; }
        else if(proofTime>=1800) setStage(1);
      }
      if(stage===2 && countTime<780) {
        countTime=Math.min(780,countTime+dt);
        meter.textContent=usd(total*(1-(1-countTime/780)**3));
      }
    }
    if(tween && visible.has(mix)) {
      tween.ms+=dt;
      const progress=1-(1-Math.min(1,tween.ms/680))**3;
      paintMix(tween.next.map((n,i)=>tween.from[i]+(n-tween.from[i])*progress),tween.entry ? progress : 1);
      if(tween.ms>=680) tween=null;
    }
    if(elapsed-ribbonTime>=1000/32) {
      x+=(targetX-x)*.13; y+=(targetY-y)*.13;
      lines.forEach((wave,svg)=>{ if(visible.has(svg)) wave.draw(elapsed,x,y); });
      ribbonTime=elapsed;
    }
    if(!frame && working()) frame=requestAnimationFrame(tick);
  }
  function activate(el) {
    visible.add(el);
    if(el===visual && !proofStarted) play();
    if(el===mix && !mixStarted) filter(0,true);
    if(el===mask && !mask.classList.contains("shown")) mask.classList.add("shown");
    start();
  }
  const watch = new IntersectionObserver(entries=>{
    for (const {isIntersecting,intersectionRatio,target} of entries) {
      if(isIntersecting && (lines.has(target) || intersectionRatio>=.35)) activate(target);
      else visible.delete(target);
    }
  },{threshold:[0,.35]});
  for(const target of [...lines.keys(),visual,mask,mix]) watch.observe(target);
  root.addEventListener("pointermove",e=>{
    if(e.pointerType==="mouse" && moving()) {
      targetX=e.clientX/innerWidth-.5; targetY=e.clientY/innerHeight-.5;
    }
  },eventOptions);
  root.addEventListener("pointerleave",()=>{targetX=targetY=0;},eventOptions);
  function motionState() {
    const disabled=paused();
    root.classList.toggle("still",disabled);
    motionButton.innerHTML=disabled ? icon("play",15) : pauseIcon;
    motionButton.title=disabled ? "Enable animations" : "Pause animations";
    motionButton.setAttribute("aria-label",motionButton.title);
    if(disabled) {
      proofPlaying=false; setStage(2,false);
      if(tween) { paintMix(tween.next); tween=null; }
      lines.forEach(wave=>wave.reset());
    } else start();
  }
  motionButton.onclick=()=>{
    localStorage.setItem("linkiq:motion",moving()?"off":"on");
    motionState();
  };
  media.addEventListener("change",e=>{ reduced=e.matches; motionState(); },eventOptions);
  document.addEventListener("visibilitychange",start,eventOptions);
  account.addEventListener("close",start,eventOptions);
  const titlebar=$("header",root);
  const progress=()=>{
    const distance=document.documentElement.scrollHeight-innerHeight;
    titlebar.classList.toggle("pinned",scrollY>12);
    titlebar.style.setProperty("--read",Math.min(1,Math.max(0,scrollY/Math.max(distance,1))));
  };
  window.addEventListener("scroll",progress,{...eventOptions,passive:true});
  window.addEventListener("resize",progress,eventOptions);
  progress(); motionState(); setStage(moving()?0:2,false);

  return () => {
    aborter.abort();
    watch.disconnect();
    if(frame) cancelAnimationFrame(frame);
  };
}
