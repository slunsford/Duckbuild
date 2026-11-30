// Timestamps as relative dates. The server renders each <time datetime> in UTC (the datetime macro), which stays
// as the text without script; this rewrites it as "5 minutes ago", "yesterday" or "in 3 days", with the date and
// time as its tooltip. A <time data-exact> shows the date and time instead, with the relative date as its tooltip.
// The date and time follow the viewer's own zone and locale (their system's date order, and 12- or 24-hour clock).
// The tooltip ends with the time in UTC, with its date only when that differs from the local one.
// The text is refreshed each minute so it doesn't go stale, and it runs on whatever htmx swaps in, such as a polled
// run page.
(() => {
  const exact = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
  const utcDateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" });
  const utcTime = new Intl.DateTimeFormat(undefined, { timeStyle: "short", timeZone: "UTC" });
  const sameDay = (moment) =>
    moment.getFullYear() === moment.getUTCFullYear() &&
    moment.getMonth() === moment.getUTCMonth() &&
    moment.getDate() === moment.getUTCDate();
  const relative = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });

  // Each unit is used until the next one up reaches 1, measured in seconds.
  const UNITS = [
    ["minute", 60],
    ["hour", 60 * 60],
    ["day", 24 * 60 * 60],
    ["week", 7 * 24 * 60 * 60],
    ["month", 30 * 24 * 60 * 60],
    ["year", 365 * 24 * 60 * 60],
  ];

  function relativeText(moment) {
    const seconds = (moment.getTime() - Date.now()) / 1000;
    if (Math.abs(seconds) < 45) return seconds < 0 ? "just now" : "in a moment";
    let unit = UNITS[0];
    for (const candidate of UNITS) {
      if (Math.abs(seconds) >= candidate[1]) unit = candidate;
    }
    return relative.format(Math.round(seconds / unit[1]), unit[0]);
  }

  function localize(root) {
    root.querySelectorAll("time[datetime]").forEach((node) => {
      const value = node.getAttribute("datetime");
      // Only a moment with its offset is unambiguous; a bare date or naive time is left as rendered.
      if (!/(Z|[+-]\d\d:\d\d)$/.test(value)) return;
      const moment = new Date(value);
      if (Number.isNaN(moment.getTime())) return;
      const local = exact.format(moment);
      const ago = relativeText(moment);
      const [text, tip] = node.dataset.exact === undefined ? [ago, local] : [local, ago];
      node.textContent = text;
      const utc = (sameDay(moment) ? utcTime : utcDateTime).format(moment);
      node.title = `${tip} (${utc} UTC)`;
    });
  }

  localize(document);
  document.addEventListener("htmx:load", (event) => localize(event.target));
  setInterval(() => localize(document), 60 * 1000);
})();
