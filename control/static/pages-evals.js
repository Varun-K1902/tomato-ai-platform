// Evals: run two prompt versions on several models with the same questions, compare, and promote the winner.
import {
  badge, card, count, choice, el, field, fill, form, heading, keepFresh, load, milliseconds, notify, page, percent, reload, rupees,
  scrollBox, send, show, table, tick, time,
} from "./app.js";
import { confirmPromotion } from "./pages-prompts.js";

const REFRESH_SECONDS = 2;
const MOST_MODELS = 4;
const STATES = { queued: ["Waiting", "plain"], running: ["Running", "warn"], done: ["Done", "good"], failed: ["Failed", "bad"] };
const EXAMPLE = [
  { variables: { message: "Where is my order?" }, expected: "TRACK" },
  { variables: { message: "The food made me sick." }, expected: "HUMAN" },
];

page("evals", (view, [id]) => (id ? showReport(view, id) : showList(view)));

const isFinished = (run) => run.status === "done" || run.status === "failed";
const stateBadge = (run) => badge(STATES[run.status][0], STATES[run.status][1]);

// ---------- the list, the start form and the datasets ----------

async function showList(view) {
  const [prompts, models, datasets] = await Promise.all([load("prompts"), load("models"), load("datasets")]);
  const runs = scrollBox("Evals");
  fill(view, heading("Evals"),
    card("Start an eval", el("p", { class: "quiet" }, "Every question goes to every version on every model. " +
      "An answer is right when it equals the expected text."), startForm(prompts, models, datasets)),
    card("Runs", runs), datasetsCard(datasets));
  const refresh = async () => show(runs, await load("evals"), runTable);
  await refresh();
  keepFresh(view, REFRESH_SECONDS, refresh);
}

function runTable(runs) {
  return table("The latest 30 runs", [
    { title: "Run", cell: (run) => el("a", { href: `#/evals/${run.id}` }, `Run\u00a0${run.id}`) },
    { title: "State", cell: stateBadge },
    { title: "Prompt", cell: (run) => `${run.prompt_name} ${run.versions.map((version) => `v${version}`).join(" and ")}` },
    { title: "Models", cell: (run) => run.models.join(", ") },
    { title: "Dataset", cell: (run) => run.dataset_name },
    { title: "Answers", number: true, cell: (run) => `${count(run.answered)} of ${count(run.total)}` },
    { title: "Started", cell: (run) => time(run.created_at) },
    { title: "By", cell: (run) => run.created_by },
  ], runs, "No evals yet. Start one above.");
}

function startForm(prompts, models, datasets) {
  const usable = models.filter((model) => model.available);
  const promptChoice = choice("prompt_name", prompts.map((prompt) => [prompt.name, prompt.name]),
    prompts.find((prompt) => prompt.versions.length > 1)?.name);
  const versionBox = el("div", { class: "inline" });
  const callCount = el("p", { class: "quiet", "aria-live": "polite" });

  function drawVersions() {
    const { versions } = prompts.find((prompt) => prompt.name === promptChoice.value);
    const options = versions.map(({ version }) => [version, `Version ${version}`]);
    const second = versions[1] ? versions[1].version : "";
    fill(versionBox, field("First version", choice("versions", [...options].reverse(), second || versions[0].version)),
      field("Second version", choice("versions", [...options, ["", "None"]], second ? versions[0].version : "")));
  }

  function read(values) {
    return { prompt_name: values.get("prompt_name"), versions: [...new Set(values.getAll("versions").filter(Boolean).map(Number))],
      models: values.getAll("models"), dataset_name: values.get("dataset_name") };
  }

  function drawCallCount() {
    const chosen = read(new FormData(node));
    const questions = datasets.find((dataset) => dataset.name === chosen.dataset_name)?.items.length ?? 0;
    callCount.textContent = `${questions} questions × ${chosen.versions.length} versions × ${chosen.models.length} models = ` +
      `${count(questions * chosen.versions.length * chosen.models.length)} model calls.`;
  }

  const node = form("Start eval", [
    field("Prompt", promptChoice), versionBox,
    el("fieldset", { class: "ticks" }, el("legend", {}, `Models (up to ${MOST_MODELS})`), usable.map((model, index) =>
      tick("models", `${model.name} (${model.provider})`, index < 2, model.name))),
    field("Dataset", choice("dataset_name",
      datasets.map((dataset) => [dataset.name, `${dataset.name} (${dataset.items.length} questions)`]))),
    callCount,
  ], async (values) => {
    const chosen = read(values);
    if (!chosen.models.length || chosen.models.length > MOST_MODELS) throw new Error(`Choose 1 to ${MOST_MODELS} models.`);
    const run = await send("POST", "evals", chosen);
    location.hash = `#/evals/${run.id}`;
  });
  promptChoice.addEventListener("change", drawVersions);
  node.addEventListener("change", drawCallCount);
  drawVersions();
  drawCallCount();
  return node;
}

function datasetsCard(datasets) {
  const example = JSON.stringify(EXAMPLE, null, 2);
  const itemsBox = el("textarea", { name: "items", rows: "10", required: true, spellcheck: "false", placeholder: example });
  return card("Datasets",
    datasets.map((dataset) => el("details", {},
      el("summary", {}, dataset.name, el("small", {}, `${dataset.items.length} questions. ${dataset.description}`)),
      scrollBox(dataset.name, table(dataset.name, [
        { title: "Question", cell: (item) => questionText(item.variables) },
        { title: "Expected answer", cell: (item) => item.expected },
      ], dataset.items)))),
    el("details", {}, el("summary", {}, "Add a dataset"), form("Add dataset", [
      field("Dataset name", el("input", { name: "name", required: true, maxlength: "80", autocomplete: "off" })),
      field("Description", el("input", { name: "description", autocomplete: "off" })),
      field("Questions as JSON", itemsBox, "A list. The variables fill the {{gaps}} of the prompt, and expected is the right answer."),
    ], async (values) => {
      const items = readItems(values.get("items"));
      await send("POST", "datasets", { name: values.get("name"), description: values.get("description"), items });
      notify("Dataset added.");
      await reload();
    }, el("button", { type: "button", click: () => { itemsBox.value = example; } }, "Fill in the example"))));
}

function readItems(text) {
  try {
    return JSON.parse(text);
  } catch (error) {
    throw new Error(`This is not valid JSON. ${error.message}`);
  }
}

/** One variable is shown as it is. Several are shown with their names. */
function questionText(variables) {
  const pairs = Object.entries(variables);
  return pairs.length === 1 ? pairs[0][1] : pairs.map(([name, value]) => `${name}: ${value}`).join("\n");
}

// ---------- the report of one run ----------

async function showReport(view, id) {
  const [prompts, datasets] = await Promise.all([load("prompts"), load("datasets")]);
  const top = el("div");
  const result = el("div");
  const answers = scrollBox("Answers");
  const onlyWrong = tick("wrong", "Show only questions with a wrong answer");
  let report;

  const drawAnswers = () => {
    const wrongOnly = onlyWrong.querySelector("input").checked;
    show(answers, { report, wrongOnly }, () => answerTable(report, wrongOnly));
  };
  onlyWrong.addEventListener("change", drawAnswers);

  async function refresh() {
    report = await load(`evals/${id}`);
    const prompt = prompts.find((one) => one.name === report.run.prompt_name);
    const questions = datasets.find((dataset) => dataset.name === report.run.dataset_name).items.length;
    show(top, { run: report.run, answered: report.answers.length }, () => progress(report, questions));
    show(result, report.summary, () => comparison(report, prompt, questions));
    drawAnswers();
    return !isFinished(report.run);                          // false stops the refreshing
  }

  fill(view, el("a", { class: "back", href: "#/evals" }, "All evals"), heading(`Eval run ${id}`), top, result,
    card("Every question", onlyWrong, answers));
  if (await refresh()) keepFresh(view, REFRESH_SECONDS, refresh);
}

function progress({ run, answers }, questions) {
  const total = questions * run.versions.length * run.models.length;
  return [
    el("p", {}, stateBadge(run), ` ${run.prompt_name}, versions ${run.versions.join(" and ")}, dataset ${run.dataset_name}. `,
      `Started ${time(run.created_at)} by ${run.created_by}.`),
    !isFinished(run) && el("p", { class: "inline" },
      el("progress", { value: answers.length, max: total, "aria-label": "Answers so far" }),
      `${count(answers.length)} of ${count(total)} answers`),
    run.error && el("p", { class: "problem" }, `The run stopped early: ${run.error}`),
  ];
}

const accuracy = (side) => side.correct / side.answered;

/** Most right answers first. If equal, the cheaper one, then the faster one. */
function bestFirst(summary) {
  return summary.filter((side) => side.correct).sort((one, other) =>
    accuracy(other) - accuracy(one) || one.cost_inr - other.cost_inr || one.p50_ms - other.p50_ms);
}

function comparison({ run, summary }, prompt, questions) {
  const winner = bestFirst(summary)[0];
  const sideOf = (version, model) => summary.find((side) => side.version === version && side.model === model);
  return card("Comparison", scrollBox("Comparison", table("Prompt version by model", [
    { title: "Version", cell: (version) => [el("strong", {}, `Version ${version}`),
      version === prompt.live_version && el("small", {}, "live now")] },
    ...run.models.map((model) => ({ title: model, cell: (version) => gridCell(sideOf(version, model), winner) })),
  ], run.versions)), isFinished(run) && verdict(winner, prompt),
  el("p", { class: "quiet" }, `One question is worth ${percent(1, questions)}, so treat a small difference as a tie.`));
}

function gridCell(side, winner) {
  if (!side) return "waiting";
  const isBest = winner && accuracy(side) === accuracy(winner);
  return el("div", { class: isBest ? "result best" : "result" },
    el("strong", {}, percent(side.correct, side.answered)), isBest && badge("Best accuracy", "good"),
    el("small", {}, `${side.correct} of ${side.answered} right${side.errors ? `, ${side.errors} failed` : ""}`),
    el("small", {}, `p50 ${milliseconds(side.p50_ms)}`), el("small", {}, `total ${rupees(side.cost_inr)}`));
}

function verdict(winner, prompt) {
  if (!winner) return el("p", {}, "No answer was right, so there is no winner.");
  const isLive = winner.version === prompt.live_version;
  return el("div", { class: "verdict" },
    el("p", {}, el("strong", {}, `Winner: version ${winner.version} with ${winner.model}.`),
      " Highest accuracy, and if equal, lowest cost."),
    isLive ? badge(`Version ${winner.version} is already live`, "good")
      : el("button", { type: "button", class: "main", click: () => confirmPromotion(prompt, winner.version) },
        `Promote version ${winner.version}`));
}

/** One row per question and one column per version and model, so a disagreement is easy to see. */
function answerTable({ run, answers }, wrongOnly) {
  const questions = new Map();
  for (const answer of answers) {
    if (!questions.has(answer.id)) questions.set(answer.id, []);
    questions.get(answer.id).push(answer);
  }
  const rows = [...questions.values()].filter((group) => !wrongOnly || group.some((answer) => !answer.correct));
  const sides = run.versions.flatMap((version) => run.models.map((model) => ({ version, model })));
  return table(wrongOnly ? "Questions with a wrong answer" : "All questions", [
    { title: "Question", cell: (group) => longText(questionText(group[0].variables)) },
    { title: "Expected", cell: (group) => longText(group[0].expected) },
    ...sides.map((side) => ({ title: `v${side.version} · ${side.model}`, cell: (group) =>
      answerCell(group.find((answer) => answer.version === side.version && answer.model === side.model)) })),
  ], rows, wrongOnly && answers.length ? "No wrong answers." : "No answers yet.");
}

function answerCell(answer) {
  if (!answer) return "waiting";
  return [badge(answer.correct ? "Right" : "Wrong", answer.correct ? "good" : "bad"),
    longText(answer.error ? `Failed: ${answer.error}` : answer.output || "(empty)")];
}

/** A long answer scrolls inside its own cell, so one of them cannot stretch the whole table. */
const longText = (text) => el("p", { class: "long-text" }, text);
