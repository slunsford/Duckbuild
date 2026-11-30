// Docs pages: the filter over a page's tables and lists, and the lineage graphs. A graph wider than its panel opens
// scrolled to the page's own node, and pointing at a node lights up its edges; the graphs are drawn when the site is
// built, so this only polishes them.
(() => {
  // The filter: every word typed must appear in a row for it to stay. A table or list with nothing left hides, and so
  // does a panel with nothing left in it. `/` focuses the box and Escape clears it.
  const filter = document.querySelector("[data-docs-filter]");
  if (filter) {
    const input = filter.querySelector("input");
    const count = filter.querySelector(".docs-filter-count");
    const empty = document.querySelector(".docs-filter-empty");
    const clear = filter.querySelector(".docs-filter-clear");
    const hint = filter.querySelector(".docs-filter-hint");
    const rows = [...document.querySelectorAll("[data-filter-row]")];
    const groups = [...document.querySelectorAll("[data-filter-group]")].reverse(); // Inner groups first
    const text = new Map(rows.map((row) => [row, row.textContent.toLowerCase().replace(/\s+/g, " ")]));
    const apply = () => {
      const words = input.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      let shown = 0;
      for (const row of rows) {
        const match = words.every((w) => text.get(row).includes(w));
        row.hidden = !match;
        shown += match;
      }
      for (const group of groups) {
        group.hidden = words.length > 0 && !group.querySelector("[data-filter-row]:not([hidden])");
      }
      count.textContent = words.length ? `${shown} of ${rows.length}` : "";
      // The `/` hint until there's something typed, then the × that clears it, in the same place.
      clear.hidden = !input.value;
      hint.hidden = Boolean(input.value);
      empty.hidden = !words.length || shown > 0;
    };
    filter.hidden = false;
    clear.addEventListener("click", () => {
      input.value = "";
      apply();
      input.focus();
    });
    input.addEventListener("input", apply);
    input.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && input.value) {
        event.preventDefault();
        input.value = "";
        apply();
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "/" || event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.target.closest?.("input, textarea, select, [contenteditable]") || document.querySelector("dialog[open]")) return;
      event.preventDefault();
      input.focus();
      input.select();
    });
  }

  // Coloring by status or layer: the checked button does the work in CSS; this remembers the choice for every graph.
  document.addEventListener("change", (event) => {
    const radio = event.target.closest?.('.docs-graph-color input[type="radio"]');
    if (!radio) return;
    document.cookie = `duckbuild_graph_color=${radio.value}; path=/; max-age=31536000; samesite=lax`;
  });

  for (const graph of document.querySelectorAll(".docs-graph")) {
    // After the stylesheet has laid the page out; before then the graph isn't wider than anything yet.
    const center = () => {
      const svg = graph.querySelector("svg");
      const x = Number(graph.dataset.focusX) * (svg.getBoundingClientRect().width / svg.viewBox.baseVal.width);
      if (x && graph.scrollWidth > graph.clientWidth) graph.scrollLeft = x - graph.clientWidth / 2;
    };
    if (document.readyState === "complete") center();
    else addEventListener("load", center, { once: true });
    let lit = [];
    const light = (node) => {
      for (const el of lit) el.classList.remove("is-lit");
      lit = [];
      if (!node) return;
      const id = node.dataset.node;
      lit = [node, ...graph.querySelectorAll(`[data-from="${id}"], [data-to="${id}"]`)];
      for (const el of lit) el.classList.add("is-lit");
    };
    graph.addEventListener("pointerover", (event) => light(event.target.closest("[data-node]")));
    graph.addEventListener("pointerleave", () => light(null));
  }
})();
