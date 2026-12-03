"""Push notifications on a person's devices: turning them on from the Account page, and what the browser needs.

The service worker has to be served from the site's root to receive pushes for the whole app, so it's a route rather
than a static file. The web app manifest lets a phone add the app to its Home Screen, which is how iOS allows web
push.
"""

import json
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse, RedirectResponse, Response

from duckbuild import audit, push
from duckbuild.web.context import NotFound, Public, Viewer

router = APIRouter()

SERVICE_WORKER = """// Shows the alerts this instance pushes, and opens the run when one is tapped.
self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = { body: event.data && event.data.text() }; }
  event.waitUntil(self.registration.showNotification(data.title || "Alert", {
    body: data.body || "",
    tag: data.tag,
    icon: "/brand/icon-192.png",
    data: { url: data.url || "/" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL((event.notification.data && event.notification.data.url) || "/", self.location.origin);
  // Only this site's own pages: a push can't send the browser anywhere else.
  const target = url.origin === self.location.origin ? url.href : self.location.origin + "/";
  event.waitUntil((async () => {
    const open = await clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of open) {
      if (client.url === target && "focus" in client) return client.focus();
    }
    return clients.openWindow(target);
  })());
});
"""


@router.get("/sw.js", include_in_schema=False)
def service_worker() -> Response:
    return Response(
        SERVICE_WORKER,
        media_type="text/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@router.get("/manifest.webmanifest", include_in_schema=False)
def manifest(ctx: Public) -> Response:
    name = ctx.instance["name"]
    body: dict[str, Any] = {
        "name": name,
        "short_name": name[:12],
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "theme_color": ctx.instance["accent_color"],
        "background_color": "#ffffff",
    }
    if version := ctx.instance["icon_version"]:
        body["icons"] = [
            {
                "src": f"/brand/{name}?v={version}",
                "sizes": f"{size}x{size}",
                "type": "image/png",
                "purpose": purpose,
            }
            for name, size, purpose in (
                ("icon-192.png", 192, "any"),
                ("icon-512.png", 512, "any"),
                ("icon-maskable-512.png", 512, "maskable"),
            )
        ]
    return Response(json.dumps(body), media_type="application/manifest+json")


@router.post("/account/push")
async def subscribe(ctx: Viewer) -> Response:
    """Keep this browser's subscription, sent by the Account page's script as JSON."""
    assert ctx.user is not None
    try:
        data = await ctx.request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return JSONResponse({"error": "Send the browser's subscription as JSON."}, status_code=400)
    try:
        sub_id = push.subscribe(ctx.conn, ctx.user["id"], data, ctx.request.headers.get("user-agent", ""))
    except push.Invalid as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    audit.record(ctx.conn, ctx.user["id"], "push.subscribe", "user", ctx.user["id"], {"device": sub_id})
    return JSONResponse({"id": sub_id})


def _device(ctx: Viewer, device_id: int) -> dict[str, Any]:
    assert ctx.user is not None
    row = ctx.conn.execute(
        "select id, label from push_subscriptions where id = %s and user_id = %s", (device_id, ctx.user["id"])
    ).fetchone()
    if row is None:
        raise NotFound()
    return row


@router.post("/account/push/{device_id}/test")
def send_test(device_id: int, ctx: Viewer) -> Response:
    assert ctx.user is not None
    _device(ctx, device_id)
    push.queue_test(ctx.conn, ctx.user["id"], device_id, ctx.settings.base_url, ctx.instance["name"])
    return RedirectResponse("/account?push=test#notifications", status_code=303)


@router.post("/account/push/{device_id}/delete")
def remove(device_id: int, ctx: Viewer) -> Response:
    assert ctx.user is not None
    device = _device(ctx, device_id)
    ctx.conn.execute("delete from push_subscriptions where id = %s", (device_id,))
    audit.record(ctx.conn, ctx.user["id"], "push.remove", "user", ctx.user["id"], {"device": device["label"]})
    return RedirectResponse("/account#notifications", status_code=303)
