// The job form's environment picker: the type cards keep the choice, the merge badge and "follows" hint under the merge trigger names the chosen environment,
// and a merge job's default name, and the defer target, if it was the environment the job started in, follows the choice.
(() => {
  const picker = document.querySelector("[data-job-environment]");
  if (!picker) return;
  const defer = document.getElementById("defer_environment_id");
  const name = document.getElementById("name");
  const merge = document.querySelector('input[name="job_type"]')?.value === "merge";
  let previous = picker.value;
  let previousName = picker.selectedOptions[0].dataset.mergeName;
  picker.addEventListener("change", () => {
    // A merge job's untouched default name follows what the environment follows: merge build or release build.
    const mergeName = picker.selectedOptions[0].dataset.mergeName;
    if (merge && name && name.value === previousName) name.value = mergeName;
    previousName = mergeName;
    // The Merge/Release badge says which, by what the chosen environment follows.
    for (const badge of document.querySelectorAll("[data-merge-badge]")) {
      const word = picker.selectedOptions[0].dataset.mergeWord;
      badge.lastChild.textContent = word;
      badge.querySelector("i").className = `fa-solid ${word === "Release" ? "fa-tag" : "fa-code-merge"}`;
    }
    for (const hint of document.querySelectorAll("[data-follows]")) hint.hidden = hint.dataset.follows !== picker.value;
    if (defer && defer.value === previous) defer.value = picker.value;
    previous = picker.value;
    // The type cards are links, so they follow the choice to keep it when a type is picked.
    const slug = picker.selectedOptions[0].dataset.slug;
    for (const card of document.querySelectorAll(".job-type")) {
      card.setAttribute("href", card.getAttribute("href").replace(/^\/environments\/[^/]+/, `/environments/${slug}`));
    }
  });
})();
