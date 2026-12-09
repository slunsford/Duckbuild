// The dashboard's setup checklist folds away. A cookie keeps the steps it was folded on, so the server renders it
// folded next time, and opens it again once a step it didn't have is left to do, such as a token MotherDuck refused.
(() => {
  document.addEventListener("toggle", (event) => {
    const list = event.target;
    if (!list.matches?.(".setup-checklist")) return;
    const value = list.open ? "" : list.dataset.key;
    document.cookie = `duckbuild_setup=${value}; path=/; max-age=${value ? 31536000 : 0}; samesite=lax`;
  }, true);
})();
