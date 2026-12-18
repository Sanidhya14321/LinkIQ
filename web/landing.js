import { $, $$, api, icon, esc } from "./ui.js";
import { themeSwitch, mountThemeSwitch } from "./theme.js";
import { story, motionControl, mountStory } from "./story.js";
import { sales } from "./sample-sales.js";
import { SOURCES, contours, trend } from "./assembly.js";

const REPO = "https://github.com/Sanidhya14321/LinkIQ";
const logo = '<a class="wordmark" href="#top"><img src="/static/icons/favicon.svg" width="36" height="36" alt="">LinkIQ</a>';
const github = '<img class="git-logo" src="/static/icons/sources/github.svg" alt="" width="18" height="18">';
const start = `<a href="#signup" data-start class="action solid">Get started free ${icon("arrow-right", 17)}</a>`;
const questions = [
  ["Which region brought in the most revenue?", "region", "Revenue by region", "globe"],
  ["Which product sold the most units?", "product", "Top products", "boxes"],
  ["How much did each channel bring in?", "channel", "Sales by channel", "layers"],
  ["How is weekly revenue trending?", "week", "Weekly revenue", "activity"],
];
const fields = ["region", "product", "channel", "units", "revenue", "week"];
const money = n => "$" + n.toLocaleString("en-US");
const initial = questions.length - 1;
const chartIcon = '<svg width="16" height="16" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M3.5 14V8m5.5 6V3m5.5 11v-4"/></svg>';

function answer(index, tab) {
  const [,field] = questions[index], weekly = field === "week", units = field === "product", metric = units ? "units" : "revenue";
  if (tab === "sql") return `<pre><code><b>SELECT</b> ${field}, <b>SUM</b>(${metric}) <b>AS</b> total_${metric}
<b>FROM</b> sales
<b>GROUP BY</b> ${field}
<b>ORDER BY</b> ${weekly ? "week" : `total_${metric} <b>DESC</b>`};</code></pre>`;
  if (tab === "rows") return `<div class="raw-rows" tabindex="0" role="region" aria-label="Sample sales data"><table><thead><tr>${fields.map(k => `<th>${k}</th>`).join("")}</tr></thead>
    <tbody>${sales.map(row => `<tr>${row.map(n => `<td>${n}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  const totals = new Map();
  for (const row of sales) {
    const key = row[fields.indexOf(field)];
    totals.set(key, (totals.get(key) || 0) + row[fields.indexOf(metric)]);
  }
  const sorted = [...totals].sort((a,b) => weekly ? a[0]-b[0] : b[1]-a[1]);
  if (weekly) {
    const [last, revenue] = sorted.at(-1), [first, original] = sorted[0];
    return `<p>Revenue rose from <strong>${money(original)}</strong> in week ${first} to <strong>${money(revenue)}</strong> in week ${last}.</p>${trend(sorted,money)}`;
  }
  const [best, high] = sorted[0];
  const statement = [
    () => `The <strong>${best}</strong> region led sales with <strong>${money(high)}</strong> in revenue.`,
    () => `<strong>${best}</strong> sold the most, with <strong>${high} units</strong> across all regions.`,
    () => `Online orders brought in <strong>${money(totals.get("Online"))}</strong> and retail stores brought in <strong>${money(totals.get("Retail"))}</strong>.`
  ][index]();
  return `<p>${statement}</p><div class="bars">${sorted.map(([label,value]) =>
    `<div><span>${label}</span><i style="width:${100*value/high}%"></i><strong>${units ? value : money(value)}</strong></div>`
  ).join("")}</div>`;
}

function example() {
  return `<section class="walkthrough" id="demo" aria-label="Interactive sales demo">
    <div class="questions">
      <h2>Sample questions</h2>
      <div class="question-list" role="group" aria-label="Sample questions">${[initial,0,1,2].map(i =>
        `<button type="button" data-question="${i}" aria-pressed="${i === initial}">${icon(questions[i][3],17)}<span>${questions[i][2]}</span></button>`).join("")}</div>
      <button class="sheet-title" data-tab="rows">${icon("database",16)} sales.sqlite ${icon("chevron-right",14)}</button>
    </div>
    <div class="worksheet">
      <div class="sheet-top">
        <h3 id="query">${questions[initial][0]}</h3>
        <div role="group" class="sheet-tabs" aria-label="Inspect the answer">
          <button aria-pressed="true" data-tab="result">${chartIcon} Chart</button><button aria-pressed="false" data-tab="sql">${icon("code",16)} SQL</button><button aria-pressed="false" data-tab="rows">${icon("table",15)} Data</button>
        </div>
      </div>
      <div id="result" aria-live="polite">${answer(initial, "result")}</div>
    </div>
  </section>`;
}

function authForm(signup, invited) {
  return `<button type="button" aria-label="Close" class="close-login">${icon("x",20)}</button>
    <img src="/static/icons/favicon.svg" width="45" height="45" alt="LinkIQ">
    <h2 id="account-title">${signup ? "Create your account" : "Welcome back"}</h2>
    <p>${invited ? "Use the email address that received your invitation." : signup ? ($("meta[name=linkiq-demo]") ? "This demo uses Superlinked SIE Cloud. Try the sample data and keep sensitive information out." : "Try the sample sales data or connect a source.") : "Sign in to your LinkIQ workspace."}</p>
    <form id="auth" novalidate>
      ${signup ? '<label for="n">Your name</label><input id="n" name="name" maxlength="80" autocomplete="name" required>' : ""}
      <label for="e">Email</label><input id="e" name="email" type="email" autocomplete="email" required>
      <label for="p">Password</label><input id="p" name="password" type="password" minlength="8" autocomplete="${signup ? "new-password" : "current-password"}" ${signup ? 'aria-describedby="auth-hint"' : ""} required>
      ${signup ? '<p id="auth-hint">Use at least 8 characters.</p>' : ""}
      <p id="autherr" role="alert" hidden></p>
      <button class="action solid" type="submit">${signup ? "Create account" : "Sign in"} ${icon("arrow-right",18)}</button>
    </form>
    <p class="switch-login">${signup ? 'Already have an account? <a href="#login" id="sw">Sign in</a>' : 'New to LinkIQ? <a href="#signup" id="sw">Sign up</a>'}</p>`;
}

function mountAccount(onAuthed) {
  const dialog = $("#account"), invited = !!sessionStorage.getItem("linkiq:invite");
  let submitting = false;
  const close = () => {
    if (submitting) return;
    dialog.close();
    if (/^#(signup|login|invite=)/.test(location.hash)) history.replaceState(null, "", location.pathname + location.search);
  };
  dialog.oncancel = event => { event.preventDefault(); close(); };
  // Keep Tab inside the dialog instead of letting it reach the browser's own controls.
  dialog.onkeydown = event => {
    if (event.key !== "Tab") return;
    const items = $$("button, input, a[href]", dialog), first = items[0], last = items.at(-1);
    if (event.shiftKey ? document.activeElement === first : document.activeElement === last) {
      event.preventDefault(); (event.shiftKey ? last : first).focus();
    }
  };
  dialog.onclick = event => {
    if (event.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) close();
  };
  function route() {
    if (submitting) return;
    const hash = location.hash;
    if (!/^#(signup$|login$|invite=)/.test(hash)) {
      if (dialog.open) dialog.close();
      return;
    }
    const signup = hash !== "#login";
    const email = $("#e",dialog)?.value || "";
    dialog.innerHTML = authForm(signup, invited);
    $(".close-login", dialog).onclick = close;
    $("#e",dialog).value = email;
    if (!dialog.open) dialog.showModal();
    $(signup ? "#n" : "#e", dialog).focus({preventScroll:true});
    $("#sw").onclick = e => {
      e.preventDefault();
      if (submitting) return;
      history.replaceState(null, "", signup ? "#login" : "#signup");
      route();
    };
    $("#auth").onsubmit = async event => {
      event.preventDefault();
      if (submitting) return;
      const f = Object.fromEntries(new FormData(event.target));
      const err = $("#autherr"), button = $("#auth button"), html = button.innerHTML;
      const show = (msg, field) => { err.textContent = msg; err.hidden = false; if (field) $(field).focus(); };
      f.email = f.email.trim();
      if (signup && !f.name.trim()) return show("Enter your name.", "#n");
      if (!/^\S+@\S+\.\S{2,}$/.test(f.email)) return show("Enter a valid email address.", "#e");
      if (f.password.length < 8) return show("Use at least 8 characters.", "#p");
      err.hidden = true;
      submitting = button.disabled = true;
      button.innerHTML = `<span class="spin"></span> ${signup ? "Creating your account…" : "Signing in…"}`;
      try {
        await api("POST", signup ? "/api/signup" : "/api/login", f);
      } catch (error) {
        submitting = button.disabled = false; button.innerHTML = html;
        return show(error.message);
      }
      window.removeEventListener("hashchange", route);
      dialog.close(); document.body.classList.remove("land");
      window.scrollTo(0, 0);
      onAuthed();
    };
  }
  window.addEventListener("hashchange", route);
  if (invited && !location.hash) history.replaceState(null, "", "#signup");
  route();
}

export function renderLanding(onAuthed) {
  document.body.classList.add("land");
  document.title = "LinkIQ | Your data, in plain English.";
  const root = $("#root");
  root.innerHTML = `<div class="product" id="top">
    <a class="skip" href="#main">Skip to content</a>
    <header><div class="frame mast">
      ${logo}
      <nav id="public-nav" aria-label="Page">
        <a href="#demo">Demo</a>
        <a href="#how">How it works</a>
        <a href="#integrations">Integrations</a>
        <a href="#faq">FAQ</a>
        <a href="/guide">Guide</a>
      </nav>
      <div class="accounts">${motionControl}<a href="#login" id="swtop">Sign in</a><a href="#signup" class="action solid">Sign up</a>
        <button type="button" aria-controls="public-nav" aria-expanded="false" class="toggle-menu" aria-label="Menu">${icon("menu",21)}</button>
      </div>
    </div></header>
    <main id="main" tabindex="-1">
      <div class="opening">
        ${contours("east")}
        <div class="frame pitch">
          <h1>Your data, <em>in plain English.</em></h1>
          <p>Ask PostgreSQL, spreadsheets and your company’s APIs the way you would ask a colleague. Every answer shows the read-only SQL or API call behind it, and personal columns stay withheld.</p>
          <div class="pitch-links">${start}<a href="${REPO}" class="action secondary">${github} View on GitHub</a></div>
        </div>
        ${example()}
      </div>
      <section id="integrations" aria-labelledby="works-heading">
        <div class="frame">
          <h2 id="works-heading">Connects to</h2>
          <div class="source-list">${SOURCES.map(([key,name],i) => `<button type="button" data-source="${i}" aria-expanded="false" aria-controls="connector-detail"><img alt="" src="/static/icons/sources/${key}.svg" width="32" height="32">${name}</button>`).join("")}</div>
          <div id="connector-detail" hidden></div>
        </div>
      </section>
      ${story({start,logo,repo:REPO,themeSwitch})}
    <dialog id="account" aria-labelledby="account-title"></dialog>
  </div>`;

  mountThemeSwitch(root);
  const menu = $(".toggle-menu");
  function toggleMenu(open) {
    menu.setAttribute("aria-expanded", String(open));
    menu.innerHTML = icon(open ? "x" : "menu",21);
    $(".mast").classList.toggle("expanded",open);
  }
  menu.onclick = () => toggleMenu(menu.getAttribute("aria-expanded") !== "true");
  $(".product").onclick = e => { if (!e.composedPath().includes(menu) && menu.getAttribute("aria-expanded") === "true") toggleMenu(false); };
  $(".product").onkeydown = e => {
    if (e.key === "Escape" && menu.getAttribute("aria-expanded") === "true") { toggleMenu(false); menu.focus(); }
  };

  const choices = $$(".source-list [data-source]"), detail = $("#connector-detail");
  for (const node of $$("[data-source]")) node.onclick = () => {
    const i = Number(node.dataset.source), choice = choices[i];
    const close = node === choice && choice.getAttribute("aria-expanded") === "true";
    for (const el of choices) el.setAttribute("aria-expanded", String(!close && choice === el));
    detail.hidden = close;
    if (!close) {
      const [,name,description] = SOURCES[i];
      const note = name === "Google Sheets" && $("meta[name=linkiq-demo]") ? " This is unavailable on the public demo." : "";
      detail.innerHTML = `<div><strong>${esc(name)}</strong> ${esc(description + note)}</div><a href="/guide#connect">Setup guide</a><button aria-label="Close details">${icon("x")}</button>`;
      $("button",detail).onclick = () => { choice.click(); choice.focus(); };
      if (choice !== node) {
        choice.focus({preventScroll:true});
        $("#integrations").scrollIntoView({block:"center"});
      }
    }
  };
  let question = initial, tab = "result";
  for (const control of $$("[data-question], [data-tab]")) control.onclick = () => {
    if (control.hasAttribute("data-question")) question = Number(control.dataset.question);
    tab = control.dataset.tab || "result";
    for (const b of $$("[data-question]")) b.setAttribute("aria-pressed", String(question === Number(b.dataset.question)));
    for (const b of $$("[data-tab]")) b.setAttribute("aria-pressed", String(tab === b.dataset.tab));
    $("#query").textContent = questions[question][0];
    $("#result").innerHTML = answer(question,tab);
  };
  $("#result").onclick = e => {
    const point = e.target.closest(".week-point");
    if (!point) return;
    const enable = point.getAttribute("aria-pressed") !== "true";
    for (const b of $$(".week-point")) b.setAttribute("aria-pressed", String(enable && b === point));
  };
  const stopStory = mountStory($(".product"));
  mountAccount(() => {stopStory(); onAuthed();});
  if (["#how","#integrations","#demo","#followups","#privacy","#faq"].includes(location.hash)) $(location.hash).scrollIntoView({behavior:"instant"});
}
