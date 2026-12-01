// The sidebar's collapse toggle, and the scrolling tab strips (which work without this; it only polishes them).
(() => {
  // Transitions are held off while the page loads (base.css), so nothing animates in from the browser's default
  // colors. They come back once it has loaded and painted.
  const loaded = () => requestAnimationFrame(() => document.documentElement.classList.remove("is-loading"));
  if (document.readyState === "complete") loaded();
  else window.addEventListener("load", loaded, { once: true });

  // Collapse the sidebar to a rail of icons, or expand it. A cookie keeps the choice, so the server renders the
  // page that way next time and nothing jumps on load.
  document.addEventListener("click", (event) => {
    if (!event.target.closest("[data-rail-toggle]")) return;
    const root = document.documentElement;
    root.classList.add("rail-animating");
    const rail = root.classList.toggle("rail");
    clearTimeout(root.railTimer);
    root.railTimer = setTimeout(() => root.classList.remove("rail-animating"), 300);
    document.cookie = `duckbuild_rail=${rail ? 1 : 0}; path=/; max-age=31536000; samesite=lax`;
  });

  // In the rail, where the labels are hidden, hovering or focusing an item shows its name in a tip beside the rail.
  // One tip is reused, fixed to the viewport so the sidebar's clipping doesn't cut it off.
  const tip = document.createElement("div");
  tip.className = "rail-tip";
  tip.setAttribute("aria-hidden", "true");

  function railShown() {
    const sidebar = document.querySelector(".sidebar");
    return sidebar && sidebar.offsetWidth > 0 && sidebar.offsetWidth < 80;
  }

  function showTip(event) {
    const item = event.target.closest?.(".sidebar [data-tip]");
    if (!item || !railShown() || item.closest("details[open]")) return hideTip();
    if (!tip.isConnected) document.body.append(tip);
    const box = item.getBoundingClientRect();
    tip.textContent = item.dataset.tip;
    tip.style.left = `${box.right + 10}px`;
    tip.style.top = `${box.top + box.height / 2}px`;
    tip.classList.add("is-shown");
  }

  function hideTip() {
    tip.classList.remove("is-shown");
  }

  document.addEventListener("pointerover", showTip);
  document.addEventListener("focusin", (event) => {
    if (event.target.matches(":focus-visible")) showTip(event);
  });
  document.addEventListener("pointerout", (event) => {
    if (!event.relatedTarget?.closest?.(".sidebar [data-tip]")) hideTip();
  });
  document.addEventListener("focusout", hideTip);
  document.addEventListener("click", hideTip);

  // Tab strips scroll sideways when they don't fit. Bring the current tab into view, and fade whichever edge has
  // more tabs past it, so it's clear there's more to scroll to.
  const strips = ".tabs, .filter-bar";

  function updateEdges(strip) {
    const max = strip.scrollWidth - strip.clientWidth;
    strip.classList.toggle("has-more-before", strip.scrollLeft > 1);
    strip.classList.toggle("has-more-after", strip.scrollLeft < max - 1);
  }

  function setUp(root) {
    for (const strip of root.querySelectorAll(strips)) {
      if (strip.dataset.stripReady) continue;
      strip.dataset.stripReady = "";
      const current = strip.querySelector('[aria-current="page"]');
      if (current && strip.scrollWidth > strip.clientWidth) {
        const left = current.offsetLeft - (strip.clientWidth - current.offsetWidth) / 2;
        strip.scrollLeft = Math.max(0, left);
      }
      updateEdges(strip);
      strip.addEventListener("scroll", () => updateEdges(strip), { passive: true });
      new ResizeObserver(() => updateEdges(strip)).observe(strip);
    }
  }

  document.addEventListener("DOMContentLoaded", () => setUp(document));
  document.addEventListener("htmx:afterSettle", (event) => setUp(event.target));
})();
