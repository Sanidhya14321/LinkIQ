// F32: chat commands. Run: node --test tests/commands.test.mjs (also run by tests/test_commands.py).
import { test } from "node:test";
import assert from "node:assert/strict";
import { parseCommand, pageFor } from "../web/commands.js";

const pages = [["home", "Overview"], ["ask", "Ask"], ["convs", "Conversations"], ["data", "Sources"], ["search", "Search"],
  ["analytics", "Analytics"], ["quality", "Quality"], ["tools", "Tools"], ["datasets", "Datasets"], ["knowledge", "Knowledge base"], ["policies", "Policies"],
  ["team", "Members"], ["activity", "Activity"], ["org", "Organization"], ["approvals", "Approvals"], ["models", "Models"], ["ai", "Claude & Cursor"],
  ["results", "Results"], ["guide", "Guide"]];
const sources = [{id: "flights", label: "Flights"}, {id: "stays", label: "Stays"}, {id: "weather", label: "Weather"},
  {id: "support", label: "Support desk"}];
const tools = [{slug: "routes_by_destination_country", name: "Routes by destination country"}];
const ctx = {pages, sources, tools, tables: ["public.listings", "public.reviews", "public.people", "public.notes"]};
const p = q => parseCommand(q, ctx);

test("every page opens from the chat by its name or a common word", () => {
  for (const [key, label] of pages) assert.equal(p(`open ${label}`)?.view, key, label);
  assert.deepEqual(p("open the knowledge base"), {do: "go", view: "knowledge"});
  assert.deepEqual(p("show me the results page"), {do: "go", view: "results"});
  assert.deepEqual(p("go to mcp"), {do: "go", view: "ai"});
  assert.deepEqual(p("take me to alliances"), {do: "go", view: "org"});
  assert.deepEqual(p("Knowledge base"), {do: "go", view: "knowledge"});
  assert.equal(pageFor("the saved tools page", pages), "tools");
});

test("sources, tools, lists, help and modes", () => {
  assert.deepEqual(p("switch to Stays"), {do: "source", id: "stays", label: "Stays"});
  assert.deepEqual(p("use the support desk"), {do: "source", id: "support", label: "Support desk"});
  assert.deepEqual(p("open weather"), {do: "source", id: "weather", label: "Weather", view: "data"});
  assert.deepEqual(p("run Routes by destination country"), {do: "run", slug: "routes_by_destination_country", name: "Routes by destination country"});
  assert.deepEqual(p("list my saved tools"), {do: "list", what: "tools"});
  assert.deepEqual(p("what sources do I have?"), {do: "list", what: "sources"});
  assert.deepEqual(p("What can I do?"), {do: "help"});
  assert.deepEqual(p("ask every source"), {do: "every", on: true});
  assert.deepEqual(p("ask every source off"), {do: "every", on: false});
  assert.deepEqual(p("new conversation"), {do: "new"});
});

test("data questions are never taken as commands", () => {
  for (const q of ["average price by city", "show host names", "show me guest emails", "how many routes in Portugal",
    "show listings", "show people", "notes", "show reviews in Porto", "open tickets in Lisbon", "run count by city",
    "switch price to usd", "list all runways", "what are the top 5 airlines", "search for quiet flats", "ask about Porto",
    "delete all listings in Porto", "show me the tables of revenue by year and also something much longer than a command"])
    assert.equal(p(q), null, q);
});

test("policy questions and the source map come to the chat; data questions about policies stay data", () => {
  assert.deepEqual(p("policy: when can I cancel a flexible stay?"), {do: "policy", question: "when can I cancel a flexible stay?"});
  assert.deepEqual(p("What does the policy say about delayed flights?"), {do: "policy", question: "delayed flights?"});
  assert.equal(p("show the source map")?.view, "knowledge");
  assert.equal(p("show me the graph map")?.view, "knowledge");
  assert.equal(p("how many policies were sold in 2023"), null);
  assert.equal(p("average policy premium by region"), null);
});

test("summing up a conversation is a command", () => {
  for (const q of ["summarize this conversation", "recap", "sum up so far", "what have we found so far"]) assert.deepEqual(p(q), {do: "summary"}, q);
  assert.equal(p("summarize revenue by region"), null);
});
