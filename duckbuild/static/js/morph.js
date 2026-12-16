// Polled regions morph their fresh copy into the page (Idiomorph's htmx extension, hx-ext="morph" on the body,
// hx-swap="morph" or hx-swap-oob="morph" where they poll): only what differs changes, so nothing redraws and
// nothing restarts. These rules keep what the page did after it loaded:
//
// - A section someone opened or closed (<details>) stays as they left it; the server's copy can't know.
// - Content the page fetched itself, such as a result's details once opened, is marked data-morph="keep".
// - A time relative-time.js wrote as "5 minutes ago" keeps its text while it's the same moment.
// - A run's timeline keeps its chart, drawn by timeline.js, and takes the new data instead.
(() => {
  const callbacks = Idiomorph.defaults.callbacks;

  callbacks.beforeAttributeUpdated = (name, element) => !(name === "open" && element instanceof HTMLDetailsElement);

  callbacks.beforeNodeMorphed = (old, fresh) => {
    if (!(old instanceof Element) || !(fresh instanceof Element)) return true;
    if (old.dataset.morph === "keep") return false;
    if (old.matches("time[datetime]")) {
      const same = (name) => old.getAttribute(name) === fresh.getAttribute(name);
      return !(same("datetime") && same("data-exact"));
    }
    if (old.matches(".timeline-chart")) {
      const data = old.querySelector("script[type='application/json']");
      const next = fresh.querySelector("script[type='application/json']");
      if (data && next && data.textContent !== next.textContent) {
        data.textContent = next.textContent;
        old.dispatchEvent(new Event("timeline:data", { bubbles: true }));
      }
      return false;
    }
    return true;
  };
})();
