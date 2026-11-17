// Fields that only apply to some choices of another field.
//
// <input data-enabled-when="ref_kind:branch tag"> is enabled only while the
// field named ref_kind is set to branch or tag. A disabled field isn't
// submitted, and the server ignores it for the other choices too.

function syncDependents(form) {
  for (const input of form.querySelectorAll("[data-enabled-when]")) {
    const [name, choices] = input.dataset.enabledWhen.split(":");
    const control = form.elements.namedItem(name);
    if (!control) continue;
    const enabled = choices.split(" ").includes(control.value);
    input.disabled = !enabled;
    input.closest(".field")?.classList.toggle("is-disabled", !enabled);
  }
}

const watched = new WeakSet();

function init(root) {
  const forms = [...root.querySelectorAll("form")];
  if (root.matches?.("form")) forms.push(root);
  for (const form of forms) {
    if (!form.querySelector("[data-enabled-when]")) continue;
    syncDependents(form);
    if (watched.has(form)) continue;
    watched.add(form);
    form.addEventListener("change", () => syncDependents(form));
  }
}

init(document);
document.addEventListener("htmx:load", (event) => init(event.target));
