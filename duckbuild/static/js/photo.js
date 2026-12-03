// A photo or branding image (a form marked data-photo-drop) also takes an image dropped on it, uploading it straight away as
// choosing one through the file browser does.
(() => {
  for (const form of document.querySelectorAll("[data-photo-drop]")) {
    const zone = form.querySelector(".photo-zone");
    const input = form.querySelector('input[type="file"]');
    const hasFile = (e) => [...(e.dataTransfer?.types ?? [])].includes("Files");

    zone.addEventListener("dragenter", (e) => {
      if (!hasFile(e)) return;
      e.preventDefault();
      zone.classList.add("is-dropping");
    });
    zone.addEventListener("dragover", (e) => {
      if (!hasFile(e)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
    });
    zone.addEventListener("dragleave", (e) => {
      if (!zone.contains(e.relatedTarget)) zone.classList.remove("is-dropping");
    });
    zone.addEventListener("drop", (e) => {
      e.preventDefault();
      zone.classList.remove("is-dropping");
      const files = e.dataTransfer?.files;
      if (!files?.length) return;
      input.files = files;
      form.requestSubmit();
    });
  }
})();
