// Teams: monthly spend against budget, settings of one team, and its API keys.
import {
  POLICIES, badge, bar, card, choice, confirmFirst, count, currentUser, el, field, fill, form, heading, load, notify, page, percent,
  policyName, reload, rupees, scrollBox, send, table, tick,
} from "./app.js";

const NEARLY_USED = 0.8;
const NEW_TEAM = { policy: "cheapest", budget_inr: 50, token_budget: null, blocked_topics: [], cache_enabled: true,
  cache_threshold: 0.9, cache_ttl_seconds: 3600 };
const SOURCES = { system: "part of the platform", demo: "demo traffic", eval_hook: "made by the test hook" };

page("teams", (view, [id]) => {
  if (id === "new") return showNewTeam(view);
  return id ? showTeam(view, Number(id)) : showList(view);
});

// ---------- the list ----------

async function showList(view) {
  const teams = await load("teams");
  const ours = teams.filter((team) => team.source !== "eval_hook");
  const fromTests = teams.filter((team) => team.source === "eval_hook");
  fill(view, heading("Teams", el("a", { class: "button main", href: "#/teams/new" }, "Create team")),
    card("Teams", scrollBox("Teams", teamTable(ours))),
    el("details", { class: "card" }, el("summary", {}, `Teams made by the test hook (${fromTests.length})`),
      scrollBox("Teams made by the test hook", teamTable(fromTests))));
}

function teamTable(teams) {
  return table("Spend is for this calendar month", [
    { title: "Team", cell: (team) => [el("a", { href: `#/teams/${team.id}` }, team.name),
      SOURCES[team.source] && el("small", {}, SOURCES[team.source])] },
    { title: "Spend and budget", cell: spendAndBudget },
    { title: "Policy", cell: (team) => policyName(team.policy) },
    { title: "Working keys", number: true, cell: (team) => count(team.keys.filter((key) => key.active).length) },
    { title: "Cache", cell: (team) => (team.cache_enabled ? "on" : "off") },
    { title: "Blocked topics", cell: (team) => team.blocked_topics.join(", ") || "none" },
  ], teams, "No teams yet.");
}

function spendAndBudget(team) {
  return [usedPart(team.spent_inr, team.budget_inr, rupees),
    team.token_budget !== null && usedPart(team.spent_tokens, team.token_budget, tokens)];
}

const tokens = (value) => `${count(value)} tokens`;

function usedPart(used, limit, write) {
  if (limit === null) return el("span", { class: "with-bar" }, `${write(used)}, no limit`);
  const share = limit ? used / limit : 1;                    // a budget of 0 allows nothing, so it counts as used up
  const kind = share >= 1 ? "bad" : share >= NEARLY_USED ? "warn" : "";
  return el("span", { class: "with-bar" }, `${write(used)} of ${write(limit)}`, bar(share, kind),
    kind && badge(share >= 1 ? "budget used up" : `${percent(used, limit)} used`, kind));
}

// ---------- create a team ----------

function showNewTeam(view) {
  const name = el("input", { name: "name", required: true, maxlength: "80", autocomplete: "off" });
  fill(view, el("a", { class: "back", href: "#/teams" }, "All teams"), heading("Create team"),
    el("section", { class: "card" }, form("Create team", [
      field("Team name", name), field("Requests per minute", rpmInput(60), "For the first API key."), ...settingFields(NEW_TEAM),
    ], async (values) => {
      const settings = { ...readSettings(values), name: values.get("name"), rpm: Number(values.get("rpm")) };
      const created = await send("POST", "teams", settings);
      fill(view, heading(`Team ${settings.name} is ready`), newKeyCard(created.api_key),
        el("a", { class: "button", href: `#/teams/${created.id}` }, "I saved the key, open the team"));
    })));
}

/** We store only a hash of a key. So this is the one moment when it can be shown. */
function newKeyCard(key) {
  const input = el("input", { readonly: true, value: key, "aria-label": "New API key" });
  return el("section", { class: "card new-key" }, el("h2", {}, "Copy this API key now"),
    el("p", {}, badge("Shown only once", "warn"), " We keep only a fingerprint (hash) of it. If you lose it, add a new key."),
    el("div", { class: "inline" }, input, el("button", { type: "button", class: "main", click: () => copy(input) }, "Copy key")));
}

async function copy(input) {
  input.select();
  try {
    await navigator.clipboard.writeText(input.value);
    notify("Key copied.");
  } catch {
    notify("Your browser did not allow copying. The key is selected: press Ctrl+C.");   // happens on http addresses
  }
}

// ---------- one team ----------

/** newKey is given only right after "Add key", so it can be shown that one time. */
async function showTeam(view, id, newKey) {
  const team = (await load("teams")).find((one) => one.id === id);
  if (!team) throw new Error("This team is not in the list. Teams made by the test hook are listed for two days.");
  const locked = ["system", "demo"].includes(team.source) && currentUser() !== "admin";
  fill(view,
    el("a", { class: "back", href: "#/teams" }, "All teams"),
    heading(team.name, SOURCES[team.source] && badge(SOURCES[team.source])),
    newKey && newKeyCard(newKey),
    locked && el("p", { class: "problem" }, "Only the admin can change the platform's own teams. Create a new team to try this."),
    card("This month", spendAndBudget(team),
      el("p", {}, el("a", { href: `#/traces?team_id=${team.id}` }, "See the traces of this team"))),
    el("fieldset", { class: "lock", disabled: locked },
      keysCard(team, (key) => showTeam(view, id, key)),
      card("Settings", form("Save settings", settingFields(team), async (values) => {
        await send("PUT", `teams/${team.id}`, readSettings(values));
        notify("Settings saved. The gateway uses them within seconds.");
        await reload();
      }))),
  );
  if (newKey) window.scrollTo(0, 0);
}

function keysCard(team, showNewKey) {
  return card("API keys",
    scrollBox("API keys", table("API keys", [
      { title: "Key starts with", cell: (key) => el("code", {}, `${key.prefix}…`) },
      { title: "State", cell: (key) => badge(key.active ? "Working" : "Switched off", key.active ? "good" : "bad") },
      { title: "Requests per minute", cell: rpmForm },
      { title: "", cell: (key) => switchButton(team, key) },
    ], team.keys)),
    form("Add key", [field("Requests per minute for a new key", rpmInput(60))], async (values) => {
      const added = await send("POST", `teams/${team.id}/keys`, { rpm: Number(values.get("rpm")) });
      await showNewKey(added.api_key);
    }));
}

const rpmInput = (value) => el("input", { name: "rpm", type: "number", min: "0", max: "100000", required: true, value });

function rpmForm(key) {
  const input = rpmInput(key.rpm);
  input.setAttribute("aria-label", `Requests per minute for ${key.prefix}`);
  const node = form("Save", [input], async (values) => {
    await send("PUT", `keys/${key.id}`, { rpm: Number(values.get("rpm")), active: key.active });
    notify("Limit saved.");
    await reload();
  });
  node.className = "inline";
  return node;
}

function switchButton(team, key) {
  const change = async () => {
    await send("PUT", `keys/${key.id}`, { rpm: key.rpm, active: !key.active });
    notify(key.active ? "Key switched off." : "Key works again.");
    await reload();
  };
  const ask = () => confirmFirst(`Switch off key ${key.prefix}…?`,
    el("p", {}, `Every app of ${team.name} that uses this key gets an error within seconds. You can switch it on again.`),
    "Switch off", change);
  return el("button", { type: "button", click: key.active ? ask : () => change().catch((error) => notify(error.message)) },
    key.active ? "Switch off" : "Switch on");
}

// ---------- the settings form, shared by "create" and "edit" ----------

function settingFields(team) {
  const number = (name, value, limits) => el("input", { name, type: "number", value, ...limits });
  return [
    field("Routing policy", choice("policy", POLICIES, team.policy), "How the gateway chooses a model when the caller asks for auto."),
    field("Monthly budget in ₹", number("budget_inr", team.budget_inr, { min: 0, max: 1000000, step: "any" }),
      "Empty means no limit. 0 allows nothing."),
    field("Monthly token budget", number("token_budget", team.token_budget, { min: 0 }), "Empty means no limit."),
    field("Blocked topics", el("textarea", { name: "blocked_topics", rows: "3" }, team.blocked_topics.join("\n")),
      "One topic per line. A question about a blocked topic is refused."),
    tick("cache_enabled", "Answer repeated questions from the cache", team.cache_enabled),
    field("Similarity needed for a cache hit",
      number("cache_threshold", Number(team.cache_threshold.toFixed(3)), { min: 0, max: 1, step: 0.01, required: true }),
      "0 to 1. Higher is stricter: fewer hits, fewer wrong answers."),
    field("Keep cached answers for (seconds)",
      number("cache_ttl_seconds", team.cache_ttl_seconds, { min: 1, max: 2592000, required: true }), "3600 is one hour."),
  ];
}

/** The server replaces all settings at once, so every field is always sent. */
function readSettings(values) {
  const numberOrNull = (name) => (values.get(name) === "" ? null : Number(values.get(name)));
  return {
    policy: values.get("policy"),
    budget_inr: numberOrNull("budget_inr"),
    token_budget: numberOrNull("token_budget"),
    blocked_topics: values.get("blocked_topics").split("\n").map((topic) => topic.trim()).filter(Boolean),
    cache_enabled: values.has("cache_enabled"),
    cache_threshold: Number(values.get("cache_threshold")),
    cache_ttl_seconds: Number(values.get("cache_ttl_seconds")),
  };
}
