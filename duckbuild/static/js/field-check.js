// A field the browser can already check (a number's range, a required field, a pattern) says what's wrong under it
// once it's been changed, the way the server's errors do, instead of only when the form is sent. Listening on the
// document covers fields htmx swaps in later. The server checks everything again.
(() => {
  const message = (input) => {
    const v = input.validity;
    if ((v.rangeOverflow || v.rangeUnderflow || v.stepMismatch) && input.min && input.max) {
      return `Use ${input.min} to ${input.max}.`;
    }
    return input.validationMessage;
  };

  const check = (event) => {
    const input = event.target;
    if (!(input instanceof HTMLInputElement) || !input.willValidate) return;
    const field = input.closest(".field");
    if (!field) return;
    let note = field.querySelector(":scope > .field-error[data-field-check]");
    if (input.validity.valid) {
      note?.remove();
      field.classList.toggle("has-error", !!field.querySelector(":scope > .field-error"));
      return;
    }
    // A name typed to find someone's email address (suggest-field.js) isn't wrong until the field is left.
    if (!note && event.type === "input" && input.matches("[data-suggest]")) return;
    if (!note) {
      note = document.createElement("p");
      note.className = "field-error";
      note.dataset.fieldCheck = "";
      note.id = `${input.id || input.name}-check`;
      field.append(note);
      input.setAttribute("aria-describedby", [input.getAttribute("aria-describedby"), note.id].filter(Boolean).join(" "));
    }
    note.textContent = message(input);
    field.classList.add("has-error");
  };

  document.addEventListener("input", check);
  document.addEventListener("change", check);

  // A field that's hidden, such as the minute of an hourly schedule after switching to daily, doesn't apply to
  // what was chosen, but a bad value left in it would stop the form being sent with nothing to show why: the
  // browser can't point at a field that isn't there. It goes back to the value the page came with, and the form
  // is sent again.
  const retried = new WeakSet();
  document.addEventListener(
    "invalid",
    (event) => {
      const input = event.target;
      const form = input.form;
      if (!form || input.checkVisibility()) return;
      event.preventDefault();
      if (input instanceof HTMLSelectElement) return;
      input.value = input.defaultValue;
      input.closest(".field")?.querySelector(":scope > .field-error[data-field-check]")?.remove();
      if (input.validity.valid && !retried.has(form)) {
        retried.add(form);
        setTimeout(() => {
          form.requestSubmit();
          retried.delete(form);
        });
      }
    },
    true,
  );
})();
