// A form marked data-confirm asks before it submits: the first click marks its row of actions .is-confirming,
// and only a second click submits. What changes is in the markup: a .swap shows its second child instead of its
// first (Remove becomes Confirm; Rename gives way to a [data-confirm-cancel] Cancel). Each .swap is as wide as its
// wider child, so nothing moves. Cancel, Escape or a click anywhere else puts things back.
(() => {
  let armed = null; // { form, scope }

  const disarm = () => {
    if (!armed) return;
    armed.scope.classList.remove("is-confirming");
    armed = null;
  };

  const arm = (form) => {
    disarm();
    const scope = form.closest(".row-actions") ?? form.parentElement;
    armed = { form, scope };
    scope.classList.add("is-confirming");
    form.querySelector("button:not([type='button'])")?.focus();
  };

  document.addEventListener("submit", (e) => {
    const form = e.target.closest?.("form[data-confirm]");
    if (!form || armed?.form === form) return; // A second click on Confirm goes through.
    e.preventDefault();
    arm(form);
  }, true);

  document.addEventListener("click", (e) => {
    if (!armed) return;
    if (e.target.closest("[data-confirm-cancel]") || !armed.form.contains(e.target)) disarm();
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && armed) disarm();
  });
})();
