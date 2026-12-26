// Shared tools: talk to the server, build elements, show values, move between pages, log in.
// Every pages-*.js file imports what it needs from here and adds its pages with page(name, show).

const INDIA = "Asia/Kolkata";
const NOTICE_SECONDS = 6;
const NOTHING = "–";
const SIGNS = { good: "✓", warn: "!", bad: "✕" };   // a sign beside the colour, for people who cannot see the colour

export const POLICIES = [["cheapest", "Cheapest"], ["fastest", "Fastest"], ["best_quality", "Best quality"]];

// ---------- talk to the server ----------

class ServerError extends Error {
  constructor(status, detail) {
    super(plainWords(detail) || `The server had a problem (${status}). Please try again.`);
    this.status = status;
  }
}

/** The server sends one sentence, or a list of wrong fields such as {loc: ["body", "items", 0], msg: "..."}. */
function plainWords(detail) {
  if (!Array.isArray(detail)) return detail;
  return detail.map((item) => {
    const place = item.loc.slice(1).map((part) => (typeof part === "number" ? part + 1 : part.replaceAll("_", " ")));
    return `${place.join(" ")}: ${item.msg}`;
  }).join(". ");
}

export async function send(method, path, body) {
  const headers = { "X-Requested-With": "tomato-admin" };   // other sites cannot send this, so they cannot use our cookie
  if (body) headers["Content-Type"] = "application/json";
  let reply;
  try {
    reply = await fetch(`/admin/api/${path}`, { method, headers, body: body && JSON.stringify(body) });
  } catch {
    throw new ServerError(0, "The server cannot be reached. Check your connection.");
  }
  const data = await reply.json().catch(() => ({}));        // an error page from a proxy is not JSON
  if (reply.status === 401 && path !== "login") showLogin();
  if (!reply.ok) throw new ServerError(reply.status, data.detail);
  return data;
}

export function load(path, filters = {}) {
  const query = queryText(filters);
  return send("GET", query ? `${path}?${query}` : path);
}

/** {team_id: 3, show: ""} becomes "team_id=3". Empty filters are left out. */
export function queryText(filters) {
  return new URLSearchParams(Object.entries(filters).filter(([, value]) => value)).toString();
}

export const wait = (seconds) => new Promise((done) => setTimeout(done, seconds * 1000));

// ---------- build elements ----------
// Traces contain text written by strangers. Text always goes in as text, never as HTML, so it can never run.

function build(node, attributes, children) {
  for (const [name, value] of Object.entries(attributes)) {
    if (typeof value === "function") node.addEventListener(name, value);
    else if (value === true) node.setAttribute(name, "");
    else if (value !== false && value != null) node.setAttribute(name, value);
  }
  fill(node, ...children);
  return node;
}

/** Replace what is inside a node. A child is text, an element, a list of these, or false to leave it out. */
export function fill(node, ...children) {
  node.replaceChildren(...children.flat().filter((child) => child != null && child !== false));
}

/** el("a", {href: "#/teams"}, "Teams"). An attribute that is a function listens to the event with that name. */
export function el(tag, attributes = {}, ...children) {
  return build(document.createElement(tag), attributes, children);
}

export function svg(tag, attributes = {}, ...children) {
  return build(document.createElementNS("http://www.w3.org/2000/svg", tag), attributes, children);
}

export function badge(text, kind = "plain") {
  return el("span", { class: `badge ${kind}` }, SIGNS[kind] && el("span", { "aria-hidden": "true" }, SIGNS[kind]), text);
}

/** The top of a page. It names the browser tab too, so open tabs and history are easy to tell apart. */
export function heading(text, ...extras) {
  document.title = `${text} · Tomato`;
  return el("div", { class: "heading" }, el("h1", {}, text), ...extras);
}

export function card(title, ...children) {
  return el("section", { class: "card" }, el("h2", {}, title), ...children);
}

/** columns: [{title, cell: (row) => text or element, number: true if it should line up on the right}] */
export function table(name, columns, rows, whenEmpty = "Nothing here yet.") {
  if (!rows.length) return el("p", { class: "quiet" }, whenEmpty);
  const kind = (column) => ({ class: column.number && "number" });
  return el("table", {},
    el("caption", {}, name),
    el("thead", {}, el("tr", {}, columns.map((column) => el("th", { scope: "col", ...kind(column) }, column.title)))),
    el("tbody", {}, rows.map((row) => el("tr", {}, columns.map((column) => el("td", kind(column), column.cell(row)))))));
}

/** A wide table scrolls inside this box, so the page itself never scrolls sideways on a phone. */
export function scrollBox(name, ...children) {
  return el("div", { class: "scroll", tabindex: "0", role: "region", "aria-label": name }, ...children);
}

/** Facts as "name: value" pairs: [["Route", "auto"], ...] */
export function facts(pairs) {
  return el("dl", { class: "facts" }, pairs.map(([name, value]) => el("div", {}, el("dt", {}, name), el("dd", {}, value))));
}

export function bar(share, kind = "") {
  const fill = el("span", { class: kind });
  fill.style.width = `${Math.min(100, share * 100)}%`;
  return el("span", { class: "bar", "aria-hidden": "true" }, fill);   // the number is always written beside it
}

/** Draw only if the data is new. This is why a refresh never flickers, scrolls or closes something you opened. */
export function show(box, data, draw) {
  const text = JSON.stringify(data);
  if (box.shownText === text) return;
  const link = box.contains(document.activeElement) && document.activeElement.getAttribute("href");
  fill(box, draw(data));
  box.shownText = text;
  if (link) box.querySelector(`a[href="${CSS.escape(link)}"]`)?.focus({ preventScroll: true });   // keep a keyboard user's place
}

// ---------- show values ----------

const format = (options) => new Intl.NumberFormat("en-IN", options);
const WHOLE = format({ maximumFractionDigits: 0 });
const ONE_DECIMAL = format({ maximumFractionDigits: 1 });
const PAISE = format({ minimumFractionDigits: 2, maximumFractionDigits: 2 });
const TINY = format({ maximumSignificantDigits: 3 });
const TIME = { timeZone: INDIA, hour: "2-digit", minute: "2-digit", hourCycle: "h23" };
const FULL_TIME = new Intl.DateTimeFormat("en-IN", { ...TIME, day: "numeric", month: "short", second: "2-digit" });
const CLOCK = new Intl.DateTimeFormat("en-IN", TIME);
const DAY = new Intl.DateTimeFormat("en-IN", { timeZone: INDIA, day: "numeric", month: "short" });

/** One request costs far less than a paisa, so small amounts keep 3 digits: ₹0.000412, never ₹0.00. */
export function rupees(value) {
  if (value == null) return NOTHING;
  return `₹${value === 0 ? "0" : value < 0.1 ? TINY.format(value) : PAISE.format(value)}`;
}

export function count(value) {
  return value == null ? NOTHING : WHOLE.format(value);
}

export function percent(part, whole) {
  return whole ? `${ONE_DECIMAL.format((part / whole) * 100)}%` : NOTHING;
}

export function milliseconds(value) {
  if (value == null) return NOTHING;
  if (value >= 10000) return `${ONE_DECIMAL.format(value / 1000)} s`;
  return `${value < 10 ? ONE_DECIMAL.format(value) : WHOLE.format(value)} ms`;
}

/** The spaces are the kind that never break, so a time in a narrow column stays on one line. */
export const time = (value) => (value ? FULL_TIME.format(new Date(value)).replaceAll(" ", "\u00a0") : NOTHING);
export const clock = (value) => CLOCK.format(new Date(value));
export const day = (value) => DAY.format(new Date(value));
export const policyName = (policy) => POLICIES.find(([value]) => value === policy)?.[1] ?? NOTHING;

// ---------- forms ----------

let lastField = 0;

export function field(label, control, hint) {
  control.id = `field-${++lastField}`;                      // a label needs an id to point at
  if (hint) control.setAttribute("aria-describedby", `${control.id}-hint`);
  return el("div", { class: "field" }, el("label", { for: control.id }, label), control,
    hint && el("small", { id: `${control.id}-hint` }, hint));
}

/** options: [[value, label], ...] */
export function choice(name, options, chosen) {
  return el("select", { name }, options.map(([value, label]) =>
    el("option", { value, selected: String(value) === String(chosen ?? "") }, label)));
}

export function tick(name, label, checked, value = "on") {
  return el("label", { class: "tick" }, el("input", { type: "checkbox", name, value, checked }), label);
}

/** A form that blocks double clicks and shows the problem beside its button. action gets the FormData. */
export function form(buttonText, fields, action, ...moreButtons) {
  const problem = el("p", { class: "problem", role: "alert" });
  const button = el("button", { class: "main" }, buttonText);
  const node = el("form", { submit: async (event) => {
    event.preventDefault();
    problem.textContent = "";
    button.disabled = true;
    try {
      await action(new FormData(node));
    } catch (error) {
      problem.textContent = error.message;
    }
    button.disabled = false;
  } }, ...fields, el("div", { class: "form-end" }, button, ...moreButtons, problem));
  return node;
}

/** Ask before a change that affects live traffic. The change runs only after the second click. */
export function confirmFirst(title, explanation, buttonText, action) {
  const cancel = el("button", { type: "button", click: () => dialog.close() }, "Cancel");
  const dialog = el("dialog", { "aria-label": title, close: () => dialog.remove() }, el("h2", {}, title), explanation,
    form(buttonText, [], async () => { await action(); dialog.close(); }, cancel));
  document.body.append(dialog);
  dialog.showModal();
}

let noticeTimer;

export function notify(text) {
  const notice = document.getElementById("notice");
  notice.textContent = text;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { notice.textContent = ""; }, NOTICE_SECONDS * 1000);
}

// ---------- move between pages ----------
// The address after # chooses the page: #/traces/abc?x=1 calls the "traces" page with ["abc"] and {x: "1"}.

const pages = {};
const mainBox = document.getElementById("main");
let latestOpening = 0;

export function page(name, showPage) {
  pages[name] = showPage;
}

async function openPage(keepOldUntilReady = false) {
  const opening = ++latestOpening;
  const [path, query] = location.hash.slice(2).split("?");
  const [name, ...parts] = path.split("/").map(decodeURIComponent);
  const view = el("div", { class: "page" }, el("p", { class: "quiet" }, "Loading…"));
  if (!keepOldUntilReady) {
    mainBox.replaceChildren(view);
    window.scrollTo(0, 0);
  }
  markCurrentLink(name || "dashboard");
  try {
    await (pages[name] ?? pages.dashboard)(view, parts, Object.fromEntries(new URLSearchParams(query)));
  } catch (error) {
    view.replaceChildren(el("h1", {}, "This page could not be shown"), el("p", { class: "problem" }, error.message),
      el("button", { type: "button", click: () => openPage() }, "Try again"));
  }
  // If two pages load at once, the last click wins.
  if (opening === latestOpening && !view.isConnected) mainBox.replaceChildren(view);
}

/** After a change: load the page again, but keep the old one on screen until then, so nothing jumps. */
export const reload = () => openPage(true);

/** Put the chosen filters in the address without loading the page again, so the view can be shared as a link. */
export function rememberFilters(name, filters) {
  history.replaceState(null, "", `#/${name}?${queryText(filters)}`);
}

function markCurrentLink(name) {
  for (const link of document.querySelectorAll("nav a")) {
    if (link.getAttribute("href") === `#/${name}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

/** Repeat until the person leaves the page, or until refresh returns false. */
export async function keepFresh(view, seconds, refresh) {
  while (true) {
    await wait(seconds);
    if (!view.isConnected) return;
    if (document.hidden) continue;                          // nobody is looking at this tab
    try {
      if ((await refresh()) === false) return;
    } catch (error) {
      if (error.status === 401) return;                     // the login screen is already open
      notify(`Could not refresh. ${error.message}`);        // the old numbers stay on screen
    }
  }
}

// ---------- log in ----------

function showLogin() {
  document.getElementById("app").hidden = true;
  mainBox.replaceChildren();                                // the next person must not see this data
  const box = document.getElementById("login");
  if (!box.hidden) return;
  box.querySelector("form")?.remove();
  const name = el("input", { name: "username", autocomplete: "username", required: true });
  const password = el("input", { name: "password", type: "password", autocomplete: "current-password", required: true });
  box.append(form("Log in", [field("Name", name), field("Password", password)], async (values) => {
    openApp((await send("POST", "login", Object.fromEntries(values))).user);
  }));
  box.hidden = false;
  document.title = "Log in · Tomato";
  name.focus();
}

function openApp(user) {
  document.getElementById("login").hidden = true;
  document.getElementById("user").textContent = user;
  document.getElementById("app").hidden = false;
  openPage();
}

export const currentUser = () => document.getElementById("user").textContent;

async function start() {
  try {
    openApp((await load("me")).user);
  } catch (error) {
    if (error.status !== 401) notify(error.message);
  }
}

document.getElementById("logout").addEventListener("click", async () => {
  await send("POST", "logout");
  showLogin();
});
window.addEventListener("hashchange", () => {
  document.querySelector("dialog")?.close();
  openPage();
  mainBox.focus({ preventScroll: true });                   // the Tab key and screen readers continue in the new page
});
document.addEventListener("DOMContentLoaded", start);       // by then every pages-*.js file has added its pages
