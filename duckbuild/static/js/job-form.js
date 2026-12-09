// The job form's environment picker: the type cards keep the choice, the hint under a merge or release job's
// trigger names the chosen environment, and the defer target, if it was the environment the job started in,
// follows the choice.
(() => {
  const ready = new WeakSet();
  const init = () => {
    const picker = document.querySelector("[data-job-environment]");
    if (!picker || ready.has(picker)) return;
    ready.add(picker);
    const defer = document.getElementById("defer_environment_id");
    const kind = document.querySelector('input[name="job_type"]')?.value;
    let previous = picker.value;
    picker.addEventListener("change", () => {
      for (const hint of document.querySelectorAll("[data-follows]")) hint.hidden = hint.dataset.follows !== picker.value;
      if (defer && defer.value === previous) defer.value = picker.value;
      previous = picker.value;
      // The type cards are links, so they follow the choice to keep it when a type is picked.
      const option = picker.selectedOptions[0].dataset;
      for (const card of document.querySelectorAll(".type-card")) {
        card.setAttribute("href", `${option.path}/jobs/new?type=${card.dataset.kind}`);
      }
      // Only one of Merge and Release is offered for an environment: a merge or release job moved to an environment
      // that gets the other becomes that one, with its own name and steps.
      if ((kind === "merge" || kind === "release") && kind !== option.gitKind) {
        location.href = `${option.path}/jobs/new?type=${option.gitKind}`;
      }
    });
  };
  init();
  document.addEventListener("htmx:load", init);
})();
