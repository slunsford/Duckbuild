// Copy buttons: <button data-copy-target="pre"> copies the text of that element, looked up inside the
// nearest [data-copy-scope] (or the page). Delegated, so buttons that htmx loads later work too.
//
// navigator.clipboard only exists on secure pages (https or localhost), so a plain-http address falls back
// to selecting the text and copying the selection. If both fail, the text stays selected for Cmd/Ctrl+C.

const LABEL_MS = 1800;

function textOf(button) {
  const scope = button.closest("[data-copy-scope]") || document;
  const target = scope.querySelector(button.dataset.copyTarget);
  if (!target) return null;
  // A field holds its text in `value`; anything else has it as its visible text.
  const text = "value" in target ? target.value : target.innerText;
  return { node: target, text: text.replace(/\s+$/, "") };
}

function select(node) {
  if (typeof node.select === "function") {
    node.select();
    return;
  }
  const range = document.createRange();
  range.selectNodeContents(node);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}

async function copy({ node, text }) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Refused (no permission or no user gesture); try the fallback.
  }
  select(node);
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  }
}

function say(button, icon, label) {
  // An icon-only button keeps its look and announces the change through its accessible name.
  const iconOnly = button.dataset.iconOnly !== undefined;
  if (button.dataset.original === undefined) {
    button.dataset.original = button.innerHTML;
    button.dataset.originalLabel = button.getAttribute("aria-label") ?? "";
  }
  button.innerHTML = `<i class="${icon}" aria-hidden="true"></i>${iconOnly ? "" : label}`;
  if (iconOnly) {
    button.setAttribute("aria-label", label);
    button.title = label;
  }
  clearTimeout(button.restore);
  button.restore = setTimeout(() => {
    button.innerHTML = button.dataset.original;
    if (iconOnly) {
      button.setAttribute("aria-label", button.dataset.originalLabel);
      button.title = button.dataset.originalLabel;
    }
    delete button.dataset.original;
    delete button.dataset.originalLabel;
  }, LABEL_MS);
}

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy-target]");
  if (!button) return;
  const found = textOf(button);
  if (!found) return;
  if (await copy(found)) {
    say(button, "fa-solid fa-check", "Copied");
  } else {
    select(found.node);
    say(button, "fa-regular fa-hand-pointer", "Selected. Press Ctrl+C to copy");
  }
});
