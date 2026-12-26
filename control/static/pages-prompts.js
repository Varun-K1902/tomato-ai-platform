// Prompts: every version of every prompt, which one is live, comparing two, and making another one live.
import {
  badge, card, choice, confirmFirst, el, field, fill, form, heading, load, notify, page, reload, scrollBox, send, table, time,
} from "./app.js";

page("prompts", (view, [name]) => (name ? showPrompt(view, name) : showList(view)));

async function showList(view) {
  const prompts = await load("prompts");
  const name = el("input", { name: "name", required: true, pattern: "[A-Za-z0-9_\\-]+", maxlength: "80", autocomplete: "off" });
  fill(view, heading("Prompts"),
    card("Registered prompts", scrollBox("Prompts", table("Prompts", [
      { title: "Name", cell: (prompt) => [el("a", { href: `#/prompts/${encodeURIComponent(prompt.name)}` }, prompt.name),
        el("small", {}, prompt.description)] },
      { title: "Live version", cell: liveBadge },
      { title: "Live since", cell: (prompt) => time(prompt.live_since) },
      { title: "Versions", number: true, cell: (prompt) => prompt.versions.length },
    ], prompts))),
    el("details", { class: "card" }, el("summary", {}, "Add a new prompt"), form("Add prompt", [
      field("Name", name, "Letters, numbers, - and _. Callers use this name."), templateField(""),
    ], async (values) => {
      await send("POST", `prompts/${encodeURIComponent(values.get("name"))}/versions`, { template: values.get("template") });
      location.hash = `#/prompts/${encodeURIComponent(values.get("name"))}`;
    })));
}

const liveBadge = (prompt) => (prompt.live_version ? badge(`Version ${prompt.live_version}`, "good") : badge("Not live yet", "warn"));

function templateField(text) {
  return field("Prompt text", el("textarea", { name: "template", rows: "14", required: true, maxlength: "20000" }, text),
    "Write {{name}} where the caller's value goes in, for example {{message}}.");
}

// ---------- one prompt ----------

async function showPrompt(view, name) {
  const prompt = (await load("prompts")).find((one) => one.name === name);
  if (!prompt) throw new Error(`There is no prompt named ${name}.`);
  const newest = prompt.versions[0];                         // the server sends the newest first
  fill(view,
    el("a", { class: "back", href: "#/prompts" }, "All prompts"),
    heading(prompt.name, liveBadge(prompt)),
    el("p", { class: "quiet" }, prompt.description),
    prompt.live_version && el("p", { class: "quiet" }, `Version ${prompt.live_version} is live since ${time(prompt.live_since)}.`),
    card("Versions", el("p", { class: "quiet" }, "A saved version is never edited. Promote one to make it live, " +
      "or promote an older one to go back."),
      prompt.versions.map((version) => versionRow(prompt, version))),
    prompt.versions.length > 1 && compareCard(prompt),
    card("Add a version", form("Save as a new version", [templateField(newest.template)], async (values) => {
      if (values.get("template") === newest.template) throw new Error(`This text is the same as version ${newest.version}.`);
      const added = await send("POST", `prompts/${encodeURIComponent(name)}/versions`, { template: values.get("template") });
      notify(`Version ${added.version} saved. It is not live until you promote it.`);
      await reload();
    })));
}

function versionRow(prompt, version) {
  const isLive = version.version === prompt.live_version;
  return el("div", { class: "version" },
    el("details", {},
      el("summary", {}, `Version ${version.version}`, el("small", {}, `by ${version.created_by}, ${time(version.created_at)}`)),
      el("pre", {}, version.template)),
    isLive ? badge("Live", "good")
      : el("button", { type: "button", click: () => confirmPromotion(prompt, version.version) }, "Promote"));
}

// ---------- compare ----------

function compareCard(prompt) {
  const options = prompt.versions.map((version) => [version.version, `Version ${version.version}`]);
  const [newest, second] = prompt.versions.map((version) => version.version);
  const result = el("div");
  const draw = () => {
    const { left, right } = Object.fromEntries(new FormData(controls));
    fill(result, compare(findVersion(prompt, left), findVersion(prompt, right)));
  };
  const controls = el("form", { class: "filters", change: draw }, field("Left", choice("left", options, second)),
    field("Right", choice("right", options, newest)));
  draw();
  return card("Compare two versions", controls, result);
}

const findVersion = (prompt, number) => prompt.versions.find((version) => version.version === Number(number));

/** Side by side. A line that the other version does not have is marked, which is enough to spot a change in a prompt. */
function compare(left, right) {
  return el("div", { class: "two" }, markedText(left, right, "−"), markedText(right, left, "+"));
}

function markedText(version, other, sign) {
  const otherLines = new Set(other.template.split("\n"));
  return el("div", {}, el("h3", {}, `Version ${version.version}`), el("pre", {}, version.template.split("\n").map((line) =>
    (otherLines.has(line) ? `  ${line}\n` : el("mark", { class: sign === "+" ? "added" : "removed" }, `${sign} ${line}\n`)))));
}

// ---------- promote, also used by the evals page ----------

export function confirmPromotion(prompt, newVersion) {
  const live = findVersion(prompt, prompt.live_version);
  const explanation = el("div", {},
    el("p", {}, live
      ? `Now version ${live.version} answers every request that uses "${prompt.name}". After this, version ${newVersion} does.`
      : `"${prompt.name}" has no live version yet. After this, version ${newVersion} answers its requests.`),
    el("p", {}, "It takes effect within seconds, with no deploy. To go back, promote the old version again."),
    live && el("div", { class: "scroll" }, compare(live, findVersion(prompt, newVersion))));
  confirmFirst(`Make version ${newVersion} live?`, explanation, `Promote version ${newVersion}`, async () => {
    await send("POST", `prompts/${encodeURIComponent(prompt.name)}/promote`, { version: newVersion });
    notify(`Version ${newVersion} of ${prompt.name} is live.`);
    await reload();
  });
}
