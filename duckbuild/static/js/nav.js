// The sidebar's collapse toggle, the drawer of a section's links (Settings, a docs site), and the scrolling tab
// strips (which work without this; it only polishes them).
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

  // Settings and a docs site put their links in a drawer where the sidebar is a rail or there's none: the menu
  // button opens it; its ×, the scrim, Escape or following a link closes it.
  const root = document.documentElement;

  function setDrawer(open) {
    root.classList.toggle("drawer-open", open);
    for (const button of document.querySelectorAll("[data-drawer-toggle]")) {
      button.setAttribute("aria-expanded", String(open));
    }
    if (open) {
      showCurrent();
      document.querySelector(".section-nav-close")?.focus({ preventScroll: true });
    }
  }

  // Where there's a drawer (its menu button shows), tapping the current section's own icon (Docs or Settings, in the
  // rail or the tab bar) opens it too, rather than reloading the page.
  const drawerShown = () => [...document.querySelectorAll("[data-drawer-toggle]")].some((b) => b.offsetParent);

  document.addEventListener("click", (event) => {
    const section = event.target.closest('.has-section :is(.site-nav, .tab-bar) > a[aria-current="page"]');
    if (section && drawerShown() && !event.metaKey && !event.ctrlKey && !event.shiftKey) {
      event.preventDefault();
      setDrawer(true);
    } else if (event.target.closest("[data-drawer-toggle]")) setDrawer(!root.classList.contains("drawer-open"));
    else if (event.target.closest("[data-drawer-close]")) setDrawer(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && root.classList.contains("drawer-open")) {
      setDrawer(false);
      document.querySelector("[data-drawer-toggle]:not([hidden])")?.focus({ preventScroll: true });
    }
  });
  // The page last shown, so a reload of it isn't taken for arriving from the page before (web/section_motion.py).
  document.cookie = `duckbuild_page=${encodeURIComponent(decodeURIComponent(location.pathname))}; path=/; samesite=lax`;

  // Coming back to a page from the history, the drawer is shut.
  window.addEventListener("pageshow", () => setDrawer(false));
  // Grown wide enough to pin the links, there's no drawer left to hold the page still for.
  window.addEventListener("resize", () => {
    if (root.classList.contains("drawer-open") && !drawerShown()) setDrawer(false);
  });

  // The section's links scroll in the sidebar's middle, or in the drawer. Going from page to page in the same
  // section keeps where they were scrolled to; otherwise, and if the current page would be out of sight, it's
  // brought to the middle.
  function scroller() {
    const body = document.querySelector(".section-nav-body");
    if (body && body.scrollHeight > body.clientHeight && getComputedStyle(body).overflowY !== "visible") return body;
    return document.querySelector(".sidebar-middle");
  }

  function showCurrent() {
    const box = scroller();
    const current = document.querySelector('.section-nav [aria-current="page"]');
    if (!box || !current || !current.offsetParent) return;
    const top = current.getBoundingClientRect().top - box.getBoundingClientRect().top;
    if (top < 0 || top + current.offsetHeight > box.clientHeight) {
      box.scrollTop += top - (box.clientHeight - current.offsetHeight) / 2;
    }
  }

  const scrollKey = () => `duckbuild_section_scroll:${document.querySelector(".section-nav-title")?.textContent}`;
  document.addEventListener("DOMContentLoaded", () => {
    if (!document.querySelector(".section-nav")) return;
    const box = scroller();
    const saved = sessionStorage.getItem(scrollKey());
    if (box && saved) box.scrollTop = Number(saved);
    showCurrent();
  });
  window.addEventListener("pagehide", () => {
    const box = document.querySelector(".section-nav") && scroller();
    if (box) sessionStorage.setItem(scrollKey(), String(box.scrollTop));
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

  // In a docs site's links, hovering or focusing a name that's cut short shows all of it, over the name itself.
  const nameTip = document.createElement("div");
  nameTip.className = "name-tip";
  nameTip.setAttribute("aria-hidden", "true");
  let nameTimer;

  function showName(link) {
    if (!link.isConnected || link.scrollWidth <= link.clientWidth) return;
    if (!nameTip.isConnected) document.body.append(nameTip);
    const box = link.getBoundingClientRect();
    const style = getComputedStyle(link);
    nameTip.textContent = link.textContent;
    nameTip.style.fontWeight = style.fontWeight;
    nameTip.style.setProperty("--name-left", `${box.left + parseFloat(style.paddingLeft)}px`);
    nameTip.style.setProperty("--name-middle", `${box.top + box.height / 2}px`);
    nameTip.classList.add("is-shown");
  }

  function hideName() {
    clearTimeout(nameTimer);
    nameTip.classList.remove("is-shown");
  }

  // A moment's wait, so sweeping the pointer down the list doesn't flash every name.
  function queueName(event) {
    hideName();
    const link = event.target.closest?.(".docs-leaf");
    if (link) nameTimer = setTimeout(showName, 80, link);
  }

  document.addEventListener("pointerover", (event) => {
    if (event.pointerType !== "touch") queueName(event);
  });
  document.addEventListener("focusin", (event) => {
    if (event.target.matches(":focus-visible")) queueName(event);
  });
  document.documentElement.addEventListener("pointerleave", hideName);
  document.addEventListener("focusout", hideName);
  document.addEventListener("pointerdown", hideName);
  // Scrolling moves the name from under its tip. One still waiting is placed when it shows, so it can stay.
  document.addEventListener("scroll", () => nameTip.classList.remove("is-shown"), { capture: true, passive: true });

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

  // The sidebar's scrolling lists fade at an end while there's more past it. One that runs to the bottom of the
  // window (the pinned column, a phone's drawer) goes off it instead, with no fade there.
  function updateEnds(list) {
    const max = list.scrollHeight - list.clientHeight;
    const toEdge = list.getBoundingClientRect().bottom >= window.innerHeight - 1;
    list.classList.toggle("has-more-before", list.scrollTop > 1);
    list.classList.toggle("has-more-after", !toEdge && list.scrollTop < max - 1);
  }

  document.addEventListener("DOMContentLoaded", () => {
    for (const list of document.querySelectorAll(".sidebar-middle, .section-nav-body")) {
      const update = () => updateEnds(list);
      update();
      list.addEventListener("scroll", update, { passive: true });
      // Its height changes with the window, and its contents' as folders open and close.
      const sizes = new ResizeObserver(update);
      sizes.observe(list);
      for (const child of list.children) sizes.observe(child);
      list.addEventListener("toggle", update, true);
      window.addEventListener("resize", update);
    }
  });
})();
