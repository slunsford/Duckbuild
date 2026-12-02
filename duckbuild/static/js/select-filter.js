// Dropdowns you can type in to filter: <select data-filterable> becomes a text box with a list of its
// options under it. Every word typed has to appear in an option, in any order, so "new york" or "+5:30"
// finds a time zone. The select stays in the form, hidden, and holds the value that's submitted.
// An option's data-text is what it shows, if not its own text, and data-detail a note shown beside it,
// such as a time zone's offset. data-short is a short name shown before that note (a zone's abbreviation, IST),
// and data-shorts every short name it goes by: a word typed that is one of an option's short names finds
// only the options with it, so "est" finds the zones on Eastern time and not Budapest.
(() => {
  // Lower case, with the separators people don't type (underscores, slashes, a typographic minus) as plain ones.
  const plain = (text) => text.toLowerCase().replaceAll("−", "-").replace(/[_/]/g, " ");

  let count = 0;

  function enhance(select) {
    if (select.dataset.filterReady) return;
    select.dataset.filterReady = "1";
    const id = select.id || `filterable-${++count}`;
    const listId = `${id}-options`;

    const box = document.createElement("div");
    box.className = "select-filter";
    const input = document.createElement("input");
    input.type = "text";
    input.autocomplete = "off";
    input.spellcheck = false;
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-controls", listId);
    const list = document.createElement("ul");
    list.id = listId;
    list.setAttribute("role", "listbox");
    list.hidden = true;
    const empty = document.createElement("li");
    empty.className = "select-filter-empty";
    empty.textContent = select.dataset.filterEmpty || "No matches";

    // The label now names the text box.
    select.removeAttribute("id");
    input.id = id;
    select.hidden = true;
    select.tabIndex = -1;
    // The text box is what people use, so it follows the select's disabled state (see forms.js).
    const syncDisabled = () => {
      input.disabled = select.disabled;
    };
    syncDisabled();
    new MutationObserver(syncDisabled).observe(select, { attributes: true, attributeFilter: ["disabled"] });
    select.before(box);
    box.append(input, list, select);

    const items = [...select.options].map((option, i) => {
      const item = document.createElement("li");
      item.id = `${listId}-${i}`;
      item.setAttribute("role", "option");
      const text = option.dataset.text ?? option.text;
      const detail = option.dataset.detail ?? "";
      const short = option.dataset.short ?? "";
      const name = document.createElement("span");
      name.textContent = text;
      item.append(name);
      if (detail || short) {
        const note = document.createElement("span");
        note.className = "select-filter-detail";
        if (short) {
          const abbreviation = document.createElement("abbr");
          abbreviation.textContent = short;
          note.append(abbreviation, detail ? " " : "");
        }
        note.append(detail);
        item.append(note);
      }
      item.dataset.value = option.value;
      item.dataset.text = text;
      item.dataset.search = plain(`${text} ${option.value} ${detail}`);
      item.dataset.detail = plain(detail);
      item.dataset.shorts = ` ${plain(option.dataset.shorts ?? short)} `;
      list.append(item);
      return item;
    });
    list.append(empty);

    let active = null;
    const shown = () => items.filter((item) => !item.hidden);
    const selectedItem = () => items[select.selectedIndex];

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

    // A signed number is an offset, matched by whole hours: +1 finds +1 and +1:30, not +10.
    function matches(item, word) {
      if (/^[+-]\d/.test(word) && item.dataset.detail) {
        const detail = item.dataset.detail;
        return word.includes(":") ? detail.startsWith(word) : detail === word || detail.startsWith(`${word}:`);
      }
      return item.dataset.search.includes(word);
    }

    // Short names every option goes by, to tell a typed abbreviation from part of a name.
    const shortNames = new Set(items.flatMap((item) => item.dataset.shorts.split(" ").filter(Boolean)));

    function filter(text) {
      const words = plain(text).split(/\s+/).filter(Boolean);
      const test = (item, word) =>
        shortNames.has(word) ? item.dataset.shorts.includes(` ${word} `) : matches(item, word);
      for (const item of items) item.hidden = !words.every((word) => test(item, word));
      empty.hidden = shown().length > 0;
      setActive(shown()[0] || null);
    }

    const chosenText = () => {
      const option = select.selectedOptions[0];
      return option ? (option.dataset.text ?? option.text) : "";
    };

    // Opening it empties the box to type in, with the current choice as its placeholder; closing it
    // without a pick puts the current choice back.
    function open() {
      if (!list.hidden) return;
      input.placeholder = chosenText();
      input.value = "";
      for (const item of items) item.hidden = false;
      empty.hidden = true;
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      // Open on the current choice, near the top so its neighbours to the east show below it.
      setActive(selectedItem());
      if (active) list.scrollTop = active.offsetTop - list.clientHeight / 3;
    }

    function close() {
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      setActive(null);
      input.placeholder = "";
      input.value = chosenText();
    }

    function choose(item) {
      if (item && select.value !== item.dataset.value) {
        select.value = item.dataset.value;
        select.dispatchEvent(new Event("change", { bubbles: true }));
      }
      close();
    }

    input.value = chosenText();
    input.addEventListener("focus", open);
    input.addEventListener("click", open);
    input.addEventListener("input", () => {
      open();
      filter(input.value);
    });
    input.addEventListener("blur", close);
    input.addEventListener("keydown", (event) => {
      if (list.hidden) {
        // After a pick the box keeps focus; typing or an arrow key opens it again, empty.
        const typing = event.key.length === 1 && !event.metaKey && !event.ctrlKey && !event.altKey;
        if (typing || event.key === "ArrowDown" || event.key === "ArrowUp") open();
        if (!typing && event.key.startsWith("Arrow")) event.preventDefault();
        return;
      }
      const options = shown();
      const at = options.indexOf(active);
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const step = event.key === "ArrowDown" ? 1 : -1;
        setActive(options[Math.min(Math.max(at + step, 0), options.length - 1)]);
      } else if (event.key === "Enter") {
        // Picking a zone shouldn't submit the form.
        event.preventDefault();
        choose(active);
      } else if (event.key === "Escape") {
        event.preventDefault();
        close();
      } else if (event.key === "Tab" && input.value) {
        // Tabbing away after typing takes the highlighted match; with nothing typed it changes nothing.
        choose(active);
      }
    });
    // Pressing on the list keeps focus in the text box, so the blur doesn't close it first.
    list.addEventListener("mousedown", (event) => event.preventDefault());
    list.addEventListener("click", (event) => {
      const item = event.target.closest("[role=option]");
      if (item) choose(item);
    });
  }

  const init = (root) => root.querySelectorAll("select[data-filterable]").forEach(enhance);
  init(document);
  document.addEventListener("htmx:load", (event) => init(event.target));
})();
