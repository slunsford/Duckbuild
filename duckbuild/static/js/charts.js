// Dashboard charts, drawn as SVG from JSON the server puts in the page.
//
// <div class="chart" data-chart="stacked-days|lines|bars"> holds a
// <script type="application/json"> with the data. Charts size to their
// container and redraw when it resizes. Colors come from CSS classes
// (series-1 … series-8, series-other, series-success, series-failure), so
// light and dark mode are the stylesheet's business. Every value is also in
// the table under each chart; tooltips only add convenience.

const SVG_NS = "http://www.w3.org/2000/svg";
const HEIGHT = 220;
const GAP = 2; // Surface gap between touching marks.
const RADIUS = 4; // Rounded data end; the baseline end stays square.

// Helpers

function svgEl(name, attrs = {}, parent = null) {
  const node = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  if (parent) parent.append(node);
  return node;
}

function formatDuration(seconds) {
  if (seconds == null) return "—";
  // Matches trends.duration: tenths under ten seconds, seconds under a minute, then the nearest minute, never more than two units.
  if (seconds < 9.95) return `${seconds.toFixed(1)}s`;
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  const total = Math.round(s / 60);
  const hours = Math.floor(total / 60);
  const minutes = total % 60;
  if (!hours) return `${minutes}m`;
  return minutes ? `${hours}h ${minutes}m` : `${hours}h`;
}

function formatAxisDuration(seconds) {
  if (seconds === 0) return "0";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  return `${+(seconds / 3600).toFixed(1)}h`;
}

const formatCount = (n) => Number(n).toLocaleString();

function dayLabel(iso) {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
}

function addDays(iso, n) {
  const d = new Date(`${iso}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}

// Clean axis steps: counts in 1-2-5 steps, durations in clock-friendly ones.
const DURATION_STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];

function niceScale(max, kind, targetTicks = 4) {
  if (!(max > 0)) max = kind === "duration" ? 60 : 1;
  let step;
  if (kind === "duration") {
    step = DURATION_STEPS.find((s) => max / s <= targetTicks) ?? DURATION_STEPS.at(-1);
  } else {
    const raw = max / targetTicks;
    const power = 10 ** Math.floor(Math.log10(raw));
    step = [1, 2, 5, 10].map((m) => m * power).find((s) => s >= raw);
    step = Math.max(1, step);
  }
  const top = Math.ceil(max / step) * step;
  const ticks = [];
  for (let v = 0; v <= top + step / 2; v += step) ticks.push(v);
  return { top, ticks };
}

let measureCanvas;
function textWidth(text, node) {
  measureCanvas ??= document.createElement("canvas");
  const ctx = measureCanvas.getContext("2d");
  const style = getComputedStyle(node);
  ctx.font = `${style.fontWeight} 12px ${style.fontFamily}`;
  return ctx.measureText(text).width;
}

function truncate(text, maxWidth, node) {
  if (textWidth(text, node) <= maxWidth) return text;
  let cut = text;
  while (cut.length > 1 && textWidth(`${cut}…`, node) > maxWidth) cut = cut.slice(0, -1);
  return `${cut}…`;
}

// A bar with a rounded data end and a square baseline end.
function columnPath(x, y, w, h, r) {
  r = Math.min(r, h, w / 2);
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}
function rowPath(x, y, w, h, r) {
  r = Math.min(r, w, h / 2);
  return `M${x},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h - r}Q${x + w},${y + h} ${x + w - r},${y + h}H${x}Z`;
}

// One tooltip for the page. Rows lead with the value; the series key is a short line.
const tooltip = (() => {
  let node;
  function ensure() {
    if (!node) {
      node = document.createElement("div");
      node.className = "chart-tooltip";
      node.setAttribute("role", "status");
      node.hidden = true;
      document.body.append(node);
    }
    return node;
  }
  return {
    show(clientX, clientY, title, rows) {
      const box = ensure();
      box.replaceChildren();
      const heading = document.createElement("p");
      heading.className = "chart-tooltip-title";
      heading.textContent = title;
      box.append(heading);
      for (const row of rows) {
        const line = document.createElement("p");
        line.className = "chart-tooltip-row";
        if (row.series) {
          const key = document.createElement("span");
          key.className = `key key-line series-${row.series}`;
          line.append(key);
        }
        const value = document.createElement("strong");
        value.textContent = row.value;
        const label = document.createElement("span");
        label.textContent = row.label;
        line.append(value, label);
        box.append(line);
      }
      box.hidden = false;
      const { width, height } = box.getBoundingClientRect();
      const x = Math.min(clientX + 14, window.innerWidth - width - 8);
      const y = clientY + 14 + height > window.innerHeight ? clientY - height - 14 : clientY + 14;
      box.style.left = `${Math.max(8, x)}px`;
      box.style.top = `${Math.max(8, y)}px`;
    },
    hide() {
      if (node) node.hidden = true;
    },
  };
})();

function frame(container, padLeft, padRight = 12, padBottom = 28) {
  const width = Math.max(240, container.clientWidth);
  const svg = svgEl("svg", { width, height: HEIGHT, viewBox: `0 0 ${width} ${HEIGHT}`, class: "chart-svg" });
  const plot = { left: padLeft, right: width - padRight, top: 10, bottom: HEIGHT - padBottom };
  plot.width = plot.right - plot.left;
  plot.height = plot.bottom - plot.top;
  return { svg, plot, width };
}

function yAxis(svg, plot, scale, format) {
  const y = (v) => plot.bottom - (v / scale.top) * plot.height;
  for (const tick of scale.ticks) {
    const ty = y(tick);
    if (tick > 0) svgEl("line", { x1: plot.left, x2: plot.right, y1: ty, y2: ty, class: "chart-gridline" }, svg);
    const label = svgEl("text", { x: plot.left - 8, y: ty, class: "chart-axis-label", "text-anchor": "end", "dominant-baseline": "middle" }, svg);
    label.textContent = format(tick);
  }
  svgEl("line", { x1: plot.left, x2: plot.right, y1: plot.bottom, y2: plot.bottom, class: "chart-baseline" }, svg);
  return y;
}

function xDayLabels(svg, plot, days, xFor) {
  const count = Math.min(days.length, Math.max(2, Math.floor(plot.width / 80)));
  const step = (days.length - 1) / (count - 1 || 1);
  const seen = new Set();
  for (let k = 0; k < count; k++) {
    const i = Math.round(k * step);
    if (seen.has(i)) continue;
    seen.add(i);
    const anchor = k === 0 ? "start" : k === count - 1 ? "end" : "middle";
    const label = svgEl("text", { x: xFor(i), y: plot.bottom + 18, class: "chart-axis-label", "text-anchor": anchor }, svg);
    label.textContent = dayLabel(days[i]);
  }
}

// Runs per day: succeeded below, failed on top, one column per day.

function stackedDays(container, data) {
  const max = Math.max(0, ...data.map((d) => d.success + d.failed));
  const scale = niceScale(max, "count");
  const { svg, plot } = frame(container, 40);
  const y = yAxis(svg, plot, scale, formatCount);
  const band = plot.width / data.length;
  const barWidth = Math.max(1, Math.min(24, band - GAP));
  const xFor = (i) => plot.left + i * band + band / 2;

  data.forEach((d, i) => {
    const group = svgEl("g", { class: "chart-mark-group" }, svg);
    const x = xFor(i) - barWidth / 2;
    const successHeight = plot.bottom - y(d.success);
    let failedHeight = plot.bottom - y(d.failed);
    if (d.success) {
      const draw = d.failed ? (yy, h) => `M${x},${yy}h${barWidth}v${h}h${-barWidth}Z` : (yy, h) => columnPath(x, yy, barWidth, h, RADIUS);
      svgEl("path", { d: draw(plot.bottom - successHeight, successHeight), class: "chart-mark series-success" }, group);
    }
    if (d.failed) {
      // The gap comes out of the upper segment, so the stack's total height stays true.
      const top = plot.bottom - successHeight - (d.success ? GAP : 0);
      failedHeight = Math.max(1, failedHeight - (d.success ? GAP : 0));
      svgEl("path", { d: columnPath(x, top - failedHeight, barWidth, failedHeight, RADIUS), class: "chart-mark series-failure" }, group);
    }
    const hit = svgEl("rect", { x: plot.left + i * band, y: plot.top, width: band, height: plot.height, class: "chart-hit" }, group);
    const show = (event) => {
      group.classList.add("is-hover");
      tooltip.show(event.clientX, event.clientY, dayLabel(d.day), [
        { series: "success", value: formatCount(d.success), label: "succeeded" },
        { series: "failure", value: formatCount(d.failed), label: "failed" },
      ]);
    };
    hit.addEventListener("pointermove", show);
    hit.addEventListener("pointerleave", () => {
      group.classList.remove("is-hover");
      tooltip.hide();
    });
  });
  xDayLabels(svg, plot, data.map((d) => d.day), xFor);
  return svg;
}

// Run time: one line per series, with a crosshair that reads every series at a day.

function lines(container, series) {
  const start = container.dataset.start;
  const length = series[0]?.values.length ?? 0;
  const days = Array.from({ length }, (_, i) => addDays(start, i));
  const max = Math.max(0, ...series.flatMap((s) => s.values.filter((v) => v != null)));
  const scale = niceScale(max, "duration");

  // Direct labels at the line ends for up to four series, when there's room and they don't collide.
  const probe = container;
  const labelWidth = Math.max(...series.map((s) => textWidth(s.name, probe)));
  const wantLabels = series.length > 1 && series.length <= 4 && container.clientWidth > 420;
  const { svg, plot } = frame(container, 48, wantLabels ? Math.min(140, labelWidth + 18) : 12);
  const y = yAxis(svg, plot, scale, formatAxisDuration);
  const xFor = (i) => (length === 1 ? plot.left + plot.width / 2 : plot.left + (i / (length - 1)) * plot.width);

  const ends = [];
  for (const s of series) {
    const cls = `series-${s.slot ?? "other"}`;
    let d = "";
    s.values.forEach((v, i) => {
      if (v == null) return;
      const joined = i > 0 && s.values[i - 1] != null;
      d += `${joined ? "L" : "M"}${xFor(i)},${y(v)}`;
    });
    if (d) svgEl("path", { d, class: `chart-line ${cls}` }, svg);
    s.values.forEach((v, i) => {
      const isolated = v != null && s.values[i - 1] == null && s.values[i + 1] == null;
      if (isolated) svgEl("circle", { cx: xFor(i), cy: y(v), r: 4, class: `chart-dot ${cls}` }, svg);
    });
    const last = s.values.findLastIndex((v) => v != null);
    if (last >= 0) {
      svgEl("circle", { cx: xFor(last), cy: y(s.values[last]), r: 4, class: `chart-dot ${cls}` }, svg);
      ends.push({ name: s.name, x: xFor(last), y: y(s.values[last]) });
    }
  }
  if (wantLabels) {
    const sorted = [...ends].sort((a, b) => a.y - b.y);
    const collide = sorted.some((e, i) => i > 0 && e.y - sorted[i - 1].y < 14);
    if (!collide) {
      for (const e of ends) {
        const label = svgEl("text", { x: plot.right + 8, y: e.y, class: "chart-direct-label", "dominant-baseline": "middle" }, svg);
        label.textContent = e.name;
      }
    }
  }
  xDayLabels(svg, plot, days, xFor);

  const crosshair = svgEl("line", { y1: plot.top, y2: plot.bottom, class: "chart-crosshair", visibility: "hidden" }, svg);
  const overlay = svgEl("rect", { x: plot.left, y: plot.top, width: plot.width, height: plot.height, class: "chart-hit" }, svg);
  let current = length - 1;
  const showAt = (i, clientX, clientY) => {
    current = i;
    crosshair.setAttribute("x1", xFor(i));
    crosshair.setAttribute("x2", xFor(i));
    crosshair.setAttribute("visibility", "visible");
    tooltip.show(
      clientX,
      clientY,
      dayLabel(days[i]),
      series.map((s) => ({ series: s.slot ?? "other", value: formatDuration(s.values[i]), label: s.name })),
    );
  };
  overlay.addEventListener("pointermove", (event) => {
    const box = svg.getBoundingClientRect();
    const px = event.clientX - box.left;
    const i = Math.round(((px - plot.left) / plot.width) * (length - 1));
    showAt(Math.max(0, Math.min(length - 1, i)), event.clientX, event.clientY);
  });
  const hide = () => {
    crosshair.setAttribute("visibility", "hidden");
    tooltip.hide();
  };
  overlay.addEventListener("pointerleave", hide);

  // Keyboard: focus the chart, then step through the days with the arrow keys.
  container.tabIndex = 0;
  container.onkeydown = (event) => {
    if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    const next = Math.max(0, Math.min(length - 1, current + (event.key === "ArrowLeft" ? -1 : 1)));
    const box = svg.getBoundingClientRect();
    showAt(next, box.left + xFor(next), box.top + plot.top);
  };
  container.onblur = hide;
  return svg;
}

// Ranked horizontal bars, largest first.

function bars(container, items) {
  const kind = container.dataset.format;
  const format = kind === "duration" ? formatDuration : formatCount;
  const seriesClass = `series-${container.dataset.series}`;
  const rowHeight = 28;
  const barHeight = 16;
  const width = Math.max(240, container.clientWidth);
  const labelWidth = Math.min(width * 0.42, Math.max(...items.map((it) => textWidth(it.label, container))) + 14);
  const valueWidth = Math.max(...items.map((it) => textWidth(format(it.value), container))) + 10;
  const height = items.length * rowHeight + 4;
  const svg = svgEl("svg", { width, height, viewBox: `0 0 ${width} ${height}`, class: "chart-svg" });
  const left = labelWidth;
  const span = width - left - valueWidth;
  const max = Math.max(...items.map((it) => it.value || 0)) || 1;
  svgEl("line", { x1: left, x2: left, y1: 0, y2: height, class: "chart-baseline" }, svg);

  items.forEach((item, i) => {
    // A row with a page of its own, such as a model's in the docs, links to it.
    const holder = item.url ? svgEl("a", { href: item.url, class: "chart-link", "aria-label": item.label }, svg) : svg;
    const group = svgEl("g", { class: "chart-mark-group" }, holder);
    const cy = i * rowHeight + rowHeight / 2 + 2;
    const name = svgEl("text", { x: 0, y: cy, class: "chart-category-label", "dominant-baseline": "middle" }, group);
    name.textContent = truncate(item.label, labelWidth - 12, container);
    const w = Math.max(2, ((item.value || 0) / max) * span);
    svgEl("path", { d: rowPath(left, cy - barHeight / 2, w, barHeight, RADIUS), class: `chart-mark ${seriesClass}` }, group);
    const value = svgEl("text", { x: left + w + 6, y: cy, class: "chart-value-label", "dominant-baseline": "middle" }, group);
    value.textContent = format(item.value);
    const hit = svgEl("rect", { x: 0, y: cy - rowHeight / 2, width, height: rowHeight, class: "chart-hit" }, group);
    hit.addEventListener("pointermove", (event) => {
      group.classList.add("is-hover");
      const rows = [{ series: container.dataset.series, value: format(item.value), label: kind === "duration" ? "median" : "failed runs" }];
      if (item.p90 != null) rows.push({ value: formatDuration(item.p90), label: "90th percentile" });
      rows.push({ value: formatCount(item.runs), label: container.dataset.counted || "runs" });
      tooltip.show(event.clientX, event.clientY, item.label, rows);
    });
    hit.addEventListener("pointerleave", () => {
      group.classList.remove("is-hover");
      tooltip.hide();
    });
  });
  return svg;
}

const RENDERERS = { "stacked-days": stackedDays, lines, bars };

function render(container) {
  const data = JSON.parse(container.querySelector("script[type='application/json']").textContent);
  const draw = RENDERERS[container.dataset.chart];
  if (!draw || !data.length) return;
  container.querySelector("svg")?.remove();
  container.append(draw(container, data));
}

function init() {
  const charts = document.querySelectorAll(".chart[data-chart]");
  if (!charts.length) return;
  const observer = new ResizeObserver((entries) => {
    for (const entry of entries) {
      const width = Math.round(entry.contentRect.width);
      if (entry.target.dataset.renderedWidth === String(width)) continue;
      entry.target.dataset.renderedWidth = String(width);
      render(entry.target);
    }
  });
  for (const chart of charts) observer.observe(chart);
}

init();
