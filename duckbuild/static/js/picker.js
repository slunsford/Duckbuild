// The sidebar's pickers, and the one in the command palette's `!` mode, from the keyboard: ⇧⌘ (Ctrl+Shift elsewhere) with a picker's data-picker-key opens and closes it, P
// for the project and E for a docs site's environment, or the one a command runs in. While it's open, a row's number or its name's first letter goes to
// it. A letter several share moves through them instead, and Enter picks; so do the arrow keys. Escape closes it.
(() => {
  const pickers = [...document.querySelectorAll("[data-picker-key]")];
  if (!pickers.length) return;
  const mac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  const rowsOf = (picker) => [...picker.querySelectorAll("[data-picker-name]")];

  // A docs site's links may be folded away or in a closed drawer: they show while the picker in them is open (nav.js).
  let revealed = null;
  const reveal = (open) => document.dispatchEvent(new CustomEvent("section-links", { detail: { open } }));

  const hide = () => {
    revealed = null;
    reveal(false);
  };

  // Only what's in the topmost dialog can be reached while one is open.
  const reachable = (picker) => {
    const modal = [...document.querySelectorAll("dialog:modal")].at(-1);
    return picker.offsetParent && (!modal || modal.contains(picker));
  };

  const focusCurrent = (picker) => {
    const rows = rowsOf(picker);
    (rows.find((row) => row.ariaCurrent) ?? rows[0])?.focus({ preventScroll: true });
  };
  const open = (picker) => {
    for (const other of pickers) if (other !== picker) other.open = false;
    if (revealed && revealed !== picker) hide();
    if (picker.closest(".section-nav")) {
      if (getComputedStyle(picker).visibility === "hidden") revealed = picker;
      reveal(true);
    }
    picker.open = true;
    focusCurrent(picker);
    // Links fading in can't take the focus until they've started to show.
    setTimeout(() => { if (picker.open && !picker.contains(document.activeElement)) focusCurrent(picker); }, 60);
  };
  const close = (picker) => {
    picker.open = false;
    if (revealed === picker) {
      document.activeElement?.blur();
      hide();
    } else if (picker.closest("#palette")) document.querySelector("#palette input").focus();
    else picker.querySelector("summary").focus({ preventScroll: true });
  };

  document.addEventListener("keydown", (e) => {
    const key = e.key.toLowerCase();
    if (e.shiftKey && !e.altKey && (mac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey)) {
      // The sidebar has the project's and so does the phone's top bar; only one of them shows.
      const keyed = pickers.filter((p) => p.dataset.pickerKey === key && p.offsetParent);
      const palette = document.getElementById("palette");
      if (palette?.open && keyed.length && !keyed.some(reachable)) palette.close();
      const picker = keyed.find(reachable);
      if (!picker) return;
      e.preventDefault();
      if (picker.open) close(picker); else open(picker);
      return;
    }

    // Opened with a click, the keys work too, unless they're being typed somewhere else.
    const showing = pickers.filter((p) => p.open && reachable(p));
    const picker = showing.find((p) => p.contains(document.activeElement)) ?? showing[0];
    if (!picker || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.target.closest?.("input, textarea, select, [contenteditable]")) return;
    const rows = rowsOf(picker);
    const at = rows.indexOf(document.activeElement);

    if (key === "escape") {
      e.preventDefault();
      close(picker);
    } else if (key === "arrowdown" || key === "arrowup") {
      e.preventDefault();
      const next = key === "arrowdown" ? at + 1 : (at < 0 ? rows.length : at) - 1;
      rows[(next + rows.length) % rows.length].focus();
    } else if (/^[1-9]$/.test(key) && rows[key - 1]) {
      e.preventDefault();
      rows[key - 1].click();
    } else if (key.length === 1 && key !== " ") {
      const matches = rows.filter((row) => row.dataset.pickerName.toLowerCase().startsWith(key));
      if (!matches.length) return;
      e.preventDefault();
      if (matches.length === 1) matches[0].click();
      else (matches.find((row) => rows.indexOf(row) > at) ?? matches[0]).focus();
    }
  });
})();
