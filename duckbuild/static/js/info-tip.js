// An ⓘ that opens a note: hovering and keyboard focus show it in CSS, and a click or tap keeps it open until
// another click, Escape, or a click elsewhere, for screens that can't hover.
(() => {
  const close = (except) => {
    document.querySelectorAll('.info-tip-button[aria-expanded="true"]').forEach((button) => {
      if (button !== except) button.setAttribute("aria-expanded", "false");
    });
  };

  document.addEventListener("click", (event) => {
    const button = event.target.closest?.(".info-tip-button");
    close(button);
    if (button) button.setAttribute("aria-expanded", button.getAttribute("aria-expanded") === "true" ? "false" : "true");
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") close(null);
  });
})();
