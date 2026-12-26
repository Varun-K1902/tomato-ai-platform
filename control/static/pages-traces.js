// Traces: the list of requests, everything about one request, and all requests of one chat session.
import {
  badge, card, choice, count, el, facts, field, fill, form, heading, keepFresh, load, milliseconds, notify, page, policyName,
  queryText, rememberFilters, rupees, scrollBox, show, table, time, wait,
} from "./app.js";
import { teamPicker } from "./pages-dashboard.js";

const REFRESH_SECONDS = 5;
const TRIES_FOR_NEW_TRACE = 6;
const SHOW = [["", "All requests"], ["errors", "Errors (5xx)"], ["refused", "Refused (4xx)"], ["fallback", "Used a fallback"],
  ["cache", "Answered from cache"], ["pii", "Personal data hidden"], ["repaired", "JSON repaired"]];
const CACHE_WORDS = {
  hit: "Hit: the same question was asked before",
  semantic_hit: "Hit: a question with the same meaning was asked before",
  miss: "Miss: no earlier answer fits",
  bypass: "Not used for this request",
};

let listAddress = "#/traces";     // where "All traces" goes back to, with the filters the person had chosen

page("traces", (view, [id], filters) => {
  if (id) return showTrace(view, id);
  if (filters.session_id) return showSession(view, filters.session_id);
  return showList(view, filters);
});

// ---------- the list ----------

async function showList(view, filters) {
  const teams = await load("teams");
  const controls = el("form", { class: "filters", change: filtersChanged, submit: (event) => event.preventDefault() },
    field("Team", teamPicker(teams, filters.team_id)), field("Show", choice("show", SHOW, filters.show)));
  const idInput = el("input", { name: "id", required: true, placeholder: "X-Tomato-Trace-Id" });
  const finder = form("Open", [field("Find one by its ID", idInput)], (values) => {
    location.hash = `#/traces/${encodeURIComponent(values.get("id").trim())}`;
  });
  finder.className = "filters";
  const list = scrollBox("Traces");
  fill(view, heading("Traces", el("p", { class: "quiet" }, "The latest 100. New requests appear within a few seconds.")),
    el("div", { class: "filter-row" }, controls, finder), el("section", { class: "card" }, list));

  const chosenFilters = () => Object.fromEntries(new FormData(controls));

  function filtersChanged() {
    rememberFilters("traces", chosenFilters());
    refresh().catch((error) => notify(error.message));
  }

  async function refresh() {
    const chosen = chosenFilters();
    listAddress = `#/traces?${queryText(chosen)}`;
    const traces = await load("traces", chosen);
    if (queryText(chosen) !== queryText(chosenFilters())) return;    // the filters changed while we waited
    show(list, traces, (rows) => traceTable(rows, "No request matches these filters."));
  }

  await refresh();
  keepFresh(view, REFRESH_SECONDS, refresh);
}

function traceTable(traces, whenEmpty) {
  const result = table("Traces", [
    { title: "Time", cell: (trace) =>
      el("a", { href: `#/traces/${encodeURIComponent(trace.id)}`, class: "row-link" }, time(trace.created_at)) },
    { title: "Status", cell: statusBadge },
    { title: "Team", cell: (trace) => trace.team },
    { title: "Route", cell: (trace) => trace.route },
    { title: "Model", cell: (trace) => (trace.provider === "cache" ? `${trace.model} (from cache)` : trace.model ?? "none") },
    { title: "What happened", cell: (trace) => el("span", { class: "badges" }, eventBadges(trace)) },
    { title: "Tokens", number: true, cell: (trace) => count(trace.tokens) },
    { title: "Cost", number: true, cell: (trace) => rupees(trace.cost_inr) },
    { title: "Latency", number: true, cell: (trace) => milliseconds(trace.latency_ms) },
  ], traces, whenEmpty);
  result.classList.add("clickable");
  return result;
}

function statusBadge(trace) {
  const kind = trace.status >= 500 ? "bad" : trace.status >= 400 ? "warn" : "good";
  return badge(trace.error_code ? `${trace.status} ${trace.error_code.replaceAll("_", " ")}` : `${trace.status}`, kind);
}

function eventBadges(trace) {
  const pii = Object.keys(trace.pii_found).join(", ").toLowerCase();
  return [
    trace.fallback && badge("fallback"),
    trace.cache_status === "hit" && badge("cache hit"),
    trace.cache_status === "semantic_hit" && badge("similar question in cache"),
    pii && badge(`${pii} hidden`),
    trace.repaired && badge("JSON repaired"),
    trace.stream && badge("stream"),
    trace.ab_variant && badge(`A/B side ${trace.ab_variant}`),
    trace.prompt_name && badge(`${trace.prompt_name} v${trace.prompt_version}`),
  ];
}

// ---------- one chat session ----------

async function showSession(view, sessionId) {
  const traces = (await load("traces", { session_id: sessionId })).reverse();   // the server sends the newest first
  const total = (name) => traces.reduce((sum, trace) => sum + trace[name], 0);
  fill(view, backLink(), heading("Session"), card(sessionId,
    facts([["Requests", count(traces.length)], ["Total cost", rupees(total("cost_inr"))], ["Total tokens", count(total("tokens"))],
      ["Time spent answering", milliseconds(total("latency_ms"))]]),
    el("p", { class: "quiet" }, "In the order they happened."),
    scrollBox("Requests of this session", traceTable(traces, "No request has this session ID."))));
}

const backLink = () => el("a", { class: "back", href: listAddress }, "All traces");

// ---------- one request ----------

async function showTrace(view, id) {
  fill(view, el("p", { class: "quiet" }, "Looking for this trace. New ones appear within a few seconds."));
  const trace = await loadNewTrace(id);
  fill(view,
    backLink(),
    heading("Trace", statusBadge(trace), el("span", { class: "badges" }, eventBadges(trace))),
    el("p", { class: "quiet" }, el("code", {}, trace.id), ` · ${time(trace.created_at)} · `,
      el("a", { href: `#/teams/${trace.team_id}` }, trace.team)),
    el("div", { class: "two" }, card("Summary", facts(summaryFacts(trace))), card("Where the time went", ...timeSplit(trace))),
    card("What the gateway tried", attemptList(trace)),
    el("div", { class: "two" },
      card("Request", el("p", { class: "quiet" }, "Personal data was replaced before this was saved."),
        requestText(trace.request_text)),
      card("Response", trace.response_text
        ? el("pre", {}, readableJson(trace.response_text))
        : el("p", { class: "quiet" }, "No text was returned."))));
}

/** Traces are saved in the background, so one that was just made may need a moment to arrive. */
async function loadNewTrace(id) {
  for (let tries = 1; ; tries += 1) {
    try {
      return await load(`traces/${encodeURIComponent(id)}`);
    } catch (error) {
      if (error.status !== 404 || tries === TRIES_FOR_NEW_TRACE) throw error;
      await wait(1);
    }
  }
}

function summaryFacts(trace) {
  const pii = Object.entries(trace.pii_found).map(([kind, number]) => `${number} × ${kind.toLowerCase()}`).join(", ");
  const tokens = `${count(trace.prompt_tokens)} in + ${count(trace.completion_tokens)} out`;
  return [
    ["Route", trace.route],
    ["Policy", policyName(trace.policy)],
    ["Provider", trace.provider ?? "none"],
    ["Model", trace.model ?? "none"],
    ["Tokens", trace.usage_estimated ? `${tokens} (estimated)` : tokens],
    ["Cost", rupees(trace.cost_inr)],
    ["Cache", CACHE_WORDS[trace.cache_status]],
    trace.cache_similarity != null && ["Similarity", trace.cache_similarity.toFixed(3)],
    ["Personal data", pii || "none found"],
    ["Prompt", trace.prompt_name
      ? el("a", { href: `#/prompts/${encodeURIComponent(trace.prompt_name)}` },
        `${trace.prompt_name}, version ${trace.prompt_version}`)
      : "not from the registry"],
    trace.ab_variant && ["A/B test", `side ${trace.ab_variant}`],
    trace.chaos && ["Chaos header", el("code", {}, trace.chaos)],
    trace.session_id && ["Session",
      el("a", { href: `#/traces?${queryText({ session_id: trace.session_id })}` }, `All requests of ${trace.session_id}`)],
  ].filter(Boolean);
}

function timeSplit(trace) {
  const provider = el("span", { class: "blue" });
  const ours = el("span", { class: "teal" });
  provider.style.flexGrow = trace.provider_ms;               // the two parts share the width in proportion to their time
  ours.style.flexGrow = trace.overhead_ms;
  return [
    el("div", { class: "split", "aria-hidden": "true" }, trace.provider_ms > 0 && provider, ours),
    el("p", { class: "legend columns" }, el("span", { class: "blue" }, `Provider: ${milliseconds(trace.provider_ms)}`),
      el("span", { class: "teal" }, `Our overhead: ${milliseconds(trace.overhead_ms)}`)),
    facts([
      ["Total", milliseconds(trace.latency_ms)],
      trace.first_token_ms != null && ["First word sent after", milliseconds(trace.first_token_ms)],
    ].filter(Boolean)),
    el("p", { class: "quiet" }, "Provider time includes failed tries and the short waits between them. " +
      "Our overhead is everything else: key check, limits, personal data, cache and routing."),
  ];
}

function attemptList(trace) {
  if (!trace.attempts.length) {
    return el("p", { class: "quiet" }, trace.provider === "cache"
      ? "No model was called. The answer came from the cache."
      : "No model was called. The gateway refused the request before that step.");
  }
  return el("ol", { class: "timeline" }, trace.attempts.map((attempt) => {
    const [words, kind] = attemptResult(attempt);
    const purpose = attempt.purpose === "check"
      ? "a small yes/no question for the cache or the blocked topics" : "the answer itself";
    return el("li", {}, el("strong", {}, attempt.provider), ` ${attempt.model} `, badge(words, kind),
      el("small", {}, `${milliseconds(attempt.ms)} · ${purpose}`));
  }));
}

function attemptResult({ result }) {
  if (result === "ok") return ["Answered", "good"];
  if (result.startsWith("skipped")) return [`Not called: ${result.replace("skipped, ", "")}`, "plain"];
  return [`Failed: ${result}`, "bad"];
}

/** The request is saved as a JSON list of messages. A very long one is cut off, and then it is shown as plain text. */
function requestText(text) {
  let messages;
  try {
    messages = JSON.parse(text);
  } catch {
    return el("pre", {}, text || "The request could not be read.");
  }
  const content = (message) => (typeof message.content === "string"
    ? message.content : JSON.stringify(message.content ?? message.tool_calls, null, 2));
  return el("div", {}, messages.map((message) =>
    el("div", { class: "message" }, el("strong", {}, message.role), el("pre", {}, content(message)))));
}

function readableJson(text) {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;     // a normal sentence
  }
}
