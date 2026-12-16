// The run page while it updates itself.
//
// Its tabs (Overview, Timeline, Log, Artifacts) switch on the page, so the live updates reach every tab, and the address
// keeps the tab (#log), so a reload or a link opens it.
//
// The log starts scrolled to its end and stays pinned there as lines arrive, until someone scrolls up to read; scrolling
// back to the end pins it again, and a pinned log is at its end whenever its tab is shown. Polls morph the page in place
// (morph.js), so the log, the results someone opened and the progress bar's squares all stay as they are; a log that
// arrives with a flight run's first poll is pinned then.
(() => {
  const SLACK = 8; // Pixels from the end that still count as at the end.
  const pinned = new WeakMap(); // log → whether it's pinned to its end.

  function toEnd(log) {
    log.scrollTop = log.scrollHeight;
  }

  function pin(log) {
    if (pinned.has(log)) return;
    pinned.set(log, true);
    log.addEventListener("scroll", () => {
      // A hidden log has no size, so its scroll events say nothing about where someone left it.
      if (log.clientHeight) pinned.set(log, log.scrollHeight - log.scrollTop - log.clientHeight <= SLACK);
    });
    new MutationObserver(() => {
      if (pinned.get(log)) toEnd(log);
    }).observe(log, { childList: true, subtree: true, characterData: true });
    toEnd(log);
    // Styles and fonts can still change the box's size; scroll again once they're in.
    window.addEventListener("load", () => {
      if (pinned.get(log)) toEnd(log);
    });
  }

  const pinAll = (root) => root.querySelectorAll(".run-log").forEach(pin);
  document.addEventListener("htmx:load", (event) => pinAll(event.target));

  function showTab(name, remember) {
    const tabs = document.querySelector(".run-tabs");
    if (!tabs) return;
    const link = tabs.querySelector(`a[data-tab="${CSS.escape(name)}"]`) || tabs.querySelector("a[data-tab]");
    const shown = link.dataset.tab;
    for (const a of tabs.querySelectorAll("a[data-tab]")) {
      if (a === link) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    }
    for (const panel of document.querySelectorAll("[data-tab-panel]")) panel.hidden = panel.dataset.tabPanel !== shown;
    if (remember) history.replaceState(history.state, "", shown === "overview" ? location.pathname + location.search : `#${shown}`);
    for (const log of document.querySelectorAll(`[data-tab-panel="${shown}"] .run-log`)) {
      if (pinned.get(log)) toEnd(log);
    }
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest(".run-tabs a[data-tab]");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    showTab(link.dataset.tab, true);
  });
  window.addEventListener("hashchange", () => showTab(location.hash.slice(1), false));

  function init() {
    showTab(location.hash.slice(1), false);
    pinAll(document);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
