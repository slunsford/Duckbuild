// The run page while it updates itself.
//
// The log starts scrolled to its end and stays pinned there as lines arrive, until someone scrolls up to read; scrolling
// back to the end pins it again.
//
// The results panel is swapped for a fresh copy as results come in, which would close whatever someone had opened. Each
// group and row has a data-key, so what someone opened or closed is remembered and put back on the new copy. A flight
// run's page ([data-live]) is swapped whole, so its log also goes back to where it was scrolled.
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

  // Swapping in a new progress bar would start its squares over, so the one on the page stays, takes the new one's
  // values, and the rest of the panel is replaced around it.
  document.addEventListener("htmx:oobBeforeSwap", (event) => {
    const { target: panel, fragment } = event.detail;
    if (panel.id !== "results") return;
    const bar = panel.querySelector(".result-progress");
    const fresh = fragment.querySelector(".result-progress");
    if (!bar || !fresh) return;
    event.detail.shouldSwap = false;
    for (const { name, value } of fresh.attributes) bar.setAttribute(name, value);
    bar.firstElementChild.style.width = fresh.firstElementChild.style.width;
    for (const node of [...panel.childNodes]) if (node !== bar) node.remove();
    const nodes = [...fresh.parentNode.childNodes];
    const at = nodes.indexOf(fresh);
    bar.before(...nodes.slice(0, at));
    bar.after(...nodes.slice(at + 1));
    htmx.process(panel);
    restore(panel);
  });

  document.addEventListener("htmx:load", (event) => {
    if (event.target.id === "results") restore(event.target);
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
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
