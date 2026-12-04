// A drop zone for a text file, such as a private key: <div data-dropzone> holding a <textarea>, a hidden
// <input type="file"> and a <button data-dropzone-browse>. The file is read in the browser and its text goes
// into the textarea, so the form posts what it always did and pasting still works. Nothing is uploaded
// separately. It has to be a private key, unless the zone is data-dropzone="text". Delegated, so a zone that htmx loads later works too.
//
// Wrapped in a function so its names stay its own: these are classic scripts that share one global scope, and a
// second `say` here once replaced the one copy.js uses, so copying stopped saying "Copied".

(() => {
  // A PEM key is about 2 KB; anything much larger isn't one.
  const MAX_BYTES = 16 * 1024;
  const MAX_TEXT_BYTES = 100 * 1024;
  const PRIVATE_KEY = /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+-----END [A-Z ]*PRIVATE KEY-----/;

  function say(zone, message, failed = false) {
    const status = zone.querySelector("[data-dropzone-status]");
    if (!status) return;
    status.textContent = message;
    status.classList.toggle("is-error", failed);
  }

  async function take(zone, file) {
    if (!file) return;
    const anyText = zone.dataset.dropzone === "text";
    if (file.size > (anyText ? MAX_TEXT_BYTES : MAX_BYTES)) {
      say(zone, `${file.name} is too large${anyText ? "" : " to be a private key"}.`, true);
      return;
    }
    const text = (await file.text()).trim();
    if (!anyText && !PRIVATE_KEY.test(text)) {
      say(zone, `${file.name} isn't a PEM private key.`, true);
      return;
    }
    const textarea = zone.querySelector("textarea");
    textarea.value = text + "\n";
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
    say(zone, `Loaded ${file.name}.${anyText ? "" : " Save to keep it."}`);
  }

  function zoneOf(event) {
    return event.target.closest?.("[data-dropzone]") ?? null;
  }

  function hasFiles(event) {
    return Array.from(event.dataTransfer?.types ?? []).includes("Files");
  }

  document.addEventListener("dragover", (event) => {
    const zone = zoneOf(event);
    if (!zone || !hasFiles(event)) return;
    event.preventDefault(); // Without this the browser opens the file instead of dropping it here.
    zone.classList.add("is-over");
  });

  document.addEventListener("dragleave", (event) => {
    const zone = zoneOf(event);
    // Moving between the zone's own children also fires dragleave; only leaving the zone counts.
    if (zone && !zone.contains(event.relatedTarget)) zone.classList.remove("is-over");
  });

  document.addEventListener("drop", (event) => {
    const zone = zoneOf(event);
    if (!zone || !hasFiles(event)) return;
    event.preventDefault();
    zone.classList.remove("is-over");
    take(zone, event.dataTransfer.files[0]);
  });

  document.addEventListener("click", (event) => {
    const browse = event.target.closest("[data-dropzone-browse]");
    if (browse) browse.closest("[data-dropzone]").querySelector('input[type="file"]').click();
  });

  document.addEventListener("change", (event) => {
    const zone = zoneOf(event);
    if (zone && event.target.matches('input[type="file"]')) {
      take(zone, event.target.files[0]);
      event.target.value = ""; // So choosing the same file again still loads it.
    }
  });
})();
