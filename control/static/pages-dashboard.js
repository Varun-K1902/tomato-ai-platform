// Dashboard: how much traffic, how fast, how expensive, how healthy. One call to /overview feeds almost everything.
import {
  badge, bar, card, choice, count, el, field, fill, heading, keepFresh, load, milliseconds, notify, page, percent, queryText,
  rememberFilters, rupees, scrollBox, show, table, time,
} from "./app.js";
import { chart } from "./pages-charts.js";

const REFRESH_SECONDS = 10;
const RANGES = [[1, "1h", "Last hour"], [24, "24h", "Last 24 hours"], [168, "7d", "Last 7 days"], [720, "30d", "Last 30 days"]];
const FIRST_BUCKET = Date.parse("2026-01-01T00:00+05:30");   // the same starting point as OVER_TIME in control/queries.py
const BREAKERS = {
  closed: ["Closed", "good", "Working. Requests go through."],
  open: ["Open", "bad", "Failing. Requests skip it until a test succeeds."],
  half_open: ["Half open", "warn", "Recovering. One test request at a time."],
};

page("dashboard", async (view, _, filters) => {
  const teams = await load("teams");
  const controls = el("form", { class: "filters", change: filtersChanged },
    rangePicker(filters.hours ?? "24"), field("Team", teamPicker(teams, filters.team_id)));
  const updated = el("p", { class: "quiet" });
  const tiles = el("div", { class: "tiles" });
  const latency = chart({ title: "Latency over time", kind: "lines", format: milliseconds, series: [
    { key: "p95_ms", name: "p95", color: "blue" }, { key: "p50_ms", name: "p50", color: "teal" }] });
  const requests = chart({ title: "Requests over time", kind: "columns", format: count, series: [
    { key: "fine", name: "without error", color: "grey" }, { key: "errors", name: "errors (5xx)", color: "red" }] });
  const teamTable = scrollBox("Spend by team");
  const modelTable = scrollBox("Models");
  const providers = el("div", { class: "providers" });
  const chaosTable = scrollBox("Breakers of failure tests");

  fill(view, heading("Dashboard", updated), controls, tiles,
    el("div", { class: "two" }, el("section", { class: "card" }, latency.figure), el("section", { class: "card" }, requests.figure)),
    card("Providers", el("p", { class: "quiet" }, "A circuit breaker stops us from calling a provider that keeps failing."),
      providers, el("details", {}, el("summary", {}, "Breakers of failure tests"),
        el("p", { class: "quiet" }, "A request with the X-Tomato-Chaos header uses its own breaker, so a test by one team never " +
          "switches a provider off for the others."), chaosTable)),
    card("Spend by team", el("p", { class: "quiet" }, "All teams in this time range, highest spend first (at most 25)."), teamTable),
    card("Models", modelTable));

  const chosenFilters = () => Object.fromEntries(new FormData(controls));

  function filtersChanged() {
    rememberFilters("dashboard", chosenFilters());
    refresh().catch((error) => notify(error.message));
  }

  async function refresh() {
    const chosen = chosenFilters();
    const [overview, health] = await Promise.all([load("overview", chosen), loadProviders()]);
    if (queryText(chosen) !== queryText(chosenFilters())) return;    // the filters changed while we waited
    const points = withEmptyPeriods(overview.over_time, chosen.hours, overview.bucket_seconds);
    show(tiles, overview.totals, drawTiles);
    latency.update(points, overview.bucket_seconds);
    requests.update(points, overview.bucket_seconds);
    show(teamTable, overview.teams, drawTeams);
    show(modelTable, overview.models, drawModels);
    show(providers, health, drawProviders);
    show(chaosTable, health.chaos_tests ?? [], (tests) => drawChaosTests(tests, teams));
    updated.textContent = `Updated ${time(Date.now())}. Refreshes every ${REFRESH_SECONDS} seconds.`;
  }

  await refresh();
  keepFresh(view, REFRESH_SECONDS, refresh);
});

/** Without the gateway there is no provider list, but the rest of the dashboard still works. */
async function loadProviders() {
  try {
    return await load("providers");
  } catch (error) {
    return { error: error.message };
  }
}

function rangePicker(chosen) {
  return el("fieldset", { class: "segments" }, el("legend", {}, "Time range"), RANGES.map(([hours, short, long]) =>
    el("label", { title: long }, el("input", { type: "radio", name: "hours", value: hours, checked: String(hours) === chosen,
      "aria-label": long }), el("span", {}, short))));
}

/** Teams made by the test hook are listed apart, because a test run can create hundreds. */
export function teamPicker(teams, chosen) {
  const options = (list) => list.map((team) => el("option", { value: team.id, selected: String(team.id) === chosen }, team.name));
  const picker = choice("team_id", [["", "All teams"]], chosen);
  const fromTests = teams.filter((team) => team.source === "eval_hook");
  picker.append(...options(teams.filter((team) => team.source !== "eval_hook")));
  if (fromTests.length) picker.append(el("optgroup", { label: "Made by the test hook" }, options(fromTests)));
  return picker;
}

/** The server leaves out periods without requests. Put them back, so a quiet night looks like a quiet night. */
function withEmptyPeriods(rows, hours, bucketSeconds) {
  const step = bucketSeconds * 1000;
  const known = new Map(rows.map((row) => [Date.parse(row.bucket), row]));
  const rangeStart = Date.now() - hours * 3600 * 1000;
  const start = FIRST_BUCKET + Math.floor((rangeStart - FIRST_BUCKET) / step) * step;
  const end = Math.max(Date.now(), ...known.keys());         // a computer clock that is behind must not hide new data
  const points = [];
  for (let periodStart = start; periodStart <= end; periodStart += step) {
    const row = known.get(periodStart) ?? { requests: 0, errors: 0, p50_ms: null, p95_ms: null };
    points.push({ ...row, time: periodStart, fine: row.requests - row.errors });
  }
  return points;
}

function drawTiles(totals) {
  const tile = (name, value, note) => el("div", { class: "tile" }, el("p", {}, name), el("strong", {}, value), el("small", {}, note));
  return [
    tile("Requests", count(totals.requests), `${count(totals.refused)} refused (limits and rules)`),
    tile("Spend", rupees(totals.cost_inr), `${count(totals.tokens)} tokens`),
    tile("p50 latency", milliseconds(totals.p50_ms), "half of the requests are faster"),
    tile("p95 latency", milliseconds(totals.p95_ms), "95 of 100 requests are faster"),
    tile("Error rate", percent(totals.errors, totals.requests), `${count(totals.errors)} errors (5xx)`),
    tile("Cache hit rate", percent(totals.cache_hits, totals.cache_lookups),
      `${count(totals.cache_hits)} of ${count(totals.cache_lookups)} lookups`),
    tile("Fallbacks", count(totals.fallbacks), `${percent(totals.fallbacks, totals.requests)} of requests`),
    tile("Our overhead p95", milliseconds(totals.overhead_p95_ms), "time spent outside the provider"),
  ];
}

function drawTeams(teams) {
  const highest = Math.max(...teams.map((team) => team.cost_inr));
  return table("Spend by team", [
    { title: "Team", cell: (team) => el("a", { href: `#/teams/${team.team_id}` }, team.name) },
    { title: "Spend", cell: (team) => el("span", { class: "with-bar" }, rupees(team.cost_inr),
      bar(highest && team.cost_inr / highest)) },
    { title: "Requests", number: true, cell: (team) => count(team.requests) },
    { title: "Tokens", number: true, cell: (team) => count(team.tokens) },
    { title: "p50", number: true, cell: (team) => milliseconds(team.p50_ms) },
    { title: "p95", number: true, cell: (team) => milliseconds(team.p95_ms) },
    { title: "Errors", number: true, cell: (team) => percent(team.errors, team.requests) },
    { title: "Cache hits", number: true, cell: (team) => percent(team.cache_hits, team.cache_lookups) },
  ], teams, "No requests in this time range.");
}

function drawModels(models) {
  return table("Models", [
    { title: "Model", cell: (model) => model.model },
    { title: "Provider", cell: (model) => model.provider },
    { title: "Requests", number: true, cell: (model) => count(model.requests) },
    { title: "p50", number: true, cell: (model) => milliseconds(model.p50_ms) },
    { title: "p95", number: true, cell: (model) => milliseconds(model.p95_ms) },
    { title: "Spend", number: true, cell: (model) => rupees(model.cost_inr) },
  ], models, "No model answered in this time range.");
}

function drawProviders(health) {
  if (health.error) return el("p", { class: "problem" }, health.error);
  return health.providers.map((provider) => {
    const [name, kind, meaning] = BREAKERS[provider.breaker];
    return el("div", { class: "provider" }, el("strong", {}, provider.name), badge(name, kind), el("p", {}, meaning),
      el("small", {}, `Recent calls: ${count(provider.ok)} fine, ${count(provider.failed)} failed`));
  });
}

function drawChaosTests(tests, teams) {
  const teamName = (id) => teams.find((team) => team.id === id)?.name ?? `team ${id}`;
  return table("Breakers of failure tests", [
    { title: "Team", cell: (test) => teamName(test.team_id) },
    { title: "Provider", cell: (test) => test.provider },
    { title: "Breaker", cell: (test) => badge(BREAKERS[test.breaker][0], BREAKERS[test.breaker][1]) },
  ], tests, "No failure tests recently.");
}
