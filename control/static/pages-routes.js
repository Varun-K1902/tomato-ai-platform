// Routes: a route is a name that apps send as "model". Here people choose what stands behind that name.
import {
  POLICIES, badge, card, choice, count, el, field, fill, form, heading, load, milliseconds, notify, page, percent, policyName, reload,
  rupees, scrollBox, send, table, time,
} from "./app.js";

page("routes", (view, [name]) => (name ? showRoute(view, name) : showList(view)));

async function showList(view) {
  const [routes, shadow] = await Promise.all([load("routes"), load("shadow")]);
  fill(view, heading("Routes"),
    card("Routes", el("p", { class: "quiet" }, "Apps send the route name as the model. The models behind it can change " +
      "without touching any app."),
      scrollBox("Routes", table("Routes", [
        { title: "Route", cell: (route) => el("a", { href: `#/routes/${encodeURIComponent(route.name)}` }, route.name) },
        { title: "Policy", cell: (route) => policyName(route.policy) },
        { title: "A/B test", cell: describeAbTest }, { title: "Shadow test", cell: describeShadow },
      ], routes))),
    el("details", { class: "card" }, el("summary", {}, "Create a route"), form("Create route", [
      field("Name", el("input", { name: "name", required: true, pattern: "[A-Za-z0-9_.\\-]+", maxlength: "80", autocomplete: "off" }),
        "Letters, numbers, - and _. Apps send this name as the model."),
      field("Policy", choice("policy", POLICIES, "cheapest")),
    ], async (values) => {
      const name = values.get("name");
      if (routes.some((route) => route.name === name)) throw new Error(`There is already a route named ${name}.`);
      await send("PUT", `routes/${encodeURIComponent(name)}`, { policy: values.get("policy") });
      location.hash = `#/routes/${encodeURIComponent(name)}`;
    })),
    shadowCard(shadow));
}

function describeAbTest(route) {
  return route.ab_model_b ? `${route.ab_model_a} against ${route.ab_model_b}, ${route.ab_percent_b}% to B` : "off";
}

function describeShadow(route) {
  return route.shadow_model && route.shadow_percent ? `${route.shadow_model}, ${route.shadow_percent}% of requests` : "off";
}

async function showRoute(view, name) {
  const [routes, models, results, shadow] = await Promise.all([load("routes"), load("models"),
    load(`routes/${encodeURIComponent(name)}/ab`), load("shadow")]);
  const route = routes.find((one) => one.name === name);
  if (!route) throw new Error(`There is no route named ${name}.`);
  const onlyThisRoute = (rows) => rows.filter((row) => row.route === name);
  fill(view, el("a", { class: "back", href: "#/routes" }, "All routes"), heading(name),
    route.locked && el("p", { class: "problem" }, "Only the admin can change the platform's own routes, because others use them. " +
      "Create a new route to try an A/B or shadow test."),
    el("fieldset", { class: "lock", disabled: route.locked }, card("Settings", routeForm(route, models))),
    card("A/B results",
      el("p", { class: "quiet" }, "Every request of this route that was part of an A/B test, including earlier tests."),
      scrollBox("A/B results", abTable(results))),
    shadowCard({ summary: onlyThisRoute(shadow.summary), recent: onlyThisRoute(shadow.recent) }));
}

function routeForm(route, models) {
  const usable = models.filter((model) => model.available).map((model) => [model.name, model.name]);
  /** A model that is set but not available now stays in the list, so saving another field never changes it silently. */
  const modelChoice = (name) => {
    const current = route[name];
    const isMissing = current && !usable.some(([model]) => model === current);
    return choice(name, [["", "None"], ...usable, ...(isMissing ? [[current, `${current} (not available now)`]] : [])], current);
  };
  const percentInput = (name) => el("input", { name, type: "number", min: 0, max: 100, required: true, value: route[name] });
  return form("Save route", [
    field("Policy", choice("policy", POLICIES, route.policy),
      "Decides the order of models when no A/B test runs, and the order of fallbacks."),
    el("fieldset", { class: "group" }, el("legend", {}, "A/B test: real users get A or B"),
      field("Model A", modelChoice("ab_model_a")), field("Model B", modelChoice("ab_model_b")),
      field("Percent of users on B", percentInput("ab_percent_b"), "The same user or session always gets the same side.")),
    el("fieldset", { class: "group" }, el("legend", {}, "Shadow test: users never see this answer"),
      field("Shadow model", modelChoice("shadow_model")),
      field("Percent of requests copied to it", percentInput("shadow_percent"), "A copy costs money too.")),
  ], async (values) => {
    await send("PUT", `routes/${encodeURIComponent(route.name)}`, {
      policy: values.get("policy"), ab_model_a: values.get("ab_model_a") || null, ab_model_b: values.get("ab_model_b") || null,
      ab_percent_b: Number(values.get("ab_percent_b")), shadow_model: values.get("shadow_model") || null,
      shadow_percent: Number(values.get("shadow_percent")),
    });
    notify("Route saved. The gateway uses it within seconds.");
    await reload();
  });
}

function abTable(results) {
  const votes = (side) => side.thumbs_up + side.thumbs_down;
  return table("A/B results", [
    { title: "Side", cell: (side) => el("strong", {}, side.variant) },
    { title: "Model", cell: (side) => side.model ?? "none" },
    { title: "Requests", number: true, cell: (side) => count(side.requests) },
    { title: "p50", number: true, cell: (side) => milliseconds(side.p50_ms) },
    { title: "p95", number: true, cell: (side) => milliseconds(side.p95_ms) },
    { title: "Cost per request", number: true, cell: (side) => rupees(side.average_cost_inr) },
    { title: "Errors", number: true, cell: (side) => percent(side.errors, side.requests) },
    { title: "Thumbs up", number: true, cell: (side) => `${percent(side.thumbs_up, votes(side))} of ${count(votes(side))} votes` },
  ], results, "No A/B results yet. Choose two models above and send requests to this route.");
}

// ---------- shadow report ----------

function shadowCard({ summary, recent }) {
  return card("Shadow comparison", el("p", { class: "quiet" }, "The candidate gets a copy of real requests in the background. " +
    "A judge model then says whether both answers mean the same."),
    scrollBox("Shadow summary", table("Shadow summary", [
      { title: "Route", cell: (row) => row.route },
      { title: "Live model", cell: (row) => row.primary_model },
      { title: "Candidate", cell: (row) => row.candidate_model },
      { title: "Compared", number: true, cell: (row) => count(row.compared) },
      { title: "Same meaning", number: true, cell: (row) => percent(row.agreed, row.judged) },
      { title: "p50 live → candidate", number: true,
        cell: (row) => `${milliseconds(row.primary_p50_ms)} → ${milliseconds(row.candidate_p50_ms)}` },
      { title: "Cost live → candidate", number: true,
        cell: (row) => `${rupees(row.primary_cost_inr)} → ${rupees(row.candidate_cost_inr)}` },
      { title: "Failed", number: true, cell: (row) => count(row.errors) },
    ], summary, "No shadow results yet. Choose a shadow model on a route and send requests to it.")),
    recent.length > 0 && el("h3", { class: "later" }, "Latest answers"), recent.map(shadowAnswer));
}

function shadowVerdict(row) {
  if (row.error) return badge("Failed", "bad");
  if (row.agree === null) return badge("Not judged");
  return row.agree ? badge("Same meaning", "good") : badge("Different", "warn");
}

function shadowAnswer(row) {
  return el("details", {}, el("summary", {}, shadowVerdict(row), `${row.route}, ${time(row.created_at)}`),
    el("div", { class: "two" },
      el("div", {}, el("h3", {}, `Live: ${row.primary_model}`), el("pre", {}, row.primary_text)),
      el("div", {}, el("h3", {}, `Candidate: ${row.candidate_model}`), el("pre", {}, row.error ?? row.candidate_text))),
    el("a", { href: `#/traces/${encodeURIComponent(row.trace_id)}` }, "Open the trace"));
}
