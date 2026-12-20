// F32: everything reachable from the chat. A few plain commands ("open the knowledge base", "switch to Stays",
// "run Routes by destination country", "list my tools", "what can I do?") are recognised here, with no model call,
// before a question goes to the planner. Anything that isn't exactly one of these is a data question and is asked as
// usual: a command never guesses. Pure functions only (no DOM), so tests/commands.test.mjs can run them in Node.

// Extra names people use for each page (the nav label and key always count).
export const PAGE_WORDS = {
  home: ["overview", "home", "dashboard", "start"],
  ask: ["ask", "chat", "questions"],
  convs: ["conversations", "history", "chats", "past conversations"],
  data: ["sources", "data", "tables", "schema", "columns"],
  search: ["search"],
  analytics: ["analytics", "usage", "charts"],
  quality: ["quality", "self test", "self-test", "corrections", "glossary", "accuracy"],
  tools: ["tools", "saved tools", "saved questions", "suggested tools"],
  datasets: ["datasets", "merge", "ml", "machine learning", "dataset builder"],
  knowledge: ["connections", "knowledge base", "knowledge", "links", "graph", "notes", "place facts", "source map", "map", "graph map",
              "the map", "connections graph", "connection graph", "how my sources connect", "how sources connect"],
  policies: ["policies", "policy", "company policies", "policy documents"],
  team: ["members", "team", "people", "invites", "row rules"],
  activity: ["activity", "audit", "audit log", "log"],
  org: ["organization", "organisation", "org", "alliance", "alliances", "partners", "sharing agreements"],
  models: ["models", "sie", "superlinked", "costs", "credits"],
  ai: ["claude", "cursor", "claude & cursor", "claude and cursor", "mcp", "tokens", "personal token"],
  approvals: ["approvals", "approval inbox", "inbox", "pending approvals", "requests to approve"],
  results: ["results", "findings", "demo results", "test results", "evidence"],
  guide: ["guide", "help page", "user guide", "docs", "documentation"],
};

const norm = s => String(s || "").toLowerCase().replace(/[“”"'’?!.]/g, "").replace(/\s+/g, " ").trim();
const strip = s => norm(s).replace(/^(the|my|our|all|all the|all my)\s+/, "").replace(/\s+(page|tab|screen|view)$/, "").trim();

const GO = /^(?:please\s+)?(?:open|go to|goto|take me to|navigate to|show me|show|view|jump to|bring up)\s+(.+)$/;
const SWITCH = /^(?:please\s+)?(?:switch|change|move)\s+(?:to\s+)?(?:the\s+)?(?:source\s+)?(.+?)(?:\s+source)?$|^(?:use|select|pick)\s+(?:the\s+)?(?:source\s+)?(.+?)(?:\s+source)?$/;
const RUN = /^(?:please\s+)?(?:run|rerun|execute)\s+(?:the\s+)?(?:saved\s+)?(?:tool\s+)?(.+?)(?:\s+tool)?$/;
const LIST = /^(?:list|show|what are|which are|what)\s+(?:me\s+)?(?:all\s+)?(?:of\s+)?(?:the\s+|my\s+|our\s+)?(sources|saved tools|tools|datasets|pages|conversations)(?:\s+(?:do i have|are there|can i (?:use|ask|open)|here|in this workspace))?$/;
const HELP = /^(?:help|commands|menu|what can (?:i|you) do(?: here)?|what can i ask|how do i use (?:this|linkiq)|show me everything|everything)$/;
const EVERY = /^(?:ask|search)\s+(?:every|all)\s+sources?(?:\s+(on|off))?$|^(?:turn|switch)\s+(on|off)\s+ask(?:ing)?\s+every\s+source$/;
// A policy question names the policies itself, so it never takes a data question: "policy: …", "what does the policy say about …".
const POLICY = /^(?:polic(?:y|ies)\s*[:\-–]\s*|what (?:does|do) (?:the |our |my )?(?:company |traveller |travel )?polic(?:y|ies) say (?:about|on) |(?:according to|under) (?:the |our )?polic(?:y|ies),?\s+|ask (?:the )?polic(?:y|ies)\s*[:\-–]?\s*)(.+)$/i;
const SUMMARY = /^(?:please\s+)?(?:summari[sz]e|sum up|recap)(?:\s+(?:this|the|our|my))?(?:\s+(?:conversation|chat|thread|so far))?(?:\s+so far)?$|^what have (?:we|i) (?:asked|found)(?: so far)?$/;
const NEW = /^(?:new|start a new|start new|fresh)\s+(?:conversation|chat|thread)$/;

/** The page a name refers to, or null. */
export function pageFor(name, pages) {
  const n = strip(name);
  if (!n) return null;
  for (const [key, label] of pages) if (n === norm(label) || n === key) return key;
  for (const [key, words] of Object.entries(PAGE_WORDS)) if (pages.some(([k]) => k === key) && words.includes(n)) return key;
  return null;
}

const byLabel = (list, name, field = "label") => {
  const n = strip(name);
  return list.filter(x => norm(x[field]) === n || norm(x[field]).replace(/\s*\(.*\)$/, "") === n);
};

/**
 * What a chat message asks LinkIQ to do, or null for a data question.
 * ctx: {pages: [[key, label]], sources: [{id, label}], tools: [{slug, name}]|null, tables: [names]}
 * A word that names a table or column of the current source is data, never a page ("show people" on a people table).
 * Returns {do: "go"|"source"|"run"|"list"|"help"|"every"|"new"|"policy"|"summary", ...}.
 */
export function parseCommand(text, ctx) {
  const pm = String(text || "").trim().match(POLICY);
  if (pm && pm[1].trim().length > 2) return {do: "policy", question: pm[1].trim()};
  const q = norm(text);
  if (!q || q.length > 80) return null;
  const data = new Set((ctx.tables || []).flatMap(t => { const n = norm(String(t).split(".").pop().replace(/_/g, " ")); return [n, n.replace(/s$/, "")]; }));
  const isData = name => { const n = strip(name); return data.has(n) || data.has(n.replace(/s$/, "")); };
  if (HELP.test(q)) return {do: "help"};
  if (NEW.test(q)) return {do: "new"};
  if (SUMMARY.test(q)) return {do: "summary"};
  let m = q.match(EVERY);
  if (m) return {do: "every", on: (m[1] || m[2] || "on") === "on"};
  m = q.match(LIST);
  if (m) return {do: "list", what: m[1] === "saved tools" ? "tools" : m[1]};
  m = q.match(RUN);
  if (m && ctx.tools) {
    const hits = byLabel(ctx.tools, m[1], "name");
    if (hits.length === 1) return {do: "run", slug: hits[0].slug, name: hits[0].name};
  }
  m = q.match(SWITCH);
  if (m) {
    const hits = byLabel(ctx.sources, m[1] || m[2]);
    if (hits.length === 1) return {do: "source", id: hits[0].id, label: hits[0].label};
  }
  m = q.match(GO);
  if (m && !isData(m[1])) {
    const page = pageFor(m[1], ctx.pages);
    if (page) return {do: "go", view: page};
    const hits = byLabel(ctx.sources, m[1]);
    if (hits.length === 1) return {do: "source", id: hits[0].id, label: hits[0].label, view: "data"};
  }
  const bare = isData(q) ? null : pageFor(q, ctx.pages);  // just a page's name, e.g. "knowledge base"
  if (bare && q.split(" ").length <= 3 && bare !== "ask" && bare !== "search") return {do: "go", view: bare};
  return null;
}
