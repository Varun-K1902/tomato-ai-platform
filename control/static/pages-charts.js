// Two small charts drawn by hand as SVG: lines (latency) and stacked columns (requests with errors).
// How a value becomes a position: every period gets a slice of the same width, and height is value / top of the axis.
import { clock, day, el, fill, scrollBox, svg, table } from "./app.js";

const HEIGHT = 220;
const EDGE = { left: 56, right: 40, top: 12, bottom: 26 };
const GRID_LINES = 4;
const WIDEST_COLUMN = 24;
const LABEL_WIDTH = 64;          // room one time label needs, so labels never overlap
const LABEL_HEIGHT = 14;
const DAY_SECONDS = 86400;

/**
 * kind: "lines" or "columns".  series: [{key, name, color}], color is a CSS class.  format: value to text.
 * Returns {figure, update}. The figure stays on the page and update(points, bucketSeconds) redraws only its inside,
 * so an open data table or a marked point survives the refresh every 10 seconds.
 */
export function chart({ title, kind, series, format }) {
  let points = [], bucketSeconds = 0, marked = null;
  const area = el("div", { class: "plot", tabindex: "0", role: "group",
    "aria-label": `${title}. Use the left and right arrow keys to read each period.`,
    pointermove: (event) => mark(indexAt(event.clientX - area.getBoundingClientRect().left)),
    pointerleave: () => mark(null),
    blur: () => mark(null),
    keydown: moveMark });
  const tip = el("div", { class: "tip", "aria-live": "polite", hidden: true });
  const tableBox = scrollBox(`${title} as a table`);
  const legend = el("p", { class: `legend ${kind}` }, series.map((one) => el("span", { class: one.color }, one.name)));
  const figure = el("figure", {}, el("figcaption", {}, title), legend, el("div", { class: "plot-box" }, area, tip),
    el("details", {}, el("summary", {}, "Show as a table"), tableBox));

  // The first call comes when the chart appears on the page, the next ones when the window changes size.
  new ResizeObserver(() => area.clientWidth && draw()).observe(area);

  function update(newPoints, newBucketSeconds) {
    points = newPoints;
    bucketSeconds = newBucketSeconds;
    if (marked >= points.length) marked = null;
    fill(tableBox, table(title, tableColumns(), points.filter((point) => point.requests)));
    if (area.clientWidth) draw();
  }

  const label = (point) => (bucketSeconds >= DAY_SECONDS ? day(point.time) : clock(point.time));
  const slice = () => (area.clientWidth - EDGE.left - EDGE.right) / points.length;
  const middle = (index) => EDGE.left + (index + 0.5) * slice();

  function indexAt(x) {
    return Math.max(0, Math.min(points.length - 1, Math.floor((x - EDGE.left) / slice())));
  }

  function draw() {
    const top = topOfAxis(points, series, kind);
    const y = (value) => EDGE.top + (1 - value / top) * (HEIGHT - EDGE.top - EDGE.bottom);
    const marks = kind === "lines" ? lines(points, series, middle, y) : columns(points, series, middle, y, slice());
    fill(area, svg("svg", { width: area.clientWidth, height: HEIGHT, "aria-hidden": "true" },
      grid(top, y), timeLabels(), svg("rect", { class: "marker", y: EDGE.top, height: y(0) - EDGE.top }), marks));
    mark(marked);
  }

  function grid(top, y) {
    return Array.from({ length: GRID_LINES + 1 }, (_, number) => (top / GRID_LINES) * number).flatMap((value) => [
      svg("line", { class: "grid", x1: EDGE.left, x2: area.clientWidth - EDGE.right, y1: y(value), y2: y(value) }),
      svg("text", { class: "axis", x: EDGE.left - 8, y: y(value) + 4, "text-anchor": "end" }, format(value))]);
  }

  function timeLabels() {
    const every = Math.ceil(LABEL_WIDTH / slice());
    return points.map((point, index) => index % every === 0 &&
      svg("text", { class: "axis", x: middle(index), y: HEIGHT - 6, "text-anchor": "middle" }, label(point)));
  }

  /** Show the numbers of one period. null hides them. */
  function mark(index) {
    marked = index;
    const marker = area.querySelector(".marker");
    tip.hidden = index === null;
    marker?.classList.toggle("on", index !== null);
    if (index === null || !marker) return;
    const width = kind === "lines" ? 1 : slice();
    marker.setAttribute("width", width);
    marker.setAttribute("x", middle(index) - width / 2);
    fill(tip, el("p", {}, label(points[index])), ...series.map((one) =>
      el("p", { class: one.color }, el("strong", {}, format(points[index][one.key])), ` ${one.name}`)));
    const onTheRight = middle(index) > area.clientWidth / 2;    // keep the box inside the chart
    tip.style.left = onTheRight ? "auto" : `${middle(index) + 12}px`;
    tip.style.right = onTheRight ? `${area.clientWidth - middle(index) + 12}px` : "auto";
  }

  function moveMark(event) {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!step) return;
    event.preventDefault();
    mark(Math.max(0, Math.min(points.length - 1, (marked ?? points.length) + step)));
  }

  function tableColumns() {
    return [{ title: "Period starting", cell: label },
      ...series.map((one) => ({ title: one.name, number: true, cell: (point) => format(point[one.key]) }))];
  }

  return { figure, update };
}

/** The first round number above the highest value: 1, 2 or 5 times a power of ten per grid line. */
function topOfAxis(points, series, kind) {
  const highest = Math.max(0, ...points.map((point) => {
    const values = series.map((one) => point[one.key] ?? 0);
    return kind === "lines" ? Math.max(...values) : values.reduce((sum, value) => sum + value, 0);
  }));
  const step = Math.max(1, highest / GRID_LINES);
  const power = 10 ** Math.floor(Math.log10(step));
  return [1, 2, 5, 10].find((size) => size * power >= step) * power * GRID_LINES;
}

/** A period without requests has no latency. The line joins the measured points and a dot shows each real one. */
function lines(points, series, middle, y) {
  let lastLabelY = -LABEL_HEIGHT;
  return series.flatMap(({ key, name, color }) => {
    const known = points.map((point, index) => ({ x: middle(index), value: point[key] })).filter(({ value }) => value != null);
    if (!known.length) return [];
    const spots = known.map(({ x, value }) => `${x},${y(value)}`).join(" ");
    const end = known.at(-1);
    const hasRoom = Math.abs(y(end.value) - lastLabelY) >= LABEL_HEIGHT;    // the legend still names both lines
    if (hasRoom) lastLabelY = y(end.value);
    return [svg("polyline", { class: `line ${color}`, points: spots }),
      ...known.map(({ x, value }) => svg("circle", { class: `dot ${color}`, cx: x, cy: y(value), r: 4 })),
      hasRoom && svg("text", { class: "axis", x: end.x + 8, y: y(end.value) + 4 }, name)];
  });
}

/** Columns stand on each other in the order of the series, with a small gap so they read as separate parts. */
function columns(points, series, middle, y, slice) {
  const width = Math.min(WIDEST_COLUMN, slice * 0.7);
  return points.flatMap((point, index) => {
    let below = 0;
    return series.map(({ key, color }) => {
      if (!point[key]) return null;
      const bottom = y(below) - (below ? 2 : 0);
      below += point[key];
      const height = Math.max(3, bottom - y(below));      // one error among thousands must still be visible
      return svg("rect", { class: color, x: middle(index) - width / 2, y: bottom - height, width, height, rx: 2 });
    });
  });
}
