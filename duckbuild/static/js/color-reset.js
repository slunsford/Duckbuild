// Color inputs on the branding form. Picking a color applies it to the page at once (the accent is a CSS
// custom property, so the header, buttons and links all change as you drag), and a "reset" button beside
// the input sets it back to the button's data-default. The input saves itself when the color is set (its htmx attributes), which keeps it for everyone.
(() => {
  function show(input) {
    const code = input.parentElement.querySelector("code");
    if (code) code.textContent = input.value;
    // Nothing to reset when it's already the default.
    const reset = document.querySelector(`[data-color-reset="${input.id}"]`);
    if (reset) reset.hidden = input.value.toLowerCase() === reset.dataset.default.toLowerCase();
    if (input.dataset.cssVar) document.documentElement.style.setProperty(input.dataset.cssVar, input.value);
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-color-reset]");
    if (!button) return;
    const input = document.getElementById(button.dataset.colorReset);
    if (!input) return;
    input.value = button.dataset.default;
    show(input);
    input.dispatchEvent(new Event("change", { bubbles: true })); // Saves it, like choosing the color does.
  });

  document.addEventListener("input", (event) => {
    if (event.target.matches('input[type="color"]')) show(event.target);
  });
})();
