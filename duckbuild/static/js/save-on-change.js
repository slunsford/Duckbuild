// A Save button that waits for something to save: <button data-save-on-change> stays out of sight, holding its place in
// the row, until a field of its form differs from what the page loaded with, and goes again when it's put back. While
// the form shows an error, what's in it wasn't saved, so the button stays. Without script it always shows.
(() => {
  const changed = (form) =>
    [...form.elements].some((el) => {
      if (el.type === "checkbox" || el.type === "radio") return el.checked !== el.defaultChecked;
      if (el.tagName === "SELECT") return [...el.options].some((o) => o.selected !== o.defaultSelected);
      return "defaultValue" in el && el.tagName !== "BUTTON" && el.value !== el.defaultValue;
    });

  function sync(form) {
    const show = changed(form) || !!form.querySelector(".has-error");
    for (const button of form.querySelectorAll("[data-save-on-change]")) button.classList.toggle("is-waiting", !show);
  }

  function init(root) {
    const buttons = [...root.querySelectorAll("[data-save-on-change]")];
    for (const form of new Set(buttons.map((b) => b.form).filter(Boolean))) sync(form);
  }

  for (const type of ["input", "change", "reset"]) {
    document.addEventListener(type, (event) => {
      const form = event.target.form || event.target.closest?.("form");
      if (form?.querySelector("[data-save-on-change]")) setTimeout(() => sync(form)); // after a reset has put values back
    });
  }
  init(document);
  document.addEventListener("htmx:load", (event) => init(event.target));
})();
