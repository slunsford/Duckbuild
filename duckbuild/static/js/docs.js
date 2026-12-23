// Docs pages: the filter over a page's tables and lists, and the lineage graphs. A graph wider than its panel opens
// scrolled to the page's own node, and pointing at a node lights up its edges; the graphs are drawn when the site is
// built, so this only polishes them. The whole project's graph also opens over the full window, to pan and zoom.
(() => {
  // The filter: every word typed must appear in a row for it to stay. A table or list with nothing left hides, and so
  // does a panel with nothing left in it. `/` focuses the box and Escape clears it.
  const filter = document.querySelector("[data-docs-filter]");
  if (filter) {
    const input = filter.querySelector("input");
    const count = filter.querySelector(".filter-box-count");
    const empty = document.querySelector(".filter-box-empty");
    const clear = filter.querySelector(".filter-box-clear");
    const hint = filter.querySelector(".filter-box-hint");
    const rows = [...document.querySelectorAll("[data-filter-row]")];
    const groups = [...document.querySelectorAll("[data-filter-group]")].reverse(); // Inner groups first
    // What a row says, without the labels in it: "sources" would find every column with any.
    const words = (row) => {
      const copy = row.cloneNode(true);
      for (const label of copy.querySelectorAll("dt")) label.remove();
      return copy.textContent.toLowerCase().replace(/\s+/g, " ");
    };
    const text = new Map(rows.map((row) => [row, words(row)]));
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

  // A very long description on a card folds to its first lines, with a button for the rest. One only a little longer
  // than that is left whole, so there's always a good deal behind the button.
  const FOLD_OVER = 1.5;
  const fold = () => {
    for (const text of document.querySelectorAll("[data-fold]")) {
      text.classList.add("docs-folded");
      if (text.scrollHeight <= text.clientHeight * FOLD_OVER) {
        text.classList.remove("docs-folded");
        continue;
      }
      const button = document.createElement("button");
      button.type = "button";
      button.className = "docs-unfold";
      const set = (folded) => {
        text.classList.toggle("docs-folded", folded);
        button.textContent = folded ? "Show more" : "Show less";
        button.setAttribute("aria-expanded", String(!folded));
      };
      button.addEventListener("click", () => {
        const folded = !text.classList.contains("docs-folded");
        set(folded);
        // Folding from the end of a long one would leave the reader somewhere further down the page.
        if (folded) text.closest("li").scrollIntoView({ block: "nearest" });
      });
      // A link reached with Tab is never out of sight.
      text.addEventListener("focusin", () => set(false));
      set(true);
      text.after(button);
    }
  };
  if (document.readyState === "complete") fold();
  else window.addEventListener("load", fold);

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
    // The browser's own tooltip gives way to the app's (nav.js), which needs the whole name.
    for (const node of graph.querySelectorAll("[data-node]")) {
      const title = node.querySelector("title");
      const kind = node.querySelector(".graph-kind")?.textContent;
      node.setAttribute("aria-label", title.textContent);
      node.dataset.name = kind ? title.textContent.slice(0, -` (${kind})`.length) : title.textContent;
      title.remove();
    }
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

  // Full window: the graph's block moves into a dialog over the whole window, and back when that closes. There the
  // SVG's viewBox is what's in view: dragging or scrolling pans, and pinching, ⌘ or Ctrl with scrolling, or the
  // buttons zoom.
  const full = document.querySelector(".docs-graph-full");
  const opener = document.querySelector(".docs-graph-open");
  const svg = document.querySelector(".docs-lineage-page .docs-graph-svg");
  if (full && opener && svg) {
    const block = opener.closest(".docs-graph-block");
    const home = block.parentElement;
    const stage = svg.parentElement;
    const whole = svg.getAttribute("viewBox");
    const { width, height } = svg.viewBox.baseVal;
    const MARGIN = 24;
    const MAX_SCALE = 2.5;
    const clamp = (n, low, high) => Math.min(Math.max(n, low), high);
    // The point of the graph at the middle of the window, and pixels per unit of the graph.
    let x = 0;
    let y = 0;
    let scale = 1;
    let fitted = true; // Until it's panned or zoomed, resizing the window fits it again.

    const fitScale = () =>
      Math.max(0.01, Math.min(1, (stage.clientWidth - 2 * MARGIN) / width, (stage.clientHeight - 2 * MARGIN) / height));
    const show = () => {
      // The middle of the window stays on the graph, so it can't be lost off an edge.
      x = clamp(x, 0, width);
      y = clamp(y, 0, height);
      const w = stage.clientWidth / scale;
      const h = stage.clientHeight / scale;
      svg.setAttribute("viewBox", `${x - w / 2} ${y - h / 2} ${w} ${h}`);
    };
    const fit = () => {
      [x, y, scale, fitted] = [width / 2, height / 2, fitScale(), true];
      show();
    };
    const pan = (dx, dy) => {
      x -= dx / scale;
      y -= dy / scale;
      fitted = false;
      show();
    };
    // Zooms around a point in the window, which stays where it is; the middle unless one is given.
    const zoom = (factor, clientX, clientY) => {
      const box = stage.getBoundingClientRect();
      const dx = clientX === undefined ? 0 : clientX - box.left - box.width / 2;
      const dy = clientY === undefined ? 0 : clientY - box.top - box.height / 2;
      const next = clamp(scale * factor, fitScale(), MAX_SCALE);
      x += dx / scale - dx / next;
      y += dy / scale - dy / next;
      scale = next;
      fitted = false;
      show();
    };

    opener.hidden = false;
    opener.addEventListener("click", () => {
      full.append(block);
      full.showModal();
      full.focus(); // Rather than its first control, the color choice, which would show a focus ring.
      fit();
    });
    full.addEventListener("close", () => {
      svg.setAttribute("viewBox", whole);
      home.append(block);
      opener.focus();
    });
    new ResizeObserver(() => {
      if (full.open) (fitted ? fit : show)();
    }).observe(stage);

    const actions = { in: () => zoom(1.4), out: () => zoom(1 / 1.4), fit, close: () => full.close() };
    full.addEventListener("click", (event) => actions[event.target.closest("[data-zoom]")?.dataset.zoom]?.());
    full.addEventListener("keydown", (event) => {
      if (event.metaKey || event.ctrlKey || event.altKey || event.target.matches("input")) return;
      const act = {
        "+": actions.in, "=": actions.in, "-": actions.out, 0: fit,
        ArrowLeft: () => pan(80, 0), ArrowRight: () => pan(-80, 0), ArrowUp: () => pan(0, 80), ArrowDown: () => pan(0, -80),
      }[event.key];
      if (!act) return;
      event.preventDefault();
      act();
    });

    // One pointer drags; two pinch. A drag that ends on a node doesn't follow its link.
    const pointers = new Map();
    let start = null;
    let dragged = false;
    const spread = () => {
      const [a, b] = [...pointers.values()];
      return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2, size: Math.hypot(a.x - b.x, a.y - b.y) || 1 };
    };
    stage.addEventListener("pointerdown", (event) => {
      if (!full.open || event.button !== 0) return;
      if (!pointers.size) {
        start = { x: event.clientX, y: event.clientY };
        dragged = false;
      }
      pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    });
    stage.addEventListener("pointermove", (event) => {
      const last = pointers.get(event.pointerId);
      if (!last) return;
      if (!dragged) {
        if (pointers.size === 1 && Math.hypot(event.clientX - start.x, event.clientY - start.y) < 4) return;
        dragged = true;
        stage.classList.add("is-panning");
      }
      // Captured only once it's a drag, so a plain click still lands on its node.
      if (!stage.hasPointerCapture(event.pointerId)) stage.setPointerCapture(event.pointerId);
      const before = pointers.size === 2 && spread();
      pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (before) {
        const after = spread();
        pan(after.x - before.x, after.y - before.y);
        zoom(after.size / before.size, after.x, after.y);
      } else if (pointers.size === 1) {
        pan(event.clientX - last.x, event.clientY - last.y);
      }
    });
    const release = (event) => {
      pointers.delete(event.pointerId);
      if (!pointers.size) stage.classList.remove("is-panning");
    };
    addEventListener("pointerup", release);
    addEventListener("pointercancel", release);
    stage.addEventListener("dragstart", (event) => {
      if (full.open) event.preventDefault();
    });
    stage.addEventListener("click", (event) => {
      if (full.open && dragged && event.detail) event.preventDefault(); // A key press has no detail.
    }, true);

    stage.addEventListener("wheel", (event) => {
      if (!full.open) return;
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 16 : 1; // Firefox counts a mouse wheel in lines.
      if (event.ctrlKey || event.metaKey) {
        zoom(Math.exp(-clamp(event.deltaY * unit, -50, 50) * 0.01), event.clientX, event.clientY);
      } else {
        pan(-event.deltaX * unit, -event.deltaY * unit);
      }
    }, { passive: false });
    // Safari reports a trackpad pinch as its own gesture; on a touchscreen the pointers above have it covered.
    let pinch = 1;
    stage.addEventListener("gesturestart", (event) => {
      if (!full.open) return;
      event.preventDefault();
      pinch = event.scale;
    });
    stage.addEventListener("gesturechange", (event) => {
      if (!full.open) return;
      event.preventDefault();
      if (!pointers.size) zoom(event.scale / pinch, event.clientX, event.clientY);
      pinch = event.scale;
    });

    // Tabbing to a node out of view brings it to the middle.
    stage.addEventListener("focusin", (event) => {
      const node = event.target.closest("[data-node]");
      if (!full.open || !node?.matches(":focus-visible")) return;
      const a = node.getBoundingClientRect();
      const b = stage.getBoundingClientRect();
      if (a.left >= b.left && a.right <= b.right && a.top >= b.top && a.bottom <= b.bottom) return;
      pan((b.left + b.right - a.left - a.right) / 2, (b.top + b.bottom - a.top - a.bottom) / 2);
    });
  }
})();
