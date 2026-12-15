// The job form's environment picker: the type cards keep the choice, the hint under a merge or release job's
// trigger names the chosen environment, and a new job nobody has filled in yet starts over with the steps that suit it.
(() => {
  const ready = new WeakSet();
  const init = () => {
    const picker = document.querySelector("[data-job-environment]");
    if (!picker || ready.has(picker)) return;
    ready.add(picker);
    const kind = document.querySelector('input[name="job_type"]')?.value;
    // What the form holds apart from the environment, to tell whether anything in it was changed.
    const held = () => {
      const pairs = [...new FormData(picker.form)].filter(([name]) => name !== "environment_id");
      return JSON.stringify(pairs);
    };
    const start = location.pathname.endsWith("/jobs/new") ? held() : null;
    picker.addEventListener("change", () => {
      for (const hint of document.querySelectorAll("[data-follows]")) hint.hidden = hint.dataset.follows !== picker.value;
      // The type cards are links, so they follow the choice to keep it when a type is picked.
      const option = picker.selectedOptions[0].dataset;
      for (const card of document.querySelectorAll(".type-card")) {
        card.setAttribute("href", `${option.path}/jobs/new?type=${card.dataset.kind}`);
      }
      // Only one of Merge and Release is offered for an environment: a merge or release job moved to an environment
      // that gets the other becomes that one, with its own name and steps.
      // CI isn't offered where releases go, since no pull request merges there, so a CI job starts over as scheduled.
      const shipping = kind === "merge" || kind === "release";
      const fitting = shipping ? option.gitKind : kind === "ci" && option.gitKind === "release" ? "scheduled" : kind;
      if (fitting !== kind || held() === start) location.href = `${option.path}/jobs/new?type=${fitting}`;
    });
  };
  init();
  document.addEventListener("htmx:load", init);
})();

// Run Flights steps. Each row's settings are written into its hidden line, which is what the form sends: e.g.
// run flights --only orders customers --at-once 2 --every-run. A step that runs only the flights that changed stops the run when
// one fails unless told otherwise, and any other goes on, as duckbuild/steps.py has it.
(() => {
  const quote = (name) => (/^[\w@%+=:,./-]+$/.test(name) ? name : `'${name.replaceAll("'", `'"'"'`)}'`);
  const usual = (which) => (which === "changed" ? "stop" : "build");

  const drawChoices = (row) => {
    const box = row.querySelector("[data-flight-choices]");
    if (!box) return;
    const environment = document.querySelector("[data-job-environment]")?.value;
    const names = JSON.parse(document.querySelector("[data-flight-names]").textContent)[environment] || [];
    const chosen = JSON.parse(box.dataset.chosen);
    for (const old of box.querySelectorAll("label, p")) old.remove();
    for (const name of [...new Set([...names, ...chosen])]) {
      const label = document.createElement("label");
      label.className = "check";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = name;
      input.checked = chosen.includes(name);
      label.append(input, ` ${name}`);
      box.append(label);
    }
    if (!box.querySelector("label")) {
      const none = document.createElement("p");
      none.className = "muted";
      none.textContent = "No flights deployed yet.";
      box.append(none);
    }
  };

  const write = (row) => {
    const which = row.querySelector("[data-which]")?.value ?? "changed";
    const box = row.querySelector("[data-flight-choices]");
    const atOnce = row.querySelector("[data-at-once]").value.trim();
    const ifOneFails = row.querySelector("[data-if-one-fails]").value;
    const words = ["run flights"];
    if (which === "changed") words.push("--changed");
    if (which === "chosen") words.push("--only", ...JSON.parse(box.dataset.chosen).map(quote));
    if (atOnce) words.push("--at-once", quote(atOnce));
    if (ifOneFails !== usual(which)) words.push("--if-one-fails", ifOneFails);
    // Changed flights run whatever their cadence says.
    const everyRun = row.querySelector("[data-cadence-choice]");
    if (everyRun) everyRun.hidden = which === "changed";
    if (which !== "changed" && row.querySelector("[data-every-run]")?.value) words.push("--every-run");
    if (box) box.hidden = which !== "chosen";
    row.querySelector('input[name="steps"]').value = words.join(" ");
  };

  const init = () => {
    for (const row of document.querySelectorAll("[data-step-rows] [data-run-flights]")) {
      if (!row.querySelector("[data-flight-choices] :is(label, p)")) drawChoices(row);
    }
  };
  init();
  document.addEventListener("htmx:load", init);

  // Before the form hears of the change, so what it compares or sends is the new line.
  document.addEventListener(
    "input",
    (event) => {
      const row = event.target.closest?.("[data-run-flights]");
      if (!row) return;
      if (event.target.matches("[data-which]")) {
        row.querySelector("[data-if-one-fails]").value = usual(event.target.value);
      }
      if (event.target.matches('[data-flight-choices] input[type="checkbox"]')) {
        const box = row.querySelector("[data-flight-choices]");
        box.dataset.chosen = JSON.stringify([...box.querySelectorAll("input:checked")].map((i) => i.value));
      }
      write(row);
    },
    true,
  );
  document.addEventListener("change", (event) => {
    if (event.target.matches?.("[data-job-environment]")) {
      for (const row of document.querySelectorAll("[data-step-rows] [data-run-flights]")) drawChoices(row);
    }
  });
  document.addEventListener("click", (event) => {
    if (!event.target.closest('[data-add-step="run_flights"]')) return;
    // forms.js has added the row by now: its listener is on the document too, and was there first.
    setTimeout(() => {
      init();
      // A scheduled job that runs flights builds what they loaded, unless it's told not to.
      const landed = document.querySelector('input[name="landed_only"]');
      if (landed && !landed.checked) {
        landed.checked = true;
        landed.dispatchEvent(new Event("change", { bubbles: true }));
      }
    });
  });
})();
