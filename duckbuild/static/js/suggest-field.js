// Text fields that suggest values but take any: <input data-suggest list="…"> shows its <datalist>'s options in a
// list under it, filtered by what's typed. Every word typed has to appear in an option's label or value, so a person
// is found by name or email address. Without script, the browser shows the datalist its own way.
// With a URL in data-suggest, the options come from there instead as someone types: {people: [{name, email}], note},
// where the note is shown when there's something to say in place of people.
(() => {
  function enhance(input) {
    const url = input.dataset.suggest;
    const source = input.list;
    if (input.dataset.suggestReady || !(url || source)) return;
    input.dataset.suggestReady = "1";
    input.removeAttribute("list");

    const box = document.createElement("div");
    box.className = "suggest-field";
    const list = document.createElement("ul");
    list.id = `${input.id}-options`;
    list.setAttribute("role", "listbox");
    list.hidden = true;
    input.before(box);
    box.append(input, list);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-controls", list.id);

    const makeItem = ({ label, value }, i) => {
      const item = document.createElement("li");
      item.id = `${list.id}-${i}`;
      item.setAttribute("role", "option");
      const name = document.createElement("span");
      name.textContent = label;
      const detail = document.createElement("span");
      detail.className = "option-detail";
      detail.textContent = value;
      item.append(name, detail);
      item.dataset.value = value;
      item.dataset.search = `${label} ${value}`.toLowerCase();
      list.append(item);
      return item;
    };
    let items = url ? [] : [...source.options].map(makeItem);
    const note = document.createElement("li");
    note.className = "option-note";
    note.hidden = true;

    let active = null;

    function setActive(item) {
      active?.removeAttribute("aria-selected");
      active = item;
      if (item) {
        item.setAttribute("aria-selected", "true");
        input.setAttribute("aria-activedescendant", item.id);
        item.scrollIntoView({ block: "nearest" });
      } else {
        input.removeAttribute("aria-activedescendant");
      }
    }

    function close() {
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      setActive(null);
    }

    const shown = () => items.filter((item) => !item.hidden);

    function open() {
      const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
      for (const item of items) item.hidden = !words.every((word) => item.dataset.search.includes(word));
      show();
    }

    function show() {
      const matches = shown();
      if (!matches.length && note.hidden) return close();
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      // Enter takes the first match for a name. Something with an @ may be an address of its own, so it's kept as
      // typed unless a suggestion is picked.
      setActive(input.value.trim() && !input.value.includes("@") ? matches[0] : null);
    }

    // Ask the URL for matches once typing pauses. An answer to something since typed over is ignored.
    let timer;
    let asked = 0;
    function load() {
      clearTimeout(timer);
      const request = ++asked;
      timer = setTimeout(async () => {
        const response = await fetch(`${url}?${new URLSearchParams({ q: input.value })}`).catch(() => null);
        const found = response?.ok ? await response.json() : { people: [] };
        if (request !== asked) return;
        setActive(null);
        list.replaceChildren();
        items = found.people.map((person, i) => makeItem({ label: person.name, value: person.email }, i));
        note.textContent = found.note || "";
        note.hidden = !found.note;
        list.append(note);
        if (document.activeElement === input) show();
      }, 200);
    }

    function choose(item) {
      clearTimeout(timer);
      asked++;
      input.value = item.dataset.value;
      input.dispatchEvent(new Event("change", { bubbles: true }));
      close();
    }

    input.addEventListener("focus", open);
    input.addEventListener("click", open);
    input.addEventListener("input", open);
    if (url) {
      input.addEventListener("focus", load);
      input.addEventListener("input", load);
    }
    input.addEventListener("blur", close);
    input.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (list.hidden) return open();
        const matches = shown();
        const at = matches.indexOf(active);
        const next = event.key === "ArrowDown" ? at + 1 : at < 0 ? matches.length - 1 : at - 1;
        setActive(matches[Math.min(Math.max(next, 0), matches.length - 1)]);
      } else if (list.hidden) {
        return;
      } else if (event.key === "Enter" && active) {
        event.preventDefault();
        choose(active);
      } else if (event.key === "Tab" && active) {
        choose(active);
      } else if (event.key === "Escape") {
        event.preventDefault();
        close();
      }
    });
    // Pressing on the list keeps focus in the field, so the blur doesn't close it first.
    list.addEventListener("mousedown", (event) => event.preventDefault());
    list.addEventListener("click", (event) => {
      const item = event.target.closest("[role=option]");
      if (item) choose(item);
    });
  }

  const init = (root) => root.querySelectorAll("input[data-suggest]").forEach(enhance);
  init(document);
  document.addEventListener("htmx:load", (event) => init(event.target));
})();
