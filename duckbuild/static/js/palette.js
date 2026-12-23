// The command palette: ⌘K (Ctrl+K elsewhere) or the sidebar's search field opens it. Its entries load once from /palette; typing
// filters and ranks them, the arrow keys move through what's left, and Enter follows the highlighted one. For an
// operator, `!` at the start runs a command instead, dbt's or flights by name, as in Claude Code: it becomes a chip, the field
// takes the command, suggesting what each word could be (dbt-complete.js), a picker beside it the environment, Enter queues the run and opens it, and Backspace in the empty field goes back to searching.
(() => {
  const dialog = document.getElementById("palette");
  if (!dialog) return;
  const input = dialog.querySelector("input");
  const results = dialog.querySelector(".palette-results");
  const environment = dialog.querySelector(".palette-environment");
  const chosen = () => environment.querySelector("[aria-current]");
  const command = dialog.querySelector(".palette-command");
  const searchPlaceholder = input.placeholder;
  const mac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  // The dev server's palette can show the other platform's hints, kept in this browser; the keys themselves don't change.
  let hints = localStorage.getItem("duckbuild_dev_hints") ?? (mac ? "mac" : "windows");
  const showHints = () => {
    document.querySelectorAll(".shortcut-hint").forEach((k) => { k.textContent = k.dataset[hints]; });
  };
  showHints();

  let loaded = null;
  const load = () => {
    // Said only if they take a moment, so it doesn't flash by.
    if (!loaded) setTimeout(() => { if (!results.childElementCount) results.innerHTML = '<p class="palette-empty">Loading…</p>'; }, 200);
    loaded ??= fetch(results.dataset.src, { headers: { Accept: "text/html" } })
      .then((r) => (r.ok ? r.text() : Promise.reject(r.status)))
      .then((html) => { results.innerHTML = html; filter(); })
      .catch(() => { loaded = null; results.innerHTML = '<p class="palette-empty">Couldn’t load the menu.</p>'; });
    return loaded;
  };

  const items = () => [...results.querySelectorAll(".palette-item")];
  let active = null;
  const highlight = (item, scroll = true) => {
    active?.classList.remove("is-active");
    active = item;
    if (!item) return;
    item.classList.add("is-active");
    if (scroll) item.scrollIntoView({ block: "nearest" });
  };

  // Higher is better: the whole label starting with the query, a word in it starting so, the query anywhere in the
  // terms, then the label's initials ("nb" for Nightly Build). Zero means no match.
  const score = (item, q) => {
    if (!q) return 1;
    const label = item.querySelector(".palette-label").textContent.toLowerCase();
    const terms = item.dataset.terms.toLowerCase();
    const words = label.split(/[\s_-]+/).filter(Boolean);
    if (label.startsWith(q)) return 4;
    if (words.some((w) => w.startsWith(q))) return 3;
    // A word of the terms (a setting on the page, a project's name), or a phrase in them like "api key".
    if (terms.split(/\s+/).some((w) => w.startsWith(q)) || (q.includes(" ") && ` ${terms}`.includes(` ${q}`))) return 2;
    if (label.includes(q)) return 2;
    return q.length > 1 && words.map((w) => w[0]).join("").startsWith(q) ? 1 : 0;
  };

  const filter = () => {
    const q = input.value.trim().toLowerCase();
    for (const item of items()) {
      // The theme in use isn't offered, nor are the keyboard hints.
      const inUse = item.dataset.setTheme === document.documentElement.dataset.theme || item.dataset.setHints === hints;
      const s = inUse ? 0 : score(item, q);
      const li = item.closest("li");
      li.hidden = s === 0;
      li.style.order = String(4 - s);
    }
    // A group comes as high as its best match, so typing a project's name puts switching to it and its settings
    // above the jobs and environments in it, which match only by the project's name in their hint.
    for (const group of results.querySelectorAll(".palette-group")) {
      const orders = [...group.querySelectorAll("li:not([hidden])")].map((li) => Number(li.style.order));
      group.hidden = orders.length === 0;
      group.style.order = String(orders.length ? Math.min(...orders) : 9);
    }
    const empty = results.querySelector(".palette-empty");
    if (empty) empty.hidden = items().some((i) => !i.closest("li").hidden);
    highlight(ordered()[0] ?? null);
  };

  // What's showing, in the order it appears: groups by their best match, then each group's items by theirs.
  const byOrder = (a, b) => a.style.order - b.style.order;
  const ordered = () =>
    [...results.querySelectorAll(".palette-group:not([hidden])")].sort(byOrder).flatMap((g) =>
      [...g.querySelectorAll("li:not([hidden])")].sort(byOrder).map((li) => li.querySelector(".palette-item")));

  // Command mode: the field holds a dbt command, with or without its `dbt`, or `flight` and the names of flights, each
  // with a `+` to build what's downstream of it too. The run it would queue shows in place of the entries, over what the
  // word being typed could be.
  let commanding = false;
  let running = false;
  const commandMode = (on) => {
    commanding = on;
    dialog.classList.toggle("is-command", on);
    results.hidden = on;
    command.hidden = !on;
    input.placeholder = on ? "dbt build … or flight …" : searchPlaceholder;
    input.setAttribute("aria-label", on ? "Command" : "Go To");
    showCommand();
  };
  const runItem = command?.querySelector("[data-palette-run]");
  const suggestions = command?.querySelector(".palette-suggestions");
  // The suggestion Enter takes, or null when Enter runs the command.
  let picked = null;
  const pick = (item) => {
    picked?.classList.remove("is-active");
    picked = item;
    runItem.classList.toggle("is-active", !item);
    item?.classList.add("is-active");
    item?.scrollIntoView({ block: "nearest" });
  };
  const options = () => [...suggestions.querySelectorAll(".palette-item")];

  // What each environment's dbt commands can select by, loaded the first time one is typed there.
  const names = new Map();
  const namesHere = () => {
    const id = chosen().value;
    if (!names.has(id)) {
      names.set(id, {});
      fetch(`/runs/command/names?environment=${id}`)
        .then((response) => (response.ok ? response.json() : {}))
        .then((loaded) => {
          names.set(id, loaded);
          if (commanding && chosen().value === id) suggest();
        })
        // Left out, so the next word typed tries again.
        .catch(() => names.delete(id));
    }
    return names.get(id);
  };

  // What the last word could be, each as [word, hint], and whether it's unfinished, so Enter finishes it first.
  const completions = () => {
    const option = chosen();
    const flights = JSON.parse(option.dataset.flights);
    const builds = option.dataset.builds !== undefined;
    const words = input.value.trimStart().split(/\s+/);
    const last = words.at(-1);
    if (words.length === 1) {
      const starts = [...(builds ? [["dbt", "Run a dbt command"]] : []), ...(flights.length ? [["flight", "Run flights"]] : [])];
      const found = starts.filter(([word]) => word.startsWith(last) && word !== last);
      // A dbt command can leave out its `dbt`.
      const dbt = builds && last ? window.dbtComplete(words, {}) : { found: [], unfinished: false };
      const all = [...found.map(([word, hint]) => [`${word} `, hint]), ...dbt.found];
      return { found: all, unfinished: dbt.unfinished || (found.length > 0 && last !== "") };
    }
    if (words[0] !== "flight") {
      if (!builds) return { found: [], unfinished: false };
      return window.dbtComplete(words[0] === "dbt" ? words.slice(1) : words, namesHere());
    }
    const named = words.slice(1, -1).map((word) => word.replace(/\+$/, ""));
    const left = flights.filter((name) => !named.includes(name));
    if (left.includes(last)) {
      return { found: builds ? [[`${last}+`, "Build what’s downstream too"]] : [], unfinished: false };
    }
    const q = last.toLowerCase();
    const found = left.filter((name) => name.toLowerCase().includes(q));
    found.sort((a, b) => b.toLowerCase().startsWith(q) - a.toLowerCase().startsWith(q));
    return { found: found.map((name) => [name, ""]), unfinished: last !== "" };
  };
  const suggest = () => {
    const { found, unfinished } = completions();
    // Enough to scroll through; typing more narrows them.
    suggestions.replaceChildren(...found.slice(0, 60).map(([word, hint]) => {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "palette-item";
      item.dataset.word = word;
      const label = document.createElement("span");
      label.className = "palette-label";
      label.textContent = word.trim();
      item.append(label);
      if (hint) {
        const said = document.createElement("span");
        said.className = "palette-hint";
        said.textContent = hint;
        item.append(said);
      }
      const li = document.createElement("li");
      li.append(item);
      return li;
    }));
    picked = null;
    pick(unfinished ? options()[0] ?? null : null);
  };
  const take = (item) => {
    input.value = input.value.replace(/\S*$/, () => item.dataset.word);
    input.focus();
    // The end of a long command is what's being typed.
    input.setSelectionRange(input.value.length, input.value.length);
    input.scrollLeft = input.scrollWidth;
    showCommand();
  };

  const showCommand = (error = "") => {
    const typed = input.value.trim();
    const full = /^(dbt|flight)(\s|$)/.test(typed) ? typed : `dbt ${typed}`;
    const ready = !["dbt", "flight"].some((word) => word.startsWith(typed));
    runItem.querySelector(".palette-label").textContent = ready ? full : "Type a command to run";
    runItem.disabled = !ready;
    suggest();
    const shown = command.querySelector(".palette-command-error");
    shown.textContent = error;
    shown.hidden = !error;
  };
  // Through the Run Command sheet's route, as htmx would: a queued run comes back as where to go, a mistake as the form
  // with it marked.
  const run = async () => {
    if (running || !input.value.trim()) return;
    running = true;
    pick(null);
    const body = new FormData();
    body.set("command", input.value.trim());
    body.set("environment", chosen().value);
    try {
      const response = await fetch("/runs/command", { method: "POST", body, headers: { "HX-Request": "true" } });
      const next = response.headers.get("HX-Redirect");
      if (next) { window.location.assign(next); return; }
      showCommand((response.status === 422 && await response.text()) || "Couldn’t run the command.");
    } catch {
      showCommand("Couldn’t run the command.");
    } finally {
      running = false;
    }
  };

  // Closing plays the stylesheet's fade out first (.is-closing), then closes; with reduced motion it closes at once.
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  const shut = () => {
    if (!dialog.open || dialog.classList.contains("is-closing")) return;
    if (still.matches) return dialog.close();
    dialog.classList.add("is-closing");
    let timer;
    const done = (e) => {
      if (e && (e.target !== dialog || e.pseudoElement)) return;
      clearTimeout(timer);
      dialog.removeEventListener("animationend", done);
      dialog.classList.remove("is-closing");
      dialog.close();
    };
    dialog.addEventListener("animationend", done);
    // In case the animation never runs (a hidden tab), it closes anyway.
    timer = setTimeout(done, 300);
  };
  // Escape from anywhere in it, which would close it at once.
  dialog.addEventListener("cancel", (e) => {
    e.preventDefault();
    shut();
  });

  const open = () => {
    if (dialog.open) return;
    input.value = "";
    if (command) { environment.open = false; commandMode(false); }
    dialog.showModal();
    input.focus();
    load().then(filter);
  };

  document.addEventListener("keydown", (e) => {
    if (e.key.toLowerCase() === "k" && (mac ? e.metaKey : e.ctrlKey) && !e.altKey && !e.shiftKey) {
      e.preventDefault();
      if (dialog.open) shut(); else open();
    }
  });
  document.addEventListener("click", (e) => {
    if (e.target.closest("[data-palette-open]")) open();
  });

  input.addEventListener("input", () => {
    if (command && !commanding && input.value.startsWith("!")) {
      input.value = input.value.slice(1);
      commandMode(true);
    }
    if (commanding) showCommand(); else filter();
  });
  input.addEventListener("keydown", (e) => {
    if (commanding) {
      if (e.key === "Enter") {
        e.preventDefault();
        if (picked) take(picked); else run();
        return;
      }
      if (e.key === "Tab" && !e.shiftKey && options().length) {
        e.preventDefault();
        take(picked ?? options()[0]);
        return;
      }
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        // Round the run itself and the suggestions under it.
        e.preventDefault();
        const list = [null, ...options()];
        const step = e.key === "ArrowDown" ? 1 : -1;
        pick(list[(list.indexOf(picked) + step + list.length) % list.length]);
        return;
      }
      if (e.key === "Backspace" && input.value === "") {
        e.preventDefault();
        commandMode(false);
        filter();
        return;
      }
      if (e.key !== "Escape") return;
    }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const list = ordered();
      if (!list.length) return;
      const i = list.indexOf(active);
      const next = e.key === "ArrowDown" ? list[(i + 1) % list.length] : list[(i - 1 + list.length) % list.length];
      highlight(next);
    } else if (e.key === "Escape") {
      // A search field takes the first Escape to clear itself, so close the menu here instead.
      e.preventDefault();
      shut();
    } else if (e.key === "Enter" && active) {
      e.preventDefault();
      active.click();
    }
  });
  runItem?.addEventListener("click", run);
  suggestions?.addEventListener("click", (e) => {
    const item = e.target.closest(".palette-item");
    if (item) take(item);
  });
  // Choosing an environment hands the field back, ready for Enter, with that one's flights to suggest. Its keys are
  // picker.js's, which wants a row focused while it's open, however it was opened.
  environment?.addEventListener("click", (e) => {
    const row = e.target.closest("[data-picker-name]");
    if (!row) return;
    chosen().removeAttribute("aria-current");
    row.setAttribute("aria-current", "true");
    environment.querySelector(".palette-environment-name").textContent = row.dataset.pickerName;
    environment.querySelector("summary").setAttribute("aria-label", `Environment: ${row.dataset.pickerName}`);
    environment.open = false;
    input.focus();
    showCommand();
  });
  environment?.addEventListener("toggle", () => {
    if (environment.open && !environment.querySelector("ul").contains(document.activeElement)) chosen().focus();
  });
  // A press elsewhere in the palette, is done with the picker.
  dialog.addEventListener("pointerdown", (e) => {
    if (environment?.open && !environment.contains(e.target)) environment.open = false;
  });
  // "View as", for admins: the server shows every page as that role until the browser closes. In the menu, and beside
  // the account to go back.
  document.addEventListener("click", (e) => {
    const role = e.target.closest?.("[data-view-as]")?.dataset.viewAs;
    if (!role) return;
    document.cookie = `duckbuild_view_as=${role}; path=/; samesite=lax`;
    window.location.reload();
  });
  results.addEventListener("click", (e) => {
    // Run Command, in the menu, is the same as typing `!`.
    if (e.target.closest("[data-command-mode]")) {
      input.value = "";
      commandMode(true);
      input.focus();
      return;
    }
    const option = e.target.closest("[data-set-hints]");
    if (!option) return;
    hints = option.dataset.setHints;
    localStorage.setItem("duckbuild_dev_hints", hints);
    showHints();
  });
  results.addEventListener("mousemove", (e) => {
    const item = e.target.closest(".palette-item");
    if (item && item !== active) highlight(item, false);
  });
  // A tap on the dimmed backdrop (the dialog itself, outside its content) closes it, as does following a link, which
  // may only open a form on the page showing (/admin/users#invite).
  dialog.addEventListener("click", (e) => {
    if (e.target === dialog || e.target.closest("[data-palette-close], a.palette-item")) shut();
  });
})();
