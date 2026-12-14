// The command palette: ⌘K (Ctrl+K elsewhere) or the sidebar's search field opens it. Its entries load once from /palette; typing
// filters and ranks them, the arrow keys move through what's left, and Enter follows the highlighted one. For an
// operator, `!` at the start runs a dbt command instead, as in Claude Code: it becomes a chip, the field takes the
// command, a picker beside it the environment, Enter queues the run and opens it, and Backspace in the empty field goes back to searching.
(() => {
  const dialog = document.getElementById("palette");
  if (!dialog) return;
  const input = dialog.querySelector("input");
  const results = dialog.querySelector(".palette-results");
  const environment = dialog.querySelector(".palette-environment");
  const command = dialog.querySelector(".palette-command");
  const searchPlaceholder = input.placeholder;
  const mac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  // The dev server's palette can show the other platform's hints, kept in this browser; the keys themselves don't change.
  let hints = localStorage.getItem("duckbuild_dev_hints") ?? (mac ? "mac" : "windows");
  const showHints = () => {
    document.querySelectorAll(".palette-shortcut").forEach((k) => { k.textContent = hints === "mac" ? "⌘K" : "Ctrl+K"; });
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

  // Command mode: the field holds a dbt command, with or without its `dbt`, and the run it would queue shows in place of the entries.
  let commanding = false;
  let running = false;
  const commandMode = (on) => {
    commanding = on;
    dialog.classList.toggle("is-command", on);
    results.hidden = on;
    command.hidden = !on;
    input.placeholder = on ? "dbt command to run" : searchPlaceholder;
    input.setAttribute("aria-label", on ? "dbt Command" : "Go To");
    showCommand();
  };
  const showCommand = (error = "") => {
    const typed = input.value.trim().replace(/^dbt\s+/, "");
    command.querySelector(".palette-label").textContent = typed ? `dbt ${typed}` : "Type a dbt command to run";
    command.querySelector("[data-palette-run]").disabled = !typed;
    const shown = command.querySelector(".palette-command-error");
    shown.textContent = error;
    shown.hidden = !error;
  };
  // Through the Run Command sheet's route, as htmx would: a queued run comes back as where to go, a mistake as the form
  // with it marked.
  const run = async () => {
    if (running || !input.value.trim()) return;
    running = true;
    const body = new FormData();
    body.set("command", input.value.trim());
    body.set("environment", environment.value);
    body.set("defer_to", "");
    try {
      const response = await fetch("/runs/command", { method: "POST", body, headers: { "HX-Request": "true" } });
      const next = response.headers.get("HX-Redirect");
      if (next) { window.location.assign(next); return; }
      const sent = new DOMParser().parseFromString(await response.text(), "text/html");
      showCommand(sent.querySelector(".field-error")?.textContent.trim() || "Couldn’t run the command.");
    } catch {
      showCommand("Couldn’t run the command.");
    } finally {
      running = false;
    }
  };

  const open = () => {
    if (dialog.open) return;
    input.value = "";
    if (command) commandMode(false);
    dialog.showModal();
    input.focus();
    load().then(filter);
  };

  document.addEventListener("keydown", (e) => {
    if (e.key.toLowerCase() === "k" && (mac ? e.metaKey : e.ctrlKey) && !e.altKey && !e.shiftKey) {
      e.preventDefault();
      if (dialog.open) dialog.close(); else open();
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
        run();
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
      dialog.close();
    } else if (e.key === "Enter" && active) {
      e.preventDefault();
      active.click();
    }
  });
  command?.querySelector("[data-palette-run]").addEventListener("click", run);
  // Choosing an environment hands the field back, ready for Enter.
  environment?.addEventListener("change", () => input.focus());
  results.addEventListener("click", (e) => {
    // The dev server's "View as": the server shows every page as that role until the browser closes.
    const role = e.target.closest("[data-view-as]")?.dataset.viewAs;
    if (role) {
      document.cookie = `duckbuild_dev_role=${role}; path=/; samesite=lax`;
      window.location.reload();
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
    if (e.target === dialog || e.target.closest("[data-palette-close], a.palette-item")) dialog.close();
  });
})();
