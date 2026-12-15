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

  // Settings and a docs site have their own links, which the section's own icon (in the rail or the tab bar) opens and
  // closes, rather than reloading the page. On a wide screen they're pinned open until they're folded away, and folded,
  // they show over the page while the pointer is on the icon (peek). Elsewhere they start closed, and tapping outside
  // them (the scrim) or Escape closes them too.
  const root = document.documentElement;
  const wide = matchMedia("(width >= 64rem)");
  const drawerOpen = () => root.classList.contains("drawer-open");
  const linksOpen = () => (wide.matches ? !root.classList.contains("section-folded") : drawerOpen());
  const toggles = () => [...document.querySelectorAll("[data-drawer-toggle]")];

  function linksChanged() {
    for (const toggle of toggles()) toggle.setAttribute("aria-expanded", String(linksOpen()));
    for (const pin of document.querySelectorAll("[data-section-pin]")) {
      pin.ariaLabel = pin.title = linksOpen() ? "Unpin" : "Pin";
    }
    if (linksOpen()) showCurrent();
  }

  // The page moves only while this is set, not as the page loads or the window resizes.
  function animateSection() {
    root.classList.remove("section-opening", "section-from-expanded");
    root.classList.add("section-animating");
    clearTimeout(root.sectionTimer);
    root.sectionTimer = setTimeout(() => root.classList.remove("section-animating"), 350);
  }

  function setDrawer(open) {
    if (open !== drawerOpen()) animateSection();
    root.classList.toggle("drawer-open", open);
    linksChanged();
  }

  // A cookie keeps the choice, apart from the sidebar's, so the server renders the page that way next time. Pinned from
  // a peek, the links stay where they are and the page moves over; folded with the pointer still on the icon, they
  // don't peek until it has left.
  function setColumn(open) {
    animateSection();
    setPeek(null);
    peekHeld = !open && Boolean(document.querySelector(`${icon}:hover`));
    root.classList.toggle("section-folded", !open);
    document.cookie = `duckbuild_section=${open ? 1 : 0}; path=/; max-age=31536000; samesite=lax`;
    linksChanged();
  }

  document.addEventListener("click", (event) => {
    if (event.target.closest("[data-drawer-toggle]")) {
      if (event.metaKey || event.ctrlKey || event.shiftKey) return;
      event.preventDefault();
      (wide.matches ? setColumn : setDrawer)(!linksOpen());
    } else if (event.target.closest("[data-section-pin]")) setColumn(!linksOpen());
    else if (event.target.closest("[data-drawer-close]")) setDrawer(false);
    else if (leavesSheet(event)) {
      // Leaving for a page without the section, a phone's open sheet slides closed over that page: it takes a copy of
      // the sheet as it stands.
      const sheet = document.getElementById("section-nav");
      const copy = sheet.cloneNode(true);
      copy.removeAttribute("id");
      const scroll = sheet.querySelector(".section-nav-body")?.scrollTop || 0;
      try {
        sessionStorage.setItem("duckbuild_drawer_leave", JSON.stringify({ html: copy.outerHTML, scroll }));
      } catch {
        // Too big to keep: the sheet is just gone on the next page.
      }
    } else if (event.target.closest("[data-drawer-arrive]")) {
      if (event.metaKey || event.ctrlKey || event.shiftKey) return;
      // With the links open, how tall they are, so the phone's sheet can grow or shrink from there; and so switching
      // back here later can grow or shrink to it (drawer-early.js).
      const height = drawerOpen() && document.getElementById("section-nav").offsetHeight;
      sessionStorage.setItem("duckbuild_drawer_arrive", height ? `open:${height}` : "1");
      if (height && root.dataset.sectionNav) {
        sessionStorage.setItem(`duckbuild_sheet_height:${root.dataset.sectionNav}`, String(height));
      }
    }
  });
  const phone = matchMedia("(width < 40rem), (width < 64rem) and (height < 40rem)");
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  function leavesSheet(event) {
    const link = event.target.closest(".tab-bar a");
    if (!link || link.matches("[data-drawer-arrive], [data-drawer-toggle]")) return false;
    return phone.matches && drawerOpen() && !still.matches && !(event.metaKey || event.ctrlKey || event.shiftKey);
  }

  // The peek: a section's links over the page, from its icon in the sidebar of a wide screen. The section's own icon
  // peeks them while they're folded away; elsewhere, Settings' icon peeks Settings' links beside the rail or the
  // expanded sidebar (base.html), after a longer wait, since it's mostly clicked to go there. Shown a moment after the pointer comes onto the icon, so passing over it on
  // the way elsewhere doesn't flash it, and kept a moment after it leaves the icon or the links, so it can cross the
  // rail to them.
  const icons = ".sidebar [data-drawer-toggle], .sidebar [data-peek]";
  const icon = ".sidebar [data-drawer-toggle]";
  let peekTimer;
  let peekHeld = false; // Just folded with the pointer still on the icon: no peek until it leaves.
  let peeked = null;
  const peeking = () => Boolean(peeked);
  function cardFor(item) {
    if (item.matches(icon)) return root.classList.contains("section-folded") ? document.getElementById("section-nav") : null;
    return document.getElementById(item.dataset.peek);
  }
  function setPeek(card) {
    clearTimeout(peekTimer);
    peeked?.classList.remove("is-peeking");
    peeked = card || null;
    if (peeked) {
      peeked.classList.add("is-peeking");
      hideTip();
    }
  }
  const unpeekSoon = () => {
    clearTimeout(peekTimer);
    if (peeked) peekTimer = setTimeout(setPeek, 300, null);
  };
  document.addEventListener("pointerover", (event) => {
    if (event.pointerType === "touch" || !wide.matches) return;
    const over = event.target.closest?.(`${icons}, .section-nav`);
    if (!over) return;
    if (over.matches(".section-nav")) {
      if (over === peeked) clearTimeout(peekTimer);
      return;
    }
    const card = over.matches(icon) && peekHeld ? null : cardFor(over);
    if (!card) return unpeekSoon();
    clearTimeout(peekTimer);
    if (card !== peeked) peekTimer = setTimeout(setPeek, over.matches(icon) ? 80 : 350, card);
  });
  // A picker in the section's links, opened from the keyboard, shows them while it's open (picker.js).
  document.addEventListener("section-links", (event) => {
    const { open } = event.detail;
    if (!wide.matches) setDrawer(open);
    else setPeek(open && root.classList.contains("section-folded") ? document.getElementById("section-nav") : null);
  });
  document.addEventListener("pointerout", (event) => {
    const from = event.target.closest?.(`${icons}, .section-nav`);
    if (!from || event.relatedTarget?.closest?.(`${icons}, .section-nav`)) return;
    if (from.matches(icon)) peekHeld = false;
    clearTimeout(peekTimer);
    unpeekSoon();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && peeking()) {
      setPeek(null);
      peekHeld = true;
    } else if (event.key === "Escape" && drawerOpen()) {
      setDrawer(false);
      toggles().find((toggle) => toggle.offsetParent)?.focus({ preventScroll: true });
    }
  });
  // The page last shown, so a reload of it isn't taken for arriving from the page before (web/section_motion.py).
  document.cookie = `duckbuild_page=${encodeURIComponent(decodeURIComponent(location.pathname))}; path=/; samesite=lax`;

  // Arriving from the section's icon, drawer-early.js has opened the links already.
  linksChanged();

  // Arriving from a section with its sheet open (leavesSheet), the copy of it slides closed, with its scrim, and goes.
  const left = sessionStorage.getItem("duckbuild_drawer_leave");
  sessionStorage.removeItem("duckbuild_drawer_leave");
  if (left && phone.matches && !document.getElementById("section-nav")) {
    const { html, scroll } = JSON.parse(left);
    const scrim = document.createElement("div");
    scrim.className = "drawer-scrim drawer-leaving";
    document.body.insertAdjacentHTML("beforeend", html);
    const sheet = document.body.lastElementChild;
    sheet.classList.add("drawer-leaving");
    sheet.setAttribute("aria-hidden", "true");
    sheet.inert = true;
    sheet.before(scrim);
    const body = sheet.querySelector(".section-nav-body");
    if (body) body.scrollTop = scroll;
    // Gone once it has slid away, or soon after if the animation never ends (a tab opened in the background).
    const done = () => {
      sheet.remove();
      scrim.remove();
    };
    sheet.addEventListener("animationend", done, { once: true });
    setTimeout(done, 1000);
  }

  // Coming back to a page from the history, the drawer is shut.
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) setDrawer(false);
  });
  // Grown wide enough to pin the links, there's no drawer left to hold the page still for; narrowed, nothing to peek.
  wide.addEventListener("change", () => {
    setDrawer(false);
    setPeek(null);
  });

  // The section's links scroll in the sidebar's middle, or in the drawer. Going from page to page in the same
  // section keeps where they were scrolled to; otherwise, and if the current page would be out of sight, it's
  // brought to the middle.
  function scroller() {
    const body = document.querySelector("#section-nav .section-nav-body");
    if (body && body.scrollHeight > body.clientHeight && getComputedStyle(body).overflowY !== "visible") return body;
    return document.querySelector(".sidebar-middle");
  }

  function showCurrent() {
    const box = scroller();
    const current = document.querySelector('#section-nav [aria-current="page"]');
    if (!box || !current || !current.offsetParent) return;
    const top = current.getBoundingClientRect().top - box.getBoundingClientRect().top;
    // Its bottom padding is left out: on a phone that part is under the tab bar.
    const height = box.clientHeight - parseFloat(getComputedStyle(box).paddingBottom);
    if (top < 0 || top + current.offsetHeight > height) {
      box.scrollTop += top - (height - current.offsetHeight) / 2;
    }
  }

  const scrollKey = () => {
    const nav = document.getElementById("section-nav");
    return `duckbuild_section_scroll:${nav?.dataset.scrollKey ?? nav?.querySelector(".section-nav-title")?.textContent}`;
  };
  document.addEventListener("DOMContentLoaded", () => {
    if (!document.getElementById("section-nav")) return;
    const box = scroller();
    const saved = sessionStorage.getItem(scrollKey());
    if (box && saved) box.scrollTop = Number(saved);
    showCurrent();
  });
  window.addEventListener("pagehide", () => {
    const box = document.getElementById("section-nav") && scroller();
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

  // Not for a section's own icon on a wide screen, where its links show beside it instead, pinned or peeking.
  function showTip(event) {
    const item = event.target.closest?.(".sidebar [data-tip]");
    if (!item || !railShown() || item.closest("details[open]")) return hideTip();
    if (wide.matches && item.matches("[data-drawer-toggle]")) return hideTip();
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

  // In a docs site's links and lineage graphs, and a run's command in a list, hovering or focusing a name that's cut
  // short shows all of it, over the name itself. So does a graph's node drawn too small to read.
  const nameTip = document.createElement("div");
  nameTip.className = "name-tip";
  nameTip.setAttribute("aria-hidden", "true");
  let nameTimer;

  // A graph's name is drawn in its tip as SVG text at the same scale: browsers space and shape the system font
  // differently in HTML, so it would look bigger than the name under it. Returns how wide it came out.
  function drawName(name, style, scale) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const text = document.createElementNS("http://www.w3.org/2000/svg", "text");
    text.textContent = name;
    for (const key of ["fontFamily", "fontSize", "fontWeight", "fill"]) text.style[key] = style[key];
    svg.style.display = "block";
    svg.append(text);
    nameTip.replaceChildren(svg);
    const size = (x, y, width, height) => {
      svg.setAttribute("viewBox", `${x} ${y} ${width} ${height}`);
      svg.setAttribute("width", width * scale);
      svg.setAttribute("height", height * scale);
    };
    size(0, 0, 100, 100); // At its scale first, which is what it's measured at.
    const { x, y, width, height } = text.getBBox();
    size(x, y, width, height);
    return width * scale;
  }

  function showName(link) {
    if (!link.isConnected) return;
    const drawn = link.querySelector(".graph-title"); // A graph's node; its name is SVG text.
    const readable = 0.5; // A graph drawn smaller than this has names too small to read, so they show at full size.
    const scale = drawn ? drawn.getScreenCTM().a : 1;
    const name = drawn ? link.dataset.name : link.textContent;
    if (drawn ? drawn.textContent === name && scale >= readable : link.scrollWidth <= link.clientWidth) return;
    // A modal dialog covers the rest of the page, so the tip for a name in one goes in it too.
    const layer = link.closest("dialog") ?? document.body;
    if (nameTip.parentElement !== layer) layer.append(nameTip);
    const box = (drawn ?? link).getBoundingClientRect();
    const style = getComputedStyle(drawn ?? link);
    let left = box.left;
    if (drawn) {
      for (const key of ["fontFamily", "fontSize", "fontWeight"]) nameTip.style[key] = "";
      left = Math.max(8, Math.min(left, innerWidth - drawName(name, style, scale < readable ? 1 : scale) - 16));
    } else {
      nameTip.textContent = name;
      for (const key of ["fontFamily", "fontSize", "fontWeight"]) nameTip.style[key] = style[key];
      left += parseFloat(style.paddingLeft);
    }
    // Over a node, the tip's padding stays in the gap between the name and the stripe on its left.
    nameTip.style.setProperty("--name-tip-inset", drawn ? `${4 * scale}px` : "");
    nameTip.style.setProperty("--name-left", `${left}px`);
    nameTip.style.setProperty("--name-middle", `${box.top + box.height / 2}px`);
    nameTip.classList.toggle("is-drawn", Boolean(drawn));
    nameTip.classList.add("is-shown");
  }

  function hideName() {
    clearTimeout(nameTimer);
    nameTip.classList.remove("is-shown");
  }

  // A moment's wait, so sweeping the pointer down the list doesn't flash every name.
  function queueName(event) {
    hideName();
    const link = event.target.closest?.(".docs-leaf, .graph-node, .run-command");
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
  // Scrolling, or panning and zooming a graph, moves the name from under its tip. One still waiting is placed when it
  // shows, so it can stay.
  for (const type of ["scroll", "wheel", "gesturechange", "keydown"]) {
    document.addEventListener(type, () => nameTip.classList.remove("is-shown"), { capture: true, passive: true });
  }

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
  // window (a phone's sheet) goes off it instead, with no fade there.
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
