// A run's timeline: each dbt node as a bar from when it started to when it finished, packed into lanes the way the
// threads ran them. Each node goes in the first lane free when it starts, so there are as many lanes as nodes ever
// ran at once, and a bar never moves once placed. Each dbt step is its own stretch of the axis, in order, so time
// spent between steps (installing packages, waiting on flights) isn't drawn.
//
// The data is JSON in the panel (web/timeline.py). While the run goes, each poll hands the chart new data, and bars
// still running grow toward now between polls. Uses charts.js's svgEl, tooltip and formatting helpers.
(() => {
  const LANE = 24;
  const BAR = 18;
  const AXIS = 22;
  const STEP_LABEL = 20;
  const STEP_GAP = 24;
  const STEP_MIN = 96; // A short step still gets room for its label and a bar or two.
  // The least room a second gets: a run too long to fit at this scale scrolls sideways rather than squeezing its
  // bars. A 5-second model is 100px, enough for its name.
  const MIN_PER_MS = 20 / 1000;
  const SLACK = 8; // Pixels from the end that still count as scrolled to it.
  const BAR_RADIUS = 4;
  const TEXT_PAD = 6;

  const SERIES = { model: "1", seed: "3", snapshot: "7", test: "other", unit_test: "other" };
  const TESTS = new Set(["test", "unit_test"]);
  // Whether tests are hidden: the reader's choice, kept for every run's timeline.
  const KEY = "duckbuild.timeline.hideTests";
  const hidingTests = () => localStorage.getItem(KEY) === "true";
  const FAILED = new Set(["error", "fail", "runtime error", "cancelled"]);

  function series(node) {
    if (FAILED.has(node.status)) return "failure";
    if (node.status === "warn") return "4";
    return SERIES[node.type] || "other";
  }

  function roundedRect(x, y, w, h, r) {
    r = Math.min(r, w / 2, h / 2);
    return `M${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h - r}Q${x + w},${y + h} ${x + w - r},${y + h}H${x + r}Q${x},${y + h} ${x},${y + h - r}V${y + r}Q${x},${y} ${x + r},${y}Z`;
  }

  // Open the node's row in the Results panel, on the Overview tab, and the groups it sits in, and bring it into view.
  function reveal(node) {
    const row = document.querySelector(`#results details[data-key="${CSS.escape(`row:${node.step}:${node.id}`)}"]`);
    if (!row) return;
    document.querySelector('.run-tabs a[data-tab="overview"]')?.click();
    for (let d = row; d; d = d.parentElement?.closest("details")) d.open = true;
    row.scrollIntoView({ behavior: "smooth", block: "center" });
    row.querySelector("summary")?.focus({ preventScroll: true });
  }

  function draw(container, data, now) {
    let width = Math.max(320, container.clientWidth);
    const multi = data.steps.length > 1;

    // Each step's stretch of the axis, and its nodes in lanes.
    const parts = data.steps.map((s) => {
      const nodes = data.nodes.filter((n) => n.step === s.step).map((n) => ({ ...n, until: n.end ?? Math.max(now, n.start) }));
      const from = Math.min(...nodes.map((n) => n.start));
      const to = Math.max(...nodes.map((n) => n.until));
      const lanes = [];
      for (const n of nodes) {
        let lane = lanes.findIndex((free) => free <= n.start);
        if (lane < 0) lane = lanes.push(0) - 1;
        lanes[lane] = n.until;
        n.lane = lane;
      }
      return { ...s, nodes, from, to: Math.max(to, from + 1), lanes: lanes.length };
    });
    // Width in proportion to time, except that a short step gets STEP_MIN and the rest share what's left.
    const room = width - STEP_GAP * (parts.length - 1);
    let short = new Set();
    let perMs;
    for (;;) {
      const long = parts.filter((p) => !short.has(p));
      perMs = (room - short.size * STEP_MIN) / long.reduce((sum, p) => sum + (p.to - p.from), 0);
      const more = long.filter((p) => (p.to - p.from) * perMs < STEP_MIN);
      if (!more.length || more.length === long.length) break;
      short = new Set([...short, ...more]);
    }
    if (!(perMs >= MIN_PER_MS)) {
      // Too long for the width: draw at the least scale, wider than the panel, and let it scroll.
      perMs = MIN_PER_MS;
      short = new Set(parts.filter((p) => (p.to - p.from) * perMs < STEP_MIN));
    }
    for (const p of parts) p.perMs = short.has(p) ? STEP_MIN / (p.to - p.from) : perMs;
    const drawn = parts.reduce((sum, p) => sum + (p.to - p.from) * p.perMs, 0) + STEP_GAP * (parts.length - 1);
    width = Math.max(width, Math.ceil(drawn));
    const top = (multi ? STEP_LABEL : 0) + AXIS;
    const height = top + Math.max(...parts.map((p) => p.lanes)) * LANE;
    const svg = svgEl("svg", { width, height, viewBox: `0 0 ${width} ${height}`, class: "chart-svg timeline-svg" });

    let left = 0;
    parts.forEach((part, i) => {
      const span = (part.to - part.from) * part.perMs;
      const x = (t) => left + (t - part.from) * part.perMs;
      if (i) svgEl("line", { x1: left - STEP_GAP / 2, x2: left - STEP_GAP / 2, y1: 0, y2: height, class: "timeline-divider" }, svg);
      if (multi) {
        const label = svgEl("text", { x: left, y: 12, class: "chart-category-label timeline-step" }, svg);
        label.textContent = truncate(part.label, Math.max(0, span - 4), container);
      }
      // Seconds from the step's first node, along the top.
      const seconds = (part.to - part.from) / 1000;
      const { ticks } = niceScale(seconds, "duration", Math.max(1, Math.floor(span / 90)));
      for (const t of ticks) {
        if (t > seconds) break;
        const tx = left + t * 1000 * part.perMs;
        svgEl("line", { x1: tx, x2: tx, y1: top - 4, y2: height, class: "chart-gridline" }, svg);
        if (t === 0 && i && span < 40) continue;
        const tick = svgEl("text", { x: tx, y: top - 9, class: "chart-axis-label", "text-anchor": t ? "middle" : "start" }, svg);
        tick.textContent = t ? formatAxisDuration(t) : "0";
      }
      for (const node of part.nodes) {
        const bx = x(node.start);
        const bw = Math.max(2, x(node.until) - bx);
        const by = top + node.lane * LANE + (LANE - BAR) / 2;
        const running = node.end == null;
        const group = svgEl("g", { class: `chart-mark-group timeline-bar series-${series(node)}${running ? " is-running" : ""}` }, svg);
        svgEl("path", { d: roundedRect(bx, by, bw, BAR, BAR_RADIUS), class: "chart-mark" }, group);
        if (bw > 40 && !SERIES[node.type]?.startsWith("other")) {
          const name = svgEl("text", { x: bx + TEXT_PAD, y: by + BAR / 2, class: "timeline-name", "dominant-baseline": "central" }, group);
          name.textContent = truncate(node.name, bw - TEXT_PAD * 2, container);
        }
        group.addEventListener("pointermove", (event) => {
          group.classList.add("is-hover");
          const took = (node.until - node.start) / 1000;
          tooltip.show(event.clientX, event.clientY, node.name, [
            { value: formatDuration(took), label: running ? "so far" : node.status },
            { value: formatDuration((node.start - part.from) / 1000), label: `into ${part.label}` },
          ]);
        });
        group.addEventListener("pointerleave", () => {
          group.classList.remove("is-hover");
          tooltip.hide();
        });
        group.addEventListener("click", () => {
          tooltip.hide();
          reveal(node);
        });
      }
      left += span + STEP_GAP;
    });
    return svg;
  }

  function render(container) {
    const script = container.querySelector("script[type='application/json']");
    if (!script) return;
    const data = JSON.parse(script.textContent);
    if (hidingTests()) {
      data.nodes = data.nodes.filter((n) => !TESTS.has(n.type));
      data.steps = data.steps.filter((s) => data.nodes.some((n) => n.step === s.step));
    }
    if (!data.nodes.length) {
      // Every node was a test, and tests are hidden.
      container.querySelector("svg")?.remove();
      return;
    }
    // The server's clock, carried forward: a running bar grows to the server's now, not this machine's.
    const skew = Date.now() - data.now;
    // The new chart is drawn while the old one is still in place, then takes its place in one step. Removing the old
    // one first would leave the panel empty while draw() measures it, and Safari's scroll anchoring would then move
    // the page down by the chart's height each time a running bar grows.
    // A chart wider than its panel scrolls; one scrolled to its end stays there as running bars grow it.
    const paint = () => {
      const { scrollLeft } = container;
      const atEnd = container.scrollWidth - scrollLeft - container.clientWidth <= SLACK;
      const next = draw(container, data, Date.now() - skew);
      const old = container.querySelector("svg");
      if (old) old.replaceWith(next);
      else container.append(next);
      container.scrollLeft = atEnd && scrollLeft ? container.scrollWidth : scrollLeft;
    };
    paint();
    clearInterval(container.timelineTimer);
    if (data.nodes.some((n) => n.end == null)) {
      container.timelineTimer = setInterval(() => (container.isConnected ? paint() : clearInterval(container.timelineTimer)), 1000);
    }
  }

  const resized = new ResizeObserver((entries) => {
    for (const entry of entries) {
      const width = String(Math.round(entry.contentRect.width));
      if (entry.target.dataset.renderedWidth === width) continue;
      entry.target.dataset.renderedWidth = width;
      render(entry.target);
    }
  });

  function attach(root) {
    for (const chart of root.querySelectorAll(".timeline-chart")) resized.observe(chart);
    showChoice(root);
  }

  function showChoice(root) {
    // On the root, which no poll morphs, so the legend's Test key stays hidden with the tests.
    document.documentElement.toggleAttribute("data-hide-tests", hidingTests());
    for (const button of root.querySelectorAll(".timeline-tests")) {
      button.setAttribute("aria-pressed", String(hidingTests()));
      button.querySelector("span").textContent = hidingTests() ? "Show Tests" : "Hide Tests";
    }
  }

  document.addEventListener("click", (event) => {
    if (!event.target.closest(".timeline-tests")) return;
    localStorage.setItem(KEY, String(!hidingTests()));
    showChoice(document);
    for (const chart of document.querySelectorAll(".timeline-chart")) render(chart);
  });

  attach(document);
  // A poll morphs the panel in place and hands the chart its new data (morph.js).
  document.addEventListener("timeline:data", (event) => render(event.target));
  document.addEventListener("htmx:load", (event) => {
    if (event.target.id === "run-timeline") attach(event.target);
  });
})();
