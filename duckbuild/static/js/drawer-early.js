// Run in the head, before the page is drawn: coming to Settings or the docs from its icon on a phone or a tablet in
// portrait, where their links start closed, they're open from the first frame, to choose where to go (nav.js notes
// the click). Only that once: a reload or a link to one of their pages leaves them closed. Coming from the other one
// with its links open, they're simply open, and a phone's sheet grows or shrinks from the height it had to the height
// it had here last time (nav.js keeps both; section-nav.css); otherwise they slide open.
(() => {
  const root = document.documentElement;
  const arrival = sessionStorage.getItem("duckbuild_drawer_arrive");
  sessionStorage.removeItem("duckbuild_drawer_arrive");
  const section = root.dataset.sectionNav;
  if (!arrival || !section || matchMedia("(width >= 64rem)").matches) return;
  const [kind, height] = arrival.split(":");
  root.classList.add("drawer-open", kind === "open" ? "drawer-switching" : "drawer-arriving");
  if (height) root.style.setProperty("--sheet-from", `${height}px`);
  const last = sessionStorage.getItem(`duckbuild_sheet_height:${section}`);
  if (last) root.style.setProperty("--sheet-to", `${last}px`);
})();
