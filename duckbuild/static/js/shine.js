// A button's hover highlight sits under the pointer: this keeps --mx and --my at the pointer's position within
// whichever button it's over. Touch has no hover, so only a mouse or pen moves it.
(() => {
  const follow = (e) => {
    if (e.pointerType === "touch") return;
    const button = e.target.closest?.(".button");
    if (!button) return;
    const box = button.getBoundingClientRect();
    button.style.setProperty("--mx", `${e.clientX - box.left}px`);
    button.style.setProperty("--my", `${e.clientY - box.top}px`);
  };
  document.addEventListener("pointerover", follow, { passive: true });
  document.addEventListener("pointermove", follow, { passive: true });
})();
