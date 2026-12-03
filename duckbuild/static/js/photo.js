// A photo or branding image (a form marked data-photo-drop) also takes an image dropped on it, uploading it straight
// away as choosing one through the file browser does. Delegated, so it works on one that htmx has swapped in.
(() => {
  const zoneOf = (e) => e.target.closest?.("[data-photo-drop] .photo-zone") ?? null;
  const hasFile = (e) => [...(e.dataTransfer?.types ?? [])].includes("Files");

  document.addEventListener("dragover", (e) => {
    const zone = zoneOf(e);
    if (!zone || !hasFile(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
    zone.classList.add("is-dropping");
  });
  document.addEventListener("dragleave", (e) => {
    const zone = zoneOf(e);
    if (zone && !zone.contains(e.relatedTarget)) zone.classList.remove("is-dropping");
  });
  document.addEventListener("drop", (e) => {
    const zone = zoneOf(e);
    if (!zone) return;
    e.preventDefault();
    zone.classList.remove("is-dropping");
    const files = e.dataTransfer?.files;
    if (!files?.length) return;
    const form = zone.closest("form");
    form.querySelector('input[type="file"]').files = files;
    form.requestSubmit();
  });

  // A new icon is swapped in on the Branding page; the sidebar's and the browser tab's follow it here.
  document.addEventListener("htmx:afterSettle", () => {
    const version = document.getElementById("icon_current")?.getAttribute("src").split("?")[1];
    if (!version) return;
    for (const el of document.querySelectorAll('.brand-icon, link[href^="/brand/"]')) {
      const attr = el.matches("link") ? "href" : "src";
      const url = `${el.getAttribute(attr).split("?")[0]}?${version}`;
      if (el.getAttribute(attr) !== url) el.setAttribute(attr, url);
    }
  });
})();
