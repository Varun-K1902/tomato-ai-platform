// Activity: who changed what, and when. The server writes this log itself with every change.
import { card, el, fill, heading, load, page, rupees, scrollBox, table, time } from "./app.js";

const NANO_PER_RUPEE = 1_000_000_000;

page("activity", async (view) => {
  const entries = await load("audit");
  fill(view, heading("Activity"), card("Latest 100 changes", scrollBox("Changes", table("Changes", [
    { title: "Time", cell: (entry) => time(entry.created_at) },
    { title: "Who", cell: (entry) => entry.actor },
    { title: "Did what", cell: (entry) => entry.action },
    { title: "To what", cell: (entry) => entry.target },
    { title: "Details", cell: (entry) => describe(entry.details) },
  ], entries))));
});

/** {"from": 1, "to": 2} becomes "from: 1, to: 2". Money is stored as nano rupees, so it is turned back into rupees. */
function describe(details) {
  return el("span", { class: "details" }, Object.entries(details).map(([name, value]) => {
    if (name.endsWith("_nano")) return `${name.replace("_nano", "")}: ${value === null ? "no limit" : rupees(value / NANO_PER_RUPEE)}`;
    return `${name.replaceAll("_", " ")}: ${Array.isArray(value) ? value.join(", ") || "none" : value ?? "none"}`;
  }).join(", "));
}
