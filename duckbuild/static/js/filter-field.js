// A filter field outside the docs (docs.js runs theirs): `/` focuses it, Escape or the × empties it, and the `/` hint
// and the × take turns at its right end. Emptying it fires `input`, so whatever filters on typing filters again.
(() => {
  const box = document.querySelector("[data-filter-field]");
  if (!box) return;
  const input = box.querySelector("input");
  const hint = box.querySelector(".filter-box-hint");
  const clear = box.querySelector(".filter-box-clear");
  const show = () => {
    clear.hidden = !input.value;
    hint.hidden = Boolean(input.value);
  };
  const empty = () => {
    input.value = "";
    show();
    input.dispatchEvent(new Event("input", { bubbles: true }));
  };
  input.addEventListener("input", show);
  clear.addEventListener("click", () => {
    empty();
    input.focus();
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && input.value) {
      event.preventDefault();
      empty();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "/" || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.target.closest?.("input, textarea, select, [contenteditable]") || document.querySelector("dialog[open]")) return;
    event.preventDefault();
    input.focus();
    input.select();
  });
})();
