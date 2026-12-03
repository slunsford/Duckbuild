// Fills a slug field from the name typed beside it, until the slug is changed by hand. A field opts in with
// data-slug-from="<name of the field to follow>". On a saved record it follows only while the slug is still the
// one its saved name makes, so a slug that was chosen by hand is left alone.
(() => {
  const slugify = (text) =>
    text
      .normalize("NFKD")
      .replace(/[̀-ͯ]/g, "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^[^a-z]+/, "")
      .replace(/-+$/, "")
      .slice(0, 40)
      .replace(/-+$/, "");

  const follow = (slug) => {
    const source = slug.form?.elements[slug.dataset.slugFrom];
    if (!source) return;
    // Following while the slug is empty or still what the name would make; typing a different one stops it.
    let following = slug.value === "" || slug.value === slugify(source.value);
    source.addEventListener("input", () => {
      if (following) slug.value = slugify(source.value);
    });
    slug.addEventListener("input", () => {
      following = slug.value === "" || slug.value === slugify(source.value);
    });
  };

  if (typeof document !== "undefined") {
    // Fired for the whole page once it has loaded, then for anything swapped in.
    document.addEventListener("htmx:load", (event) => {
      for (const slug of event.target.querySelectorAll("[data-slug-from]")) follow(slug);
    });
  }
  if (typeof globalThis !== "undefined") globalThis.__slugify = slugify;
})();
