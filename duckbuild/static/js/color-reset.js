// Color inputs on the branding form. Picking a color applies it to the page at once (the accent is a CSS custom
// property, so the header, buttons and links all change as you drag). The field beside it takes a hex code, typed or
// pasted, and a "reset" button sets the color back to the button's data-default. The color input saves itself when
// it's set (its htmx attributes), which keeps it for everyone.
(() => {
  function show(input) {
    const hex = document.querySelector(`[data-color-hex="${input.id}"]`);
    if (hex && hex !== document.activeElement) hex.value = input.value;
    // Nothing to reset when it's already the default.
    const reset = document.querySelector(`[data-color-reset="${input.id}"]`);
    if (reset) reset.hidden = input.value.toLowerCase() === reset.dataset.default.toLowerCase();
    if (input.dataset.cssVar) document.documentElement.style.setProperty(input.dataset.cssVar, input.value);
  }

  function set(input, color) {
    if (input.value === color) return;
    input.value = color;
    show(input);
    input.dispatchEvent(new Event("change", { bubbles: true })); // Saves it, like choosing the color does.
  }

  // "#0B6A94" or "0b6a94" as "#0b6a94", and "#abc" too once it's finished; otherwise null.
  function parse(text, finished) {
    const digits = text.trim().replace(/^#/, "").toLowerCase();
    if (/^[0-9a-f]{6}$/.test(digits)) return `#${digits}`;
    if (finished && /^[0-9a-f]{3}$/.test(digits)) return `#${digits.replace(/./g, "$&$&")}`;
    return null;
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-color-reset]");
    if (!button) return;
    const input = document.getElementById(button.dataset.colorReset);
    if (!input) return;
    set(input, button.dataset.default);
  });

  document.addEventListener("input", (event) => {
    if (event.target.matches('input[type="color"]')) show(event.target);
    if (!event.target.matches("[data-color-hex]")) return;
    const color = parse(event.target.value, false);
    if (color) set(document.getElementById(event.target.dataset.colorHex), color);
  });

  // Leaving the field, or Enter, tidies what's in it: back to the current color if it isn't one.
  document.addEventListener("change", (event) => {
    if (!event.target.matches("[data-color-hex]")) return;
    const input = document.getElementById(event.target.dataset.colorHex);
    const color = parse(event.target.value, true);
    if (color) set(input, color);
    event.target.value = input.value;
  });
})();
