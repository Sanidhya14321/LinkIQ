// The user guide: every feature and how to use it. One source, shown in two places: the Guide page inside the app and
// the public page at /guide (readable before signing in). Plain HTML strings, no build step.
import { icon, esc } from "./ui.js";

const SL = `<a href="https://superlinked.com/" rel="noopener">Superlinked</a>`;
const SIE = `<a href="https://superlinked.com/" rel="noopener">Superlinked SIE</a>`;

// Each section: [id, title, icon, html]. The order is the order people meet the features.
const SECTIONS = [
  ["start", "Start in five minutes", "arrow-right", `
    <p>LinkIQ puts every backend your company runs on one platform. Connect the services and endpoints of many teams,
    and of partner companies: REST APIs (OpenAPI or Swagger), MCP servers and GraphQL APIs. Add databases, spreadsheets and
    files next to them. Then ask any of them, or all of them at once, in plain English. LinkIQ picks the endpoint, fills its
    inputs only with values from your question, joins results across sources, and shows the exact call or read-only query
    behind every number. The language understanding runs on small models served by ${SIE}, the Superlinked Inference
    Engine, and most questions need no model call at all.</p>
    <ol class="steps">
      <li><b>Sign in.</b> Create an account, or use the demo account (see <a href="#demo">The demo account</a>), which
        already has real public databases, files and live services connected.</li>
      <li><b>Connect a source.</b> Press <b>Connect</b> and paste the address of a company service (an OpenAPI
        description, an MCP server or a GraphQL endpoint), a read-only database URL, or a file. LinkIQ reads its tools or
        tables, finds personal data and gets ready in the background.</li>
      <li><b>Ask.</b> Open <b>Ask</b> and type a question such as <q>average price by city</q> or <q>top 5 airlines
        by number of routes</q>. Follow up with <q>only Porto</q>, <q>by room type instead</q> or <q>top 3</q>. The same box takes commands too: <q>open the knowledge base</q>,
        <q>switch to Stays</q>, <q>run Routes by destination country</q>, <q>list my saved tools</q> or <q>what can I do?</q>.</li>
      <li><b>Check.</b> Open <b>Tool call that ran</b> (or <b>SQL that ran</b>) and <b>How LinkIQ answered</b> under any
        answer. If it's right, press <b>Helpful</b>. If it's wrong, press <b>Wrong?</b> and say why: LinkIQ proposes a
        tested fix (see <a href="#corrections">Correct a wrong answer</a>).</li>
    </ol>`],

  ["connect", "Connect your data", "plug", `
    <p>Everything you connect becomes a <b>workspace</b>: pick it in the selector at the top of the page. You can connect
    as many as you like and ask them together.</p>
    <h3>Company services and endpoints</h3>
    <ul>
      <li><b>REST APIs</b>: paste the address of the OpenAPI (or Swagger) description, for example
        <code>https://api.frankfurter.dev/v1/openapi.json</code>.</li>
      <li><b>MCP servers</b>: paste the server's address and, if it needs one, its key.</li>
      <li><b>GraphQL</b>: paste the endpoint. If the service hides its schema, paste the schema text when LinkIQ asks.</li>
    </ul>
    <p>Each operation becomes a <b>tool</b>. Tools that only read are switched on. Tools that could change data stay off
    until an owner reviews them, and even then every call asks you to confirm first.</p>
    <p>Connect as many services as you like, from different teams or companies: LinkIQ keeps one list of every endpoint,
    routes each question to the right one, and can call several in one answer (see <a href="#everything">Ask every source
    at once</a>). When it connects a service, LinkIQ also records a few read-only calls as <b>test cases</b>; corrections
    must keep passing them.</p>
    <h3>Databases</h3>
    <ul>
      <li><b>PostgreSQL</b>: paste a URL such as <code>postgresql://reader@host:5432/sales</code>. Use a login that can
        only read. LinkIQ lists the tables that login can see; you choose which to share. Queries always run in a
        read-only transaction with a time limit and a row cap.</li>
      <li><b>Database files</b>: <b>Connect → Database file</b> takes a SQLite file, a DuckDB file or several Parquet
        files. Files are opened read-only, with network and disk access switched off. To update the data, open
        <b>Data</b> and press <b>Upload a new version</b>; the workspace, its members and its row rules stay the same.</li>
    </ul>
    <h3>Files, links and spreadsheets</h3>
    <ul>
      <li><b>CSV, Excel and JSON</b>: drop a file on <b>Connect → File</b>. For an Excel workbook, tick the sheets you
        want: each sheet becomes a table, and sheets that share an <code>…_id</code> column are linked.</li>
      <li><b>A link</b>: paste the address of a CSV, Excel or JSON file, or a Google Sheets share link. Press
        <b>Refresh</b> on the Data page to read it again.</li>
    </ul>
    <h3>What happens when you connect</h3>
    <ol class="steps">
      <li>LinkIQ reads the tables, columns and keys, and samples values, so <q>Brazil</q> finds <code>billing_country</code>.</li>
      <li>${SL} models look for personal data (emails, phone numbers, names, addresses). A column that is mostly personal is
        <b>withheld</b>; one with some personal values is <b>masked</b> wherever it appears.</li>
      <li>A <b>self-test</b> runs in the background: LinkIQ writes questions about your data, answers them, and checks each
        answer against a query it built itself. Only answers that match are kept as worked examples (see <a href="#quality">Quality</a>).</li>
      <li>A search index is built so you can <a href="#search">search by meaning</a>.</li>
    </ol>`],

  ["ask", "Ask questions", "message-square", `
    <p>Write the question as you would ask a colleague. A good question names <b>what to measure</b> (revenue, number of
    orders, average price), <b>how to break it down</b> (by country, per month) and any <b>filters</b> (in 2023, only
    Germany, above 100).</p>
    <div class="grid2">
      <div><h3>Questions that work well</h3><ul class="small">
        <li><q>how many customers per country</q></li><li><q>revenue by month in 2023</q></li>
        <li><q>top 5 products by quantity sold</q></li><li><q>average invoice total in Germany</q></li>
        <li><q>which category has the most products</q></li><li><q>list the orders shipped to France</q></li></ul></div>
      <div><h3>Follow-ups</h3><ul class="small">
        <li><q>only Brazil</q>, <q>what about France</q></li><li><q>by year instead</q>, <q>per quarter</q></li>
        <li><q>top 3</q>, <q>lowest first</q></li></ul>
        <p class="small muted">LinkIQ shows how it understood the follow-up (<b>Understood as …</b>).</p></div>
    </div>
    <h3>Reading an answer</h3>
    <ul>
      <li>The answer is written as text (or a table: switch with <b>Text / Tables</b>), with the rows underneath.</li>
      <li><b>SQL that ran</b> or <b>Tool call that ran</b>: the exact query or call. Models never write SQL; they fill in a
        plan, and LinkIQ checks the plan and writes the SQL itself.</li>
      <li><b>How LinkIQ answered</b>: each step, which ${SL} model (if any) took it, and how long it took. Many answers
        say <q>rules only, no model call</q>: they cost nothing.</li>
      <li><b>Takeaway</b>: a one-sentence summary, shown only if every number in it appears in the rows.</li>
      <li><b>Export</b>: CSV, JSON or a Markdown report of one answer, or of the whole conversation. Exports are worked out
        again under your access today.</li>
    </ul>
    <h3>When LinkIQ asks back</h3>
    <p>LinkIQ never guesses. If part of your question can't be placed, it asks instead of leaving that part out:</p>
    <ul>
      <li><b>A word it doesn't know</b>: <q>What counts as a long track?</q> Reply in your own words (<q>long = milliseconds
        &gt; 300000</q>) or use the small form. It answers with your definition and offers to save it to the glossary.</li>
      <li><b>Two readings</b>: it shows both; pick one and it remembers your choice.</li>
      <li><b>A table that isn't shared yet</b>: an owner can share it in one click.</li>
    </ul>
    <h3>Other languages</h3>
    <p>Ask in Spanish, German, French and more: LinkIQ translates the question with ${SL} models, shows how it
    understood it, and asks you to rephrase if the translation isn't reliable.</p>`],

  ["everything", "Ask every source at once", "layers", `
    <p>Tick <b>Ask every source</b> under the question box. LinkIQ picks the source that knows your question's words;
    if two could answer, it asks which you mean.</p>
    <h3>Questions that need several sources</h3>
    <p>When a question names two or more sources, or needs them together, LinkIQ splits it into <b>steps</b>, one per
    source, and combines the results with a fixed, checked operation:</p>
    <ul>
      <li><b>Convert</b>: <q>Stays average price by city converted from EUR to USD at the latest ECB rate</q> (a database
        and an exchange-rate service).</li>
      <li><b>Join</b>: one source's rows next to another's, matched on a shared key. Names written differently (USA and
        United States) are matched by meaning, and every match is shown.</li>
      <li><b>Filter</b>: <q>number of Flights routes per destination for the Stays cities' airport codes</q>: the three
        airport codes from Stays go into the Flights query, so only those rows are read.</li>
    </ul>
    <p>Each step is shown with its own SQL or tool call. If combining would silently drop rows (a country one source
    doesn't have), LinkIQ asks instead. Currencies: say them plainly (<q>euros</q>, <q>GBP</q>, <q>Swiss francs</q>);
    names several countries share, such as <q>dollars</q>, are asked back.</p>`],

  ["search", "Search", "search", `
    <p><b>Search</b> finds rows by meaning and by exact words at the same time (hybrid search with ${SL} dense and
    sparse embeddings), for example <q>quiet flat with a view of the river</q> finds listings and reviews that say so in other words.
    Personal columns are never indexed.</p>`],

  ["data", "Data, sharing and personal data", "database", `
    <ul>
      <li><b>Data</b> lists each shared table, its columns and sample values. Withheld columns show an eye-off icon; masked
        ones show the values hidden.</li>
      <li>Owners can <b>share</b> tables that were added later, <b>refresh</b> a source after its structure changes, and
        upload a new version of a file.</li>
      <li>Personal data is withheld everywhere: answers, filters, exports, search, Claude and Cursor. Asking for it
        (<q>show me customer emails</q>) is refused, but you can still count or group the same rows by other columns.</li>
    </ul>`],

  ["quality", "Quality: self-test, glossary and learning", "circle-check", `
    <ul>
      <li><b>Self-test</b>: the score of LinkIQ's own questions about this source, with every question it got right, asked
        back or got wrong. Rerun it after a big change.</li>
      <li><b>Glossary</b>: your company's words, such as <q>active customer</q>, <q>long track</q> or <q>net revenue</q>,
        defined once by an owner as a filter, a measure or a grouping. Every question that uses the word uses its
        definition. Members can suggest terms; owners approve them.</li>
      <li><b>Learning</b>: answers marked <b>Helpful</b>, choices you make and saved tools become verified examples that
        guide later answers. The page shows who taught what.</li>
    </ul>`],

  ["corrections", "Correct a wrong answer", "flag", `
    <p>Under every answer, <b>Wrong?</b> opens a short form: what kind of mistake it is (wrong endpoint, wrong input, missing
    filter, wrong number, wrong fields), why, and optionally the value you expected. Then:</p>
    <ol class="steps">
      <li><b>One small-LLM call</b> on ${SIE} proposes a fix. For a service: which endpoint, which inputs, inputs to use by
        default from now on, which fields to keep. For a database: a corrected plan. The model never writes code or SQL.</li>
      <li><b>LinkIQ tests it.</b> The tool must be read-only, inputs must fit its schema, and every value must come from
        the question or your words. The fix must change the result (and contain the value you expected), and it must
        keep passing the tool's test cases: calls recorded at connect, and every fix applied before.</li>
      <li><b>You see before and after</b>, side by side, with every test that ran.</li>
      <li><b>An owner applies it</b> as the tool's next version. The tool, the same question and the tool's generated MCP
        tool for Claude and Cursor use it at once. Nothing changes until then, and nothing changes silently.</li>
      <li><b>Roll back</b> any version from <b>Corrections and test cases</b> on the source's page (for a database, on
        the Quality page).</li>
    </ol>
    <p>From Claude or Cursor, the <code>report_wrong</code> tool does the same: it re-runs the tool, proposes and tests a fix,
    and leaves it for an owner to apply in the web app. A token can never apply a fix.</p>`],

  ["tools", "Saved tools", "bookmark", `
    <p>Press <b>Save as a tool</b> under an answer to keep it as a fixed, checked query the team can rerun with one click,
    always with fresh data. Saved tools also appear in Claude and Cursor.</p>`],

  ["datasets", "Datasets: combine and prepare data", "git-merge", `
    <ul>
      <li><b>Combine two tables</b>, even from different databases, into a new dataset. Preview before you build.
        Personal columns are never copied; masked text stays masked.</li>
      <li><b>Import a file or link</b> as a dataset.</li>
      <li><b>Prepare for ML</b>: choose a target column, and LinkIQ splits the rows into training and test sets, fitting
        any scaling on the training rows only.</li>
      <li>Every dataset can be asked, searched and exported like a database. Under an answer from a company system,
        <b>Save as dataset</b> keeps those rows as a table you can join with your databases.</li>
    </ul>`],

  ["team", "Team, roles and row rules", "users", `
    <ul>
      <li><b>Owners</b> connect sources, share tables, review tools and manage the glossary. <b>Analysts</b> ask, search
        and export.</li>
      <li>Invite people from <b>Team</b>. An invitation link works only for the email it was sent to, once.</li>
      <li><b>Row rules</b> limit a member to some rows, for example <code>region = EU</code>. They apply to every answer,
        saved tool, export and Claude call, inside the SQL itself.</li>
      <li><b>Activity</b> shows who asked what, and <b>what people ask</b> grouped by meaning.</li>
    </ul>`],

  ["alliances", "Organizations and alliances", "boxes", `
    <p>Several companies can share one LinkIQ and each other's data, under agreements each owner controls.</p>
    <ol class="steps">
      <li><b>Create your organization</b> on the <b>Organization</b> page, and add the sources it owns.</li>
      <li><b>Bring people in</b>, whichever way suits you:
        <ul>
          <li><b>Join keys</b>: create a one-time key (choose how many uses, an expiry and, optionally, an email domain)
            and send it however you like. The other person pastes it on their Organization page.</li>
          <li><b>Email domains</b>: register a domain such as <code>partner.com</code>. Anyone who signs in with that domain
            joins, either after an admin approves them (the default) or automatically.</li>
          <li><b>Configuration file</b>: whoever runs LinkIQ can list organizations, domains and alliances in a JSON file
            (<code>LINKIQ_ALLIANCE_CONFIG</code>). Those settings show as <b>Managed</b>.</li>
          <li><b>Email invitations</b> still work too.</li>
        </ul></li>
      <li><b>Form an alliance</b> with other organizations, and <b>share</b> a source with it. A sharing agreement says which
        tables and columns, which rows, whether only totals may be seen (small groups are left out), and until when.
        Connected systems can be shared too: read-only tools only, with inputs you can fix (for example <code>region = EU</code>).</li>
      <li>Partners ask your data like their own, inside the agreement, enforced in the SQL. Your admins see, on the
        Organization page, who from which company asked what. Revoking a share takes effect at once, including for
        earlier conversations and exports.</li>
    </ol>`],

  ["ai", "Use LinkIQ from Claude or Cursor", "plug", `
    <p>Open <b>Use in Claude / Cursor</b>, create a personal token, and copy the configuration it shows. Claude or Cursor
    then sees exactly what you see, read-only: tools to ask any source, search, describe tables, run saved tools and
    call read-only system tools, plus one tool per shared table and per saved question, rebuilt when your data changes.</p>`],

  ["safety", "Privacy and safety", "shield-check", `
    <ul>
      <li><b>Read-only, always.</b> Requests to change data are refused; database queries run in read-only transactions.</li>
      <li><b>No wrong answers on purpose.</b> If any part of a question can't be placed, LinkIQ asks or refuses rather than
        answering part of it. A filter value must come from your question; a model can't invent one.</li>
      <li><b>Guardrails.</b> Attempts to override LinkIQ's instructions are refused by rule; other free-text questions are
        checked by a guard model on ${SIE} before anything else reads them.</li>
      <li><b>Personal data</b> is withheld or masked on every path out (see <a href="#data">Data</a>).</li>
      <li><b>Company systems</b> run only read-only tools without asking; every input must come from your question, or
        LinkIQ shows the form so you can fill it in.</li>
    </ul>`],

  ["models", "Superlinked SIE and costs", "cpu", `
    <p>LinkIQ uses small, specialised models instead of one large one, all served by ${SIE}: either on your own machine
    (free) or on SIE Cloud with one API key. The <b>Models</b> page lists each one with its speed and a warm-up button.</p>
    <table class="small"><thead><tr><th>Job</th><th>Superlinked SIE model (SIE Cloud)</th></tr></thead><tbody>
      <tr><td>Find the right tables, values and search results (dense)</td><td class="mono">BAAI/bge-m3</td></tr>
      <tr><td>Search by exact words (sparse)</td><td class="mono">prithivida/Splade_PP_en_v2</td></tr>
      <tr><td>Rank tables, tools and suggestions</td><td class="mono">Qwen/Qwen3-Reranker-0.6B</td></tr>
      <tr><td>Find names, places and products in a question</td><td class="mono">urchade/gliner_multi-v2.1</td></tr>
      <tr><td>Find personal data in values</td><td class="mono">urchade/gliner_multi_pii-v1</td></tr>
      <tr><td>Classify questions and column types</td><td class="mono">knowledgator/gliclass-instruct-large-v1.0</td></tr>
      <tr><td>Fill in a plan when the rules can't</td><td class="mono">Qwen/Qwen3.5-4B</td></tr>
      <tr><td>Guardrail on questions</td><td class="mono">Qwen/Qwen3Guard-Gen-4B</td></tr></tbody></table>
    <h3>Why most answers cost nothing</h3>
    <p>LinkIQ takes the cheapest step first. When every word of a question is a table, a column, a stored value or an
    analysis word (<q>how many</q>, <q>by</q>, <q>top 5</q>), the rules answer it with <b>no model call at all</b>. Only
    questions with free text go through the guard model, routing and, as a last resort, the language model. Common
    cross-source questions (a conversion, <q>… alongside …</q>) are split by rules too. Each answer's cost in SIE credits
    is shown on the <b>Models</b> page, per feature and per model.</p>`],

  ["demo", "The demo account", "play", `
    <p>Run <code>make travel-data</code>, <code>make demo-system</code> and then <code>make demo</code> once. It builds
    <b>Wayfare</b>, a travel marketplace whose products all run on real public data, in your local LinkIQ, proves every
    feature on it and signs nothing up anywhere else. Then sign in as <b>demo@linkiq.local</b> with password
    <b>linkiq-demo</b> and open <b>Results</b> to see the run.</p>
    <ul>
      <li><b>Databases</b>: Flights (OurAirports and OpenFlights: airports, airlines, 65,282 routes) and Stays (Inside
        Airbnb: 55,807 listings in Lisbon, Porto and Barcelona, with reviews), on your local PostgreSQL.</li>
      <li><b>Files</b>: Porto availability (Parquet), Tourism (World Bank indicators, an Excel workbook with two sheets),
        traveller policies (JSON), country codes (a CSV link) and a partner's runway file (SQLite).</li>
      <li><b>Services</b>: Wayfare Support (the company's own MCP server: tickets and a help centre), European Central Bank
        exchange rates (REST), Open-Meteo weather (REST), the Countries GraphQL service and Wikivoyage travel guides.</li>
      <li><b>People</b>: a partner company sharing its runway file as totals only, an outsider who sees nothing, and an
        analyst whose row rule shows Porto only.</li>
    </ul>`],

  ["faq", "Troubleshooting", "info", `
    <dl class="faq">
      <dt>The first answers on a new source are slow.</dt><dd>LinkIQ is still profiling and building the search index in the
        background. Answers that need only the rules are instant; others speed up within a few minutes.</dd>
      <dt>LinkIQ keeps asking back.</dt><dd>Name the measure and the grouping (<q>revenue by country</q>), use the column's
        words, or define your company's word once in the glossary.</dd>
      <dt>The sidebar says SIE off.</dt><dd>The ${SL} models aren't reachable. LinkIQ still answers with rules and exact
        matching, and asks back more often. Start the local server (<code>make sie</code>) or check
        <code>LINKIQ_SIE_API_KEY</code>.</dd>
      <dt>A column I need is missing.</dt><dd>It may be withheld as personal data, or the table may not be shared yet: see
        <b>Data</b>, or ask an owner.</dd>
    </dl>`],
];

/** The guide as HTML. `inApp`: inside the signed-in app (links to pages there). */
export function guideHtml() {
  const toc = SECTIONS.map(([id, title, ic]) => `<a href="#${id}" data-guide="${id}">${icon(ic, 14)}${esc(title)}</a>`).join("");
  const body = SECTIONS.map(([id, title, ic, html]) =>
    `<section class="card guide" id="${id}" aria-labelledby="${id}-h"><h2 id="${id}-h">${icon(ic, 18)} ${esc(title)}</h2>${html}</section>`).join("");
  return `<div class="guidewrap"><nav class="guidetoc" aria-label="Guide contents">${toc}</nav><div class="guidebody">${body}</div></div>`;
}

/** In-page links (#start, #ask, …) scroll to their section without changing the app's route. */
export function mountGuide(root) {
  root.querySelectorAll("[data-guide], .guide a[href^='#']").forEach(a => {
    const id = (a.getAttribute("href") || "").slice(1);
    if (!SECTIONS.some(([s]) => s === id)) return;
    a.addEventListener("click", e => {
      e.preventDefault();
      const el = root.querySelector(`#${id}`);
      el?.scrollIntoView({behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start"});
      el?.querySelector("h2")?.setAttribute("tabindex", "-1"); el?.querySelector("h2")?.focus({preventScroll: true});
    });
  });
}
