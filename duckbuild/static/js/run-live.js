// The run page while it updates itself.
//
// The log starts scrolled to its end and stays pinned there as lines arrive, until someone scrolls up to read; scrolling
// back to the end pins it again. Polls morph the page in place (morph.js), so the log, the results someone opened and
// the progress bar's squares all stay as they are; a log that arrives with a flight run's first poll is pinned then.
(() => {
  const SLACK = 8; // Pixels from the end that still count as at the end.
  const pinned = new WeakSet();

  function pin(log) {
    if (pinned.has(log)) return;
    pinned.add(log);
    let atEndNow = true;
    const atEnd = () => log.scrollHeight - log.scrollTop - log.clientHeight <= SLACK;
    const toEnd = () => {
      log.scrollTop = log.scrollHeight;
    };
    log.addEventListener("scroll", () => {
      atEndNow = atEnd();
    });
    new MutationObserver(() => {
      if (atEndNow) toEnd();
    }).observe(log, { childList: true, subtree: true, characterData: true });
    toEnd();
    // Styles and fonts can still change the box's size; scroll again once they're in.
    window.addEventListener("load", () => {
      if (atEndNow) toEnd();
    });
  }

  const pinAll = (root) => root.querySelectorAll(".run-log").forEach(pin);
  document.addEventListener("htmx:load", (event) => pinAll(event.target));
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => pinAll(document));
  else pinAll(document);
})();
