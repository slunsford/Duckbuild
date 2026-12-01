// The run page while it updates itself.
//
// The log starts scrolled to its end and stays pinned there as lines arrive, until someone scrolls up to read; scrolling
// back to the end pins it again.
//
// The results panel is swapped for a fresh copy as results come in, which would close whatever someone had opened. Each
// group and row has a data-key, so what someone opened or closed is remembered and put back on the new copy.
(() => {
  const SLACK = 8; // Pixels from the end that still count as at the end.

  function pin(log) {
    let pinned = true;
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
    toEnd();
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
      if (!details.closest("#results")) return;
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

  document.addEventListener("htmx:load", (event) => {
    if (event.target.id === "results") restore(event.target);
  });

  function init() {
    for (const log of document.querySelectorAll(".run-log")) pin(log);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
