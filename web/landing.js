// The signed-out page (Impeccable "Persuade" mode): the offer, the action in its working form (sign up right in the
// hero), and proof only this product can show: a real answer with its evidence, and measured results.
import { $, api, icon, toast, codeBlock } from "./ui.js";
import { themeSwitch, mountThemeSwitch } from "./theme.js";

const REPO = "https://github.com/Sanidhya14321/LinkIQ";
const SQL = `SELECT "t1"."product_name", round((sum("t0"."unit_price"::text::numeric * "t0"."quantity"))::numeric, 2)
  AS "total_revenue" FROM "public"."order_details" t0
  JOIN "public"."products" "t1" ON "t0"."product_id" = "t1"."product_id"
  GROUP BY "t1"."product_name" ORDER BY "total_revenue" DESC NULLS LAST LIMIT 5`;

const STEPS = [
  ["Guard", "Change requests and personal-data asks are refused.", "GLiClass"],
  ["Follow-up", "“only Germany” becomes a full question.", "rules"],
  ["Memory", "The same question with the same values reuses its plan.", "MiniLM encode"],
  ["Route", "Shortlist the tables that fit.", "MiniLM + cross-encoder"],
  ["Filters", "“United States” finds USA in the data.", "GLiNER + encode"],
  ["Rules", "Most questions are planned here, with no LLM.", "deterministic"],
  ["Slots", "Wordy questions are read into measure and grouping.", "GLiNER2"],
  ["Small LLM", "Only when nothing cheaper can plan. Fills a plan, never SQL.", "Qwen3.5-4B"],
];

function authForm(mode, invited) {
  const signup = mode === "signup";
  return `<div class="authcard" id="authcard">
    <h2>${signup ? "Create your workspace" : "Welcome back"}</h2>
    <p class="sub">${invited ? "You've been invited. Use the email address the invitation was sent to." :
      signup ? "Free and local. Your data and the models stay on your machine." : "Sign in to your LinkIQ."}</p>
    <form id="auth" novalidate>
      ${signup ? `<label for="n">Your name</label><input id="n" name="name" autocomplete="name" required>` : ""}
      <label for="e">Work email</label><input id="e" name="email" type="email" autocomplete="email" required>
      <label for="p">Password</label><input id="p" name="password" type="password" minlength="8" autocomplete="${signup ? "new-password" : "current-password"}" required>
      ${signup ? `<p class="hint">At least 8 characters.</p>` : ""}
      <p class="errbox small" id="autherr" role="alert" aria-live="polite" hidden></p>
      <button class="primary" type="submit">${signup ? "Create account" : "Sign in"} ${icon("arrow-right", 16)}</button>
    </form>
    <p class="switchline">${signup ? `Already have an account? <a href="#login" id="sw">Sign in</a>` : `New to LinkIQ? <a href="#signup" id="sw">Create an account</a>`}</p>
  </div>`;
}

export function renderLanding(mode, onAuthed) {
  const invited = !!sessionStorage.getItem("linkiq:invite");
  document.body.classList.add("land");
  $("#root").innerHTML = `
  <div class="land">
    <a class="skip" href="#main">Skip to content</a>
    <header class="wrap bar">
        <a class="brand" href="#"><span class="mark" aria-hidden="true"></span>LinkIQ</a>
        <nav aria-label="Page">
          <a href="#evidence">Evidence</a><a href="#how">How it works</a><a href="#systems">Systems</a><a href="#results">Results</a><a href="/guide">Guide</a>
          <a href="${REPO}" rel="noopener">GitHub</a>
          ${themeSwitch()}
          <a class="btn small" href="#${mode === "signup" ? "login" : "signup"}" id="swtop">${mode === "signup" ? "Sign in" : "Create account"}</a>
        </nav>
    </header>
    <main id="main" tabindex="-1">
    <div class="wrap">
      <div class="hero">
        <div>
          <h1>Every backend your company runs, one place to ask.</h1>
          <p class="lede">LinkIQ connects your company's services and endpoints (REST and OpenAPI, MCP servers, GraphQL),
            from many teams and partner companies, together with databases and files. Ask any of them in plain English:
            small models on <a href="https://superlinked.com/" rel="noopener">Superlinked SIE</a> pick the endpoint, fill
            its inputs from your question, and show the call behind every number.</p>
          <ul class="promises">
            <li>${icon("circle-check", 18)}<span><b>Every endpoint on one platform.</b> OpenAPI, MCP and GraphQL services next to Postgres, SQLite, Excel and Sheets.</span></li>
            <li>${icon("circle-check", 18)}<span><b>Inputs come from your question.</b> When LinkIQ would have to guess, it shows you the form instead.</span></li>
            <li>${icon("circle-check", 18)}<span><b>Read-only by design. Personal data <span class="redact">${icon("eye-off", 11)}withheld</span>.</b> Models never write SQL or calls; LinkIQ checks and builds them.</span></li>
            <li>${icon("circle-check", 18)}<span><b>Wrong? Say why.</b> LinkIQ proposes a fix, tests it, and an owner applies it as a new version.</span></li>
          </ul>
        </div>
        <div id="authslot">${authForm(mode, invited)}</div>
      </div>
    </div>

    <section class="band" id="evidence"><div class="wrap two silver">
      <div>
        <h2 class="display">Every number arrives with its evidence.</h2>
        <p class="intro">Under each answer: the tables it read, which step planned it, how long it took and the exact
          read-only SQL. Masked details inside text are drawn as redaction marks, so you can see what LinkIQ held back.</p>
        <p class="intro">When part of a question can't be placed, LinkIQ asks instead of answering a different question.
          On Wayfare's listings, “cheap” is asked back until someone defines it, not answered with a guess.</p>
        <div class="cta"><a class="btn primary" href="#signup" data-start>Try it on your data ${icon("arrow-right", 16)}</a>
          <a class="btn" href="${REPO}#for-judges-see-it-in-two-minutes" rel="noopener">${icon("play", 16)} See the demo account</a></div>
      </div>
      <div class="specimen" aria-label="An example answer">
        <div class="q">top 5 products by revenue</div>
        <div class="a answer-card">
          <div class="answer">Côte de Blaye has the highest total revenue at 149,984.20, followed by Thüringer Rostbratwurst
            (87,736.40) and Raclette Courdavault (76,296). Together the top five add up to 414,130.50.</div>
          <div class="evidence">
            <span class="src">${icon("table", 12)}public.order_details</span><span class="src">${icon("table", 12)}public.products</span>
            <span class="sep"></span><span>planned by rules</span><span class="sep"></span><span class="num">151 ms</span>
            <span class="sep"></span><span class="redact">${icon("eye-off", 11)}17 personal columns withheld</span>
          </div>
          <details open><summary>SQL that ran (read-only)</summary>${codeBlock(SQL, {label: "Copy SQL"})}</details>
        </div>
        <div class="a answer-card">
          <div class="small muted caption">A note from a support ticket, as LinkIQ shows it:</div>
          <div class="answer">Customer asked to be called back at <span class="redact">${icon("eye-off", 11)}phone number</span> about the refund.</div>
        </div>
      </div>
    </div></section>

    <section class="band ink" id="how"><div class="wrap">
      <h2 class="display">Cheapest step first. Most questions never reach the LLM.</h2>
      <p class="intro">Every step runs on <a href="https://superlinked.com/" rel="noopener">Superlinked SIE</a>
        (SIE Cloud or your own machine), and each has a fallback, so LinkIQ still answers with rules and keywords when the models are off.</p>
      <div class="pipeline">${STEPS.map(([n, d, m], i) => `<div class="${i === 7 ? "llm" : ""}"><b>${n}</b><span>${d}</span><span class="model">${m}</span></div>`).join("")}</div>
      <p class="intro after">Then the compiler checks the plan against your schema (shared tables only, personal columns
        refused, joins along foreign keys, no double counting) and runs it in a READ ONLY transaction with a timeout and a row cap.</p>
    </div></section>

    <section class="band" id="systems"><div class="wrap">
      <h2 class="display">Connect what the company already runs.</h2>
      <div class="ledger">
        <div class="lrow"><h3>PostgreSQL databases</h3><p>Paste a read-only URL. LinkIQ reads the schema and keys, withholds
          personal columns by name and by what their values look like, and types columns by meaning, so “revenue by country”
          finds <code>amt_usd</code> and <code>ctry</code>.</p></div>
        <div class="lrow"><h3>Company systems over HTTPS</h3><p>A remote MCP server or a REST API with an OpenAPI spec, with
          a token, API key or basic auth stored encrypted. Read-only tools switch on; tools that may change data wait for an
          owner, and every call to one needs a person to confirm it. A tool runs on its own only when every input comes from
          the question.</p></div>
        <div class="lrow"><h3>Datasets and ML</h3><p>Join tables across databases, upload a CSV, and prepare it for machine
          learning with an explained recipe, fitted on the training rows only, plus the matching Python.</p></div>
        <div class="lrow"><h3>Claude and Cursor</h3><p>An MCP server with a personal read-only token: the AI
          sees exactly what you can see, and every question is in the activity log.</p></div>
      </div>
      <div class="two shots">
        <img class="shot" src="/static/img/08-petstore-tools.jpg" alt="The Swagger Petstore REST API connected: read-only operations on, operations that change data off" loading="lazy" width="960" height="600">
        <img class="shot" src="/static/img/11-deepwiki-confirm.jpg" alt="A DeepWiki MCP tool waiting for a person to confirm its inputs" loading="lazy" width="960" height="600">
      </div>
    </div></section>

    <section class="band" id="results"><div class="wrap">
      <h2 class="display">Measured, not claimed.</h2>
      <p class="intro">Every answer below was compared with hand-written SQL or with the system's own data. Each check is in the repository and runs with one command.</p>
      <div class="tablewrap results-wrap"><table class="results">
        <thead><tr><th>Check</th><th>Data</th><th class="num">Correct</th><th class="num">Wrong</th></tr></thead>
        <tbody>
          <tr><td>The demo account, every feature</td><td class="muted">Wayfare: 14 sources on real public data and live APIs</td><td class="num">39 / 39</td><td class="num">0</td></tr>
          <tr><td>Real-data questions</td><td class="muted">OurAirports + OpenFlights, Inside Airbnb</td><td class="num">39 / 39</td><td class="num">0</td></tr>
          <tr><td>Held-out questions</td><td class="muted">written before the first run, never changed</td><td class="num">30 / 32</td><td class="num">0</td></tr>
          <tr><td>Same, with the models switched off</td><td class="muted">rules and keywords only</td><td class="num">38 / 39</td><td class="num">0</td></tr>
          <tr><td>Company systems end to end</td><td class="muted">an MCP server and a REST API</td><td class="num">26 / 26</td><td class="num">–</td></tr>
          <tr><td>Questions across several sources</td><td class="muted">Stays, Flights and the live ECB rates</td><td class="num">19 / 21</td><td class="num">0</td></tr>
        </tbody>
      </table></div>
      <div class="cta"><a class="btn primary" href="#signup" data-start>Create your workspace ${icon("arrow-right", 16)}</a>
        <a class="btn" href="${REPO}" rel="noopener">${icon("external-link", 16)} Read the code</a></div>
    </div></section>

    </main>
    <div class="wrap"><footer><div class="row">
      <span><a class="brand" href="#"><span class="mark" aria-hidden="true"></span>LinkIQ</a></span>
      <span>Apache-2.0 · runs locally, SIE telemetry off · <a href="${REPO}/blob/main/LICENSE" rel="noopener">Licence</a> ·
        <a href="${REPO}#licence" rel="noopener">Third-party credits</a> · <a href="${REPO}" rel="noopener">GitHub</a></span>
    </div></footer></div>
  </div>`;

  const mount = m => {
    $("#authslot").innerHTML = authForm(m, invited);
    $("#swtop").textContent = m === "signup" ? "Sign in" : "Create account";
    $("#swtop").setAttribute("href", `#${m === "signup" ? "login" : "signup"}`);
    $("#sw").onclick = e => { e.preventDefault(); history.replaceState(null, "", `#${m === "signup" ? "login" : "signup"}`); mount(m === "signup" ? "login" : "signup"); requestAnimationFrame(() => ($("#n") || $("#e"))?.focus()); };
    $("#auth").onsubmit = async e => {
      e.preventDefault();
      const f = Object.fromEntries(new FormData(e.target));
      const err = $("#autherr"), btn = $("#auth button[type=submit]");
      if (m === "signup" && !f.name.trim()) return show("Tell us your name.");
      if (!/^\S+@\S+\.\S{2,}$/.test(f.email)) return show("Use a valid work email.");
      if (f.password.length < 8) return show("Use a password of at least 8 characters.");
      btn.disabled = true; btn.innerHTML = `<span class="spin"></span> ${m === "signup" ? "Creating your workspace" : "Signing in"}`;
      try { await api("POST", m === "signup" ? "/api/signup" : "/api/login", f); document.body.classList.remove("land"); onAuthed(); }
      catch (x) { show(x.message); btn.disabled = false; btn.innerHTML = `${m === "signup" ? "Create account" : "Sign in"} ${icon("arrow-right", 16)}`; }
      function show(msg) { err.textContent = msg; err.hidden = false; }
    };
  };
  mount(mode);
  mountThemeSwitch($("#root"));
  $("#swtop").onclick = e => { e.preventDefault(); const m = $("#n") ? "login" : "signup"; history.replaceState(null, "", `#${m}`); mount(m); window.scrollTo({top: 0}); };
  document.querySelectorAll("[data-start]").forEach(a => a.onclick = e => {
    e.preventDefault(); if (!$("#n")) mount("signup"); window.scrollTo({top: 0, behavior: "smooth"}); setTimeout(() => $("#n")?.focus(), 300); });
  if (invited) toast("Sign in or create an account with the invited email to join the workspace.");
}
