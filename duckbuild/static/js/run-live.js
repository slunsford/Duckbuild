// The run page while it updates itself.
//
// The log starts scrolled to its end and stays pinned there as lines arrive, until someone scrolls up to read; scrolling
// back to the end pins it again.
//
// The results panel is swapped for a fresh copy as results come in, which would close whatever someone had opened. Each
// group and row has a data-key, so what someone opened or closed is remembered and put back on the new copy. A flight
// run's page ([data-live]) is swapped whole, so its log also goes back to where it was scrolled. The progress bar grows
// from where it was, and its squares keep flowing rather than starting over.
(() => {
  const SLACK = 8; // Pixels from the end that still count as at the end.

  function pin(log, from) {
    let pinned = !from || from.pinned;
    const atEnd = () => log.scrollHeight - log.scrollTop - log.clientHeight <= SLACK;
    const toEnd = () => {
      log.scrollTop = log.scrollHeight;
    };
    log.addEventListener("scroll", () => {
      pinned = atEnd();
    });
    new MutationObserver(() => {
      if (pinned) toEnd();
    }).observe(log, { childList: true, subtree: true, characterData: true });
    if (pinned) toEnd();
    else log.scrollTop = from.top;
    log.scrollLeft = from ? from.left : 0;
    // Styles and fonts can still change the box's size; scroll again once they're in.
    window.addEventListener("load", () => {
      if (pinned) toEnd();
    });
  }

  const chosen = new Map(); // data-key → open, for what someone toggled themselves.

  document.addEventListener(
    "toggle",
    (event) => {
      const details = event.target;
      if (!(details instanceof HTMLDetailsElement) || !details.dataset.key) return;
      if (!details.closest("#results, [data-live]")) return;
      chosen.set(details.dataset.key, details.open);
    },
    true,
  );

  function restore(panel) {
    for (const details of panel.querySelectorAll("details[data-key]")) {
      const open = chosen.get(details.dataset.key);
      if (open !== undefined && details.open !== open) details.open = open;
    }
  }

  let width = 0; // The progress bar's, in percent, on the latest copy of the panel.

  function flow(panel) {
    const bar = panel.querySelector(".result-progress > span");
    const from = width;
    width = bar ? parseFloat(bar.style.width) : 0;
    if (!bar) return;
    // Every copy's animation counts from the same moment, so a new one carries on from the last.
    for (const animation of bar.getAnimations({ subtree: true })) animation.startTime = 0;
    if (from && width > from && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      bar.animate([{ width: `${from}%` }, { width: `${width}%` }], { duration: 900, easing: "ease-out" });
    }
  }

  document.addEventListener("htmx:load", (event) => {
    if (event.target.id === "results") {
      restore(event.target);
      flow(event.target);
    }
    if (event.target.matches("[data-live]")) {
      restore(event.target);
      for (const log of event.target.querySelectorAll(".run-log")) pin(log, scrolled);
    }
  });

  let scrolled; // Where the log was before its page's latest swap.
  document.addEventListener("htmx:beforeSwap", (event) => {
    const log = event.target.matches("[data-live]") && event.target.querySelector(".run-log");
    if (!log) return;
    const pinned = log.scrollHeight - log.scrollTop - log.clientHeight <= SLACK;
    scrolled = { pinned, top: log.scrollTop, left: log.scrollLeft };
  });

  function init() {
    for (const log of document.querySelectorAll(".run-log")) pin(log);
    const results = document.getElementById("results");
    if (results) flow(results);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
