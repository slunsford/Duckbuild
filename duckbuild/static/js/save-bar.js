// A floating bar, "You have unsaved changes", for forms that edit saved settings: <form data-save-bar="(the address of
// the form's page)">. It shows while the form's values differ from the saved ones, and goes when they're put back.
// Save sends the form and Discard fetches the saved settings again, both in place: the page stays where it is. Without
// script the forms have a plain Save button. A form of its own inside [data-in-place], such as one that adds to a list
// beside those settings, is sent in place too, so it keeps changes that aren't saved yet.
(() => {
  const page = document.querySelector(".has-sidebar main.page");
  if (!page) return;
  const saved = new Map(); // Each form's saved values, or null if what's in it was refused.
  let current = null;

  const bar = document.createElement("div");
  bar.className = "save-bar";
  bar.hidden = true;
  bar.setAttribute("role", "region");
  bar.setAttribute("aria-label", "Unsaved Changes");
  bar.innerHTML = `<p role="status"></p>
    <button type="button" class="button" data-discard><i class="fa-solid fa-rotate-left" aria-hidden="true"></i>Discard</button>
    <button type="button" class="button button-primary" data-save><i class="fa-solid fa-check" aria-hidden="true"></i>Save</button>`;
  const message = bar.querySelector("p");
  document.body.append(bar);

  // As wide as the page's content, wherever the sidebar leaves it.
  new ResizeObserver(() => {
    const box = page.getBoundingClientRect();
    const { paddingLeft, paddingRight } = getComputedStyle(page);
    bar.style.left = `${box.left + parseFloat(paddingLeft)}px`;
    bar.style.width = `${box.width - parseFloat(paddingLeft) - parseFloat(paddingRight)}px`;
  }).observe(page);

  const values = (form) => new URLSearchParams(new FormData(form)).toString();
  const changed = (form) => saved.get(form) === null || values(form) !== saved.get(form);

  // The bar is for the form changed last, if several are.
  function check(touched) {
    for (const form of saved.keys()) {
      if (!form.isConnected) saved.delete(form);
      else form.classList.toggle("has-changes", changed(form));
    }
    const forms = [...saved.keys()].filter(changed);
    current = [touched, current].find((form) => forms.includes(form)) || forms[0] || null;
    if (bar.hidden === !current) return;
    bar.hidden = !current;
    message.textContent = current ? "You have unsaved changes" : "";
  }

  function watch() {
    for (const form of page.querySelectorAll("form[data-save-bar]")) {
      if (!saved.has(form)) saved.set(form, values(form));
    }
    check();
  }

  // Shows the page the server answered with. Changes still waiting in the page's other forms are kept.
  async function load(form, url, options) {
    form.inert = bar.inert = true;
    try {
      const response = await fetch(url, options);
      const refused = response.status === 422;
      if (!response.ok && !refused) throw new Error(response.statusText);
      const next = new DOMParser().parseFromString(await response.text(), "text/html");
      const content = next.querySelector(".has-sidebar main.page");
      if (!content) return location.assign(response.url); // Signed out, say.
      const same = (other) =>
        [...content.querySelectorAll("form[data-save-bar]")].find((f) => f.getAttribute("action") === other.getAttribute("action"));
      for (const other of saved.keys()) if (other !== form && changed(other)) same(other)?.replaceWith(other);
      const answer = same(form);
      const focused = document.activeElement?.id;

      page.replaceChildren(...content.childNodes);
      document.title = next.title;
      // The app's and the project's names are in the sidebar too.
      for (const part of [".brand", ".project-picker"]) {
        const fresh = next.querySelectorAll(part);
        document.querySelectorAll(part).forEach((old, i) => fresh[i] && old.replaceWith(fresh[i]));
      }
      if (!refused) history.replaceState(history.state, "", response.url);
      htmx.process(page);
      htmx.trigger(page, "htmx:load", { elt: page });
      watch();
      if (refused && answer) saved.set(answer, null);
      check(answer);
      if (focused) document.getElementById(focused)?.focus({ preventScroll: true });
      page
        .querySelector(refused ? ".has-error, .field-error, .form-error" : ".reconcile-prompt")
        ?.scrollIntoView({ block: "center" });
    } catch {
      if (!saved.has(form)) return form.submit(); // The bar isn't about this one: send it as a plain form.
      message.textContent = options ? "Couldn't save. Try again." : "Couldn't load the saved settings. Try again.";
    } finally {
      form.inert = bar.inert = false;
    }
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || !(saved.has(form) || form.closest("[data-in-place]"))) return;
    event.preventDefault();
    load(form, form.action, { method: "POST", body: new URLSearchParams(new FormData(form)) });
  });

  bar.addEventListener("click", (event) => {
    if (!current) return;
    if (event.target.closest("[data-save]")) current.requestSubmit();
    if (event.target.closest("[data-discard]")) load(current, current.dataset.saveBar);
  });

  // Rows are added, removed and dragged by other scripts, so look again after anything that could have done it.
  for (const type of ["input", "change", "click", "keyup", "pointerup"]) {
    document.addEventListener(type, (event) => {
      if (saved.size && !bar.contains(event.target)) setTimeout(() => check(event.target.form || event.target.closest?.("form")));
    });
  }

  // Once the other scripts have set the page's fields up.
  document.addEventListener("DOMContentLoaded", () => setTimeout(watch));
  document.addEventListener("htmx:load", watch);
})();
