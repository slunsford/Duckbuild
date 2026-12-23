// Fields that only apply to some choices of another field.
//
// <input data-enabled-when="ref_kind:branch tag"> is enabled only while the
// field named ref_kind is set to branch or tag. Several conditions, separated
// by |, enable it when any holds: "mode:auto|dbt_mode:auto". A disabled field
// isn't submitted, and the server ignores it for the other choices too.

function syncDependents(form) {
  for (const input of form.querySelectorAll("[data-enabled-when]")) {
    const conditions = input.dataset.enabledWhen.split("|").map((c) => c.split(":"));
    const controls = conditions.map(([name]) => form.elements.namedItem(name));
    if (controls.some((c) => !c)) continue;
    const enabled = conditions.some(([, choices], i) => choices.split(" ").includes(controls[i].value));
    input.disabled = !enabled;
    input.closest(".field")?.classList.toggle("is-disabled", !enabled);
  }
}

const watched = new WeakSet();

function init(root) {
  const forms = [...root.querySelectorAll("form")];
  if (root.matches?.("form")) forms.push(root);
  for (const form of forms) {
    if (!form.querySelector("[data-enabled-when]")) continue;
    syncDependents(form);
    if (watched.has(form)) continue;
    watched.add(form);
    form.addEventListener("change", () => syncDependents(form));
  }
}

init(document);
document.addEventListener("htmx:load", (event) => init(event.target));

// Step editors: a list of steps that can grow, shrink and be dragged into order. A dbt step has a text input;
// the others are only a name with a hidden input. <fieldset data-steps> holds <ol data-step-rows> of rows, a
// [data-add-step="<kind>"] button for each kind of step and a <template data-step-template="<kind>"> with its row.

function renumber(rows) {
  rows.querySelectorAll("li").forEach((row, i) => {
    const label = row.querySelector("label");
    if (!label) return;
    const input = row.querySelector("input");
    input.id = `step-${i + 1}`;
    label.htmlFor = input.id;
  });
}

document.addEventListener("click", (event) => {
  const editor = event.target.closest("[data-steps]");
  if (!editor) return;
  const rows = editor.querySelector("[data-step-rows]");
  const add = event.target.closest("[data-add-step]");
  if (add) {
    const template = editor.querySelector(`[data-step-template="${add.dataset.addStep}"]`);
    // An empty dbt row is the starting row: the step added takes its place.
    const last = rows.lastElementChild;
    if (last?.querySelector("label") && !last.querySelector("input").value.trim()) last.remove();
    rows.append(template.content.firstElementChild.cloneNode(true));
    renumber(rows);
    const row = rows.lastElementChild;
    (row.querySelector("label") ? row.querySelector("input") : row.querySelector("[data-drag-step]")).focus();
    rows.closest("form")?.dispatchEvent(new Event("change", { bubbles: true }));
  } else if (event.target.closest("[data-remove-step]")) {
    const row = event.target.closest("li");
    if (rows.children.length === 1) {
      row.replaceWith(editor.querySelector('[data-step-template="dbt"]').content.firstElementChild.cloneNode(true));
    } else {
      (row.nextElementSibling || row.previousElementSibling).querySelector("[data-drag-step]").focus();
      row.remove();
    }
    renumber(rows);
  }
});

// Dragging a row by its handle. Pointer events, so mouse, pen and touch all work. The row follows the pointer and the
// others slide around it. It stays in the page throughout: a touch ends once the element it started on is taken out,
// even to be put back. From the keyboard, the focused handle moves its row with the arrow keys.
(() => {
  const still = matchMedia("(prefers-reduced-motion: reduce)");

  // Slide a row to where it now is from `offset` pixels away.
  const slide = (row, offset) =>
    offset && !still.matches
      ? row.animate([{ transform: `translateY(${offset}px)` }, { transform: "none" }], { duration: 180, easing: "ease-out" })
      : null;
  // Have a row where it is at once: a slide or a landing it was in the middle of is over.
  const settle = (row) => {
    for (const animation of row.getAnimations()) animation.cancel();
    row.classList.remove("is-dragging");
  };

  // Put a row before `next`, or last if that's null, by moving the rows in between past it.
  const place = (row, next) => {
    if (row.nextElementSibling === next) return;
    const others = [...row.parentElement.children].filter((other) => other !== row);
    const tops = others.map((other) => other.getBoundingClientRect().top);
    const down = !next || row.compareDocumentPosition(next) & Node.DOCUMENT_POSITION_FOLLOWING;
    while (row.nextElementSibling !== next) {
      if (down) row.before(row.nextElementSibling);
      else row.after(row.previousElementSibling);
    }
    others.forEach((other, i) => {
      settle(other);
      slide(other, tops[i] - other.getBoundingClientRect().top);
    });
  };

  document.addEventListener("pointerdown", (event) => {
    const handle = event.target.closest("[data-drag-step]");
    if (!handle || event.button !== 0) return;
    const row = handle.closest("li");
    const rows = row.parentElement;
    // Where a row is in the list, whatever it's sliding through.
    const top = (other) => other.offsetTop - rows.firstElementChild.offsetTop;
    event.preventDefault();
    handle.setPointerCapture(event.pointerId);
    settle(row);
    row.classList.add("is-dragging");
    const grip = event.clientY - rows.getBoundingClientRect().top - top(row);
    let offset = 0;

    const move = (e) => {
      const list = rows.getBoundingClientRect();
      const from = Math.min(Math.max(e.clientY - list.top - grip, 0), list.height - row.offsetHeight);
      const to = from + row.offsetHeight;
      // It passes another row once its edge is over that row's middle.
      const next = [...rows.children].find((other) => {
        if (other === row) return false;
        const above = other.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING;
        return (above ? from : to) < top(other) + other.offsetHeight / 2;
      }) ?? null;
      place(row, next);
      offset = from - top(row);
      row.style.transform = `translateY(${offset}px)`;
    };
    const end = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", end);
      handle.removeEventListener("pointercancel", end);
      row.style.transform = "";
      const landing = slide(row, offset);
      if (landing) landing.onfinish = () => row.classList.remove("is-dragging");
      else row.classList.remove("is-dragging");
      renumber(rows);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", end);
    handle.addEventListener("pointercancel", end);
  });

  document.addEventListener("keydown", (event) => {
    const handle = event.target.closest?.("[data-drag-step]");
    if (!handle || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    const row = handle.closest("li");
    const past = event.key === "ArrowUp" ? row.previousElementSibling : row.nextElementSibling;
    if (!past) return;
    const before = row.getBoundingClientRect().top;
    place(row, event.key === "ArrowUp" ? past : past.nextElementSibling);
    settle(row);
    slide(row, before - row.getBoundingClientRect().top);
    renumber(row.parentElement);
  });
})();

// A field whose placeholder shows the value of another, as a share's name shows the database it's made from
// until one is typed: <input data-placeholder-from="database">.
(() => {
  document.addEventListener("change", (event) => {
    const control = event.target;
    if (!control.form || !control.name) return;
    for (const input of control.form.querySelectorAll(`[data-placeholder-from="${control.name}"]`)) {
      input.placeholder = control.value;
    }
  });
})();

// A Cancel button inside a <details> closes it: <button type="button" data-close-details>.
(() => {
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-close-details]");
    if (button) button.closest("details").open = false;
  });
})();

// A link to a <details> or a popover by its id (/admin/users#invite, from the command palette) opens it, with its first field
// focused: when the page loads, and when a link on the page changes the hash or names the one already in it.
(() => {
  const reveal = () => {
    const target = location.hash.length > 1 ? document.getElementById(decodeURIComponent(location.hash.slice(1))) : null;
    if (target instanceof HTMLDetailsElement) target.open = true;
    else if (target?.popover && !target.matches(":popover-open")) target.showPopover();
    else return;
    target.querySelector("input:not([type=hidden]), select, textarea")?.focus();
  };
  // A popover's form that came back with errors (data-reopen) opens again, at the first field to fix.
  const start = () => {
    const returned = document.querySelector("[popover][data-reopen]");
    if (!returned) return reveal();
    returned.showPopover();
    returned.querySelector(".has-error :is(input:not([type=hidden]), select, textarea)")?.focus();
  };
  // After load, since focus given while the page is still loading doesn't stay.
  if (document.readyState === "complete") start();
  else window.addEventListener("load", start, { once: true });
  window.addEventListener("hashchange", reveal);
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href*='#']");
    if (link && link.hash === location.hash && link.pathname === location.pathname) setTimeout(reveal);
  });
})();

// Repeating rows of fields, e.g. an environment's databases and shares: <div data-rows> holds <ol data-row-list>
// of rows, a [data-add-row] button, and a [data-remove-row] button in each row. With a <template data-row-template>
// the list can be empty, and adding copies the template; without one, adding copies the last row, emptied, and
// removing the last row only empties it, so there's always one to type into.
//
// In a row, an [data-alias] field follows its [data-alias-source] field (md:lookups → lookups) until it's typed in.
(() => {
  const aliasFor = (source) => {
    const path = source.trim();
    const name = path.endsWith(".duckdb")
      ? path.split("/").pop().slice(0, -".duckdb".length)
      : path.replace(/^md:/, "").replace(/^_share\//, "").split("/")[0];
    return name.toLowerCase().replace(/[^a-z0-9_]/g, "_").replace(/^(?=[0-9])/, "_");
  };

  document.addEventListener("input", (event) => {
    const field = event.target;
    if (field.matches?.("[data-alias]")) {
      field.toggleAttribute("data-typed", field.value !== "");
    } else if (field.matches?.("[data-alias-source]")) {
      const alias = field.closest("li")?.querySelector("[data-alias]");
      if (alias && !alias.hasAttribute("data-typed")) alias.placeholder = aliasFor(field.value) || "alias";
    }
  });

  document.addEventListener("click", (event) => {
    const rows = event.target.closest("[data-rows]");
    if (!rows) return;
    // Its own, not those of rows inside its rows.
    const list = rows.querySelector(":scope > [data-row-list]");
    const template = rows.querySelector(":scope > template[data-row-template]");
    if (event.target.closest("[data-add-row]")) {
      const row = template
        ? template.content.firstElementChild.cloneNode(true)
        : list.lastElementChild.cloneNode(true);
      if (!template) for (const input of row.querySelectorAll("input")) input.value = "";
      // A row's own key, for a radio button that chooses one of the rows, and for the rows inside it to say whose
      // they are.
      const key = `new-${Date.now()}`;
      for (const input of row.querySelectorAll("[data-row-key]")) input.value = key;
      const parent = list.closest("li")?.querySelector("[data-row-key]")?.value ?? key;
      for (const input of row.querySelectorAll("[data-parent-key]")) input.value = parent;
      list.append(row);
      row.querySelector("input, select")?.focus();
    } else if (event.target.closest("[data-remove-row]")) {
      const row = event.target.closest("li");
      if (template) {
        row.remove();
      } else if (list.children.length === 1) {
        for (const input of row.querySelectorAll("input")) input.value = "";
        row.querySelector("input")?.focus();
      } else {
        (row.nextElementSibling || row.previousElementSibling).querySelector("input")?.focus();
        row.remove();
      }
    }
  });
})();

// A grantee name suggests MotherDuck's default roles while the grant is to a role:
// <input data-role-list="<datalist id>"> beside a grantee_type select.
(() => {
  document.addEventListener("focusin", (event) => {
    const input = event.target.closest?.("[data-role-list]");
    if (!input) return;
    const type = input.form?.elements.namedItem("grantee_type");
    if (!type || type.value === "role") input.setAttribute("list", input.dataset.roleList);
    else input.removeAttribute("list");
  });
})();

// A choice that needs someone to tell: <p data-needs-recipients="notify"> under a select shows while that's what is
// chosen and the page's list of recipients, [data-recipients], isn't there. The form can't be saved meanwhile.
(() => {
  const sync = () => {
    const none = !document.querySelector("[data-recipients]");
    for (const text of document.querySelectorAll("[data-needs-recipients]")) {
      const select = text.closest(".field").querySelector("select");
      const needed = none && select.value === text.dataset.needsRecipients;
      text.hidden = !needed;
      select.setCustomValidity(needed ? text.textContent : "");
    }
  };
  sync();
  document.addEventListener("change", sync);
  document.addEventListener("htmx:load", sync);
})();
