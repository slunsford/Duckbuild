// Notifications on this device, from the Account page's [data-push] block: registers the service worker, asks
// for permission, subscribes with the instance's key and sends the subscription to /account/push.
//
// iOS offers push only to an app added to the Home Screen; elsewhere it's in the browser. Where there's no
// PushManager, the block says why instead of showing the button.

(() => {
  const block = document.querySelector("[data-push]");
  if (!block) return;
  const button = block.querySelector("[data-push-enable]");
  const error = block.querySelector('[role="alert"]');
  const unsupported = block.querySelector("[data-push-unsupported]");

  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
    unsupported.hidden = false;
    return;
  }

  function keyBytes(base64url) {
    const base64 = (base64url + "=".repeat((4 - (base64url.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/");
    return Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
  }

  function show(message) {
    error.textContent = message;
    error.hidden = !message;
  }

  async function current() {
    const registration = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    await navigator.serviceWorker.ready;
    return { registration, subscription: await registration.pushManager.getSubscription() };
  }

  async function enable() {
    show("");
    button.disabled = true;
    try {
      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        throw new Error("Notifications are blocked for this site. Allow them in the browser's settings, then try again.");
      }
      const { registration } = await current();
      const subscription = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: keyBytes(block.dataset.pushKey),
      });
      const response = await fetch("/account/push", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(subscription.toJSON()),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.error || "Couldn't turn notifications on. Please try again.");
      window.location.assign("/account#notifications");
      window.location.reload();
    } catch (e) {
      show(e.message);
      button.disabled = false;
    }
  }

  current()
    .then(({ subscription }) => {
      const row = subscription && document.querySelector(`[data-push-endpoint="${CSS.escape(subscription.endpoint)}"]`);
      if (row) {
        row.querySelector("[data-push-this]").hidden = false;
        return;
      }
      button.hidden = false;
      button.addEventListener("click", enable);
    })
    .catch(() => {
      button.hidden = false;
      button.addEventListener("click", enable);
    });
})();
