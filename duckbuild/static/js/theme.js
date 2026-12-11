// The theme: the system's, light or dark. The sidebar's toggle goes through them and the command palette offers each. A cookie
// keeps the choice, so the server renders the next page in it; the colors follow the data-theme attribute (tokens.css).
(() => {
  const root = document.documentElement;
  const toggle = document.querySelector(".theme-toggle");
  if (!toggle) return;
  const themes = JSON.parse(toggle.dataset.themes);
  const DARK_SOURCE = { system: "(prefers-color-scheme: dark)", light: "not all", dark: "all" };

  function show(name) {
    const theme = themes.find((t) => t.name === name) ?? themes[0];
    // Everything changes at once, rather than each element fading at its own pace.
    const loading = root.classList.contains("is-loading");
    root.classList.add("is-loading");
    root.dataset.theme = theme.name;
    toggle.querySelector("i").className = theme.icon;
    toggle.querySelector("span").textContent = theme.label;
    toggle.dataset.tip = theme.label;
    // Pictures with a dark version go by the system's theme unless told otherwise.
    for (const source of document.querySelectorAll("[data-dark-source]")) source.media = DARK_SOURCE[theme.name];
    void root.offsetHeight;
    if (!loading) root.classList.remove("is-loading");
  }

  function choose(name) {
    document.cookie = `duckbuild_theme=${name}; path=/; max-age=31536000; samesite=lax`;
    show(name);
  }

  document.addEventListener("click", (event) => {
    const option = event.target.closest("[data-set-theme]");
    if (option) choose(option.dataset.setTheme);
    else if (event.target.closest(".theme-toggle")) {
      const current = themes.findIndex((t) => t.name === root.dataset.theme);
      choose(themes[(current + 1) % themes.length].name);
    }
  });

  // A page brought back from the history may have been left in another theme.
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) show(document.cookie.match(/(?:^|; )duckbuild_theme=(\w+)/)?.[1]);
  });
})();
