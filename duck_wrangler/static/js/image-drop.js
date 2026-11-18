// A drop zone for an image upload: <form> holding a <div data-imagezone> with an <input type="file">. Dropping
// a file on the zone, or choosing one, sends the form, and the server's check and review take it from there.
// Without this script the plain file input and its button still work. Delegated, like dropzone.js, and kept
// in its own function so its names stay its own.

(() => {
  const MAX_BYTES = 5 * 1024 * 1024;

  function say(zone, message, failed = false) {
    const status = zone.querySelector("[data-imagezone-status]");
    if (!status) return;
    status.textContent = message;
    status.classList.toggle("is-error", failed);
  }

  function take(zone, file) {
    if (!file) return;
    if (!file.type.startsWith("image/")) {
      say(zone, `${file.name} isn't an image.`, true);
      return;
    }
    if (file.size > MAX_BYTES) {
      say(zone, `${file.name} is over the 5 MB limit.`, true);
      return;
    }
    const input = zone.querySelector('input[type="file"]');
    const files = new DataTransfer();
    files.items.add(file);
    input.files = files.files;
    say(zone, `Checking ${file.name}…`);
    input.form.requestSubmit();
  }

  const zoneOf = (event) => event.target.closest?.("[data-imagezone]") ?? null;
  const hasFiles = (event) => Array.from(event.dataTransfer?.types ?? []).includes("Files");

  document.addEventListener("dragover", (event) => {
    const zone = zoneOf(event);
    if (!zone || !hasFiles(event)) return;
    event.preventDefault(); // Without this the browser opens the image instead of dropping it here.
    zone.classList.add("is-over");
  });

  document.addEventListener("dragleave", (event) => {
    const zone = zoneOf(event);
    if (zone && !zone.contains(event.relatedTarget)) zone.classList.remove("is-over");
  });

  document.addEventListener("drop", (event) => {
    const zone = zoneOf(event);
    if (!zone || !hasFiles(event)) return;
    event.preventDefault();
    zone.classList.remove("is-over");
    take(zone, event.dataTransfer.files[0]);
  });

  document.addEventListener("change", (event) => {
    const zone = zoneOf(event);
    if (zone && event.target.matches('input[type="file"]')) take(zone, event.target.files[0]);
  });

  // The zone sends on its own, so the button is only for browsers without this script.
  for (const zone of document.querySelectorAll("[data-imagezone]")) {
    zone.closest("form")?.querySelector("[data-imagezone-fallback]")?.setAttribute("hidden", "");
  }
})();
