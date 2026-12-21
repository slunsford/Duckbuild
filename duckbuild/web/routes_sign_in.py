"""How people sign in: the Sign-in settings, and single sign-on through an OIDC provider."""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form
from fastapi.responses import JSONResponse, RedirectResponse, Response

from duckbuild import audit, auth, entra, hosts, oidc
from duckbuild.oidc import OIDCError
from duckbuild.web.context import Admin, Ctx, NotFound, Public
from duckbuild.web.routes_auth import _safe_next, _set_session

router = APIRouter()

CALLBACK = "/auth/oidc/callback"
NEW_ACCOUNTS = {
    "invite": "Invited people only",
    "viewer": "Anyone from the provider, as a Viewer",
}


def _redirect_uri(ctx: Ctx) -> str:
    return ctx.settings.base_url + CALLBACK


# Signing in


@router.get("/auth/oidc/start")
def start(ctx: Public, next: str | None = None) -> Response:
    if ctx.instance["sign_in_method"] != "oidc":
        return RedirectResponse("/login", status_code=303)
    try:
        url = oidc.begin(ctx.conn, ctx.instance, _redirect_uri(ctx), next_path=_safe_next(next))
    except OIDCError as e:
        return ctx.render("auth/login.html", next=_safe_next(next), error=str(e), status_code=502)
    return RedirectResponse(url, status_code=303)


@router.get(CALLBACK)
def callback(
    ctx: Public,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> Response:
    try:
        login = oidc.take(ctx.conn, state)
    except OIDCError as e:
        return ctx.render("auth/login.html", next="/", error=str(e), status_code=400)
    try:
        if error or not code:
            raise OIDCError(f"The provider said: {error_description or error or 'no code came back'}")
        identity = oidc.finish(
            ctx.conn, ctx.instance, login, code, _redirect_uri(ctx), ctx.settings.sign_in_key
        )
        if login["purpose"] == "setup":
            user_id = oidc.finish_setup(ctx.conn, login, identity)
            response = RedirectResponse("/", status_code=303)
            _set_session(response, ctx, auth.create_session(ctx.conn, user_id))
            oidc.signed_in(ctx.conn, user_id, identity)
            return response
        if login["purpose"] == "test":
            if ctx.user is None or ctx.user["id"] != login["user_id"]:
                raise OIDCError(f"Sign in to {ctx.instance['name']} as the admin who started the test.")
            oidc.finish_test(ctx.conn, login, identity)
            oidc.signed_in(ctx.conn, ctx.user["id"], identity)
            audit.record(
                ctx.conn, ctx.user["id"], "sign_in.test", "instance", None, {"identity": identity.email}
            )
            return RedirectResponse("/admin/sign-in?tested=1", status_code=303)
        if ctx.instance["sign_in_method"] != "oidc":
            raise OIDCError("This instance signs in with passkeys.")
        user_id = oidc.account_for(ctx.conn, identity, ctx.instance["oidc_new_accounts"])
    except OIDCError as e:
        if login["purpose"] == "setup":
            return _setup_page(ctx, error=f"Signing in didn't work. {e}", status=400)
        if login["purpose"] == "test" and ctx.user is not None:
            return _page(ctx, error=f"The test sign-in didn't work. {e}", status=400)
        return ctx.render("auth/login.html", next=login["next"], error=str(e), status_code=400)
    oidc.signed_in(ctx.conn, user_id, identity)
    hosts.oidc_signed_in(ctx.conn, ctx.settings.rp_id)
    response = RedirectResponse(_safe_next(login["next"]), status_code=303)
    _set_session(response, ctx, auth.create_session(ctx.conn, user_id))
    return response


@router.get("/oidc/jwks.json")
def jwks(ctx: Public) -> Response:
    return JSONResponse(oidc.jwks(ctx.conn), headers={"Cache-Control": "public, max-age=300"})


# First-install setup through single sign-on, for an instance that never uses passkeys


class ProviderForm:
    """The provider fields of a posted form, as a dependency: `oidc_provider`, then `oidc_<field>` for each."""

    def __init__(
        self,
        oidc_provider: Annotated[str | None, Form()] = None,
        oidc_tenant: Annotated[str, Form()] = "",
        oidc_domain: Annotated[str, Form()] = "",
        oidc_server: Annotated[str, Form()] = "",
        oidc_realm: Annotated[str, Form()] = "",
        oidc_issuer: Annotated[str, Form()] = "",
    ) -> None:
        self.provider = oidc_provider
        self.fields = {
            "tenant": oidc_tenant,
            "domain": oidc_domain,
            "server": oidc_server,
            "realm": oidc_realm,
            "issuer": oidc_issuer,
        }


def _saved_form(instance: dict[str, Any]) -> dict[str, str]:
    provider = instance["oidc_provider"]
    return {
        "oidc_provider": provider,
        **{f"oidc_{k}": v for k, v in oidc.fields_for(provider, instance["oidc_issuer"]).items()},
        "oidc_client_id": instance["oidc_client_id"] or "",
        "oidc_display_name": instance["oidc_display_name"] or "",
        "oidc_new_accounts": instance["oidc_new_accounts"],
    }


def _posted_form(posted: ProviderForm, client_id: str, display_name: str) -> dict[str, str]:
    return {
        "oidc_provider": posted.provider or "",
        **{f"oidc_{k}": v for k, v in posted.fields.items()},
        "oidc_client_id": client_id,
        "oidc_display_name": display_name,
    }


def _checked_provider(posted: ProviderForm, client_id: str) -> tuple[str, str]:
    """The issuer and client ID, once the provider answers at that issuer. Raises OIDCError."""
    issuer, client_id = oidc.issuer_for(posted.provider or "", posted.fields), client_id.strip()
    if not client_id or len(client_id) > 200:
        raise OIDCError(
            "Enter the client ID of the app registration (in Entra ID, its Application (client) ID)."
        )
    oidc.discover(issuer, fresh=True)
    return issuer, client_id


BAD_CODE = "That code doesn't match. Use the latest code from the container log."


def _setup_page(
    ctx: Ctx, *, form: dict[str, str] | None = None, code: str = "", error: str | None = None, status=200
) -> Response:
    if auth.setup_done(ctx.conn):
        return RedirectResponse("/", status_code=303)
    instance = ctx.conn.execute("select * from instance").fetchone()
    assert instance is not None
    key = oidc.newest_key(ctx.conn) if oidc.configured(instance) else None
    return ctx.render(
        "auth/setup_sso.html",
        form=form or _saved_form(instance),
        providers=oidc.PROVIDERS,
        code=code,
        key=key,
        thumbprint=oidc.thumbprint(key["certificate_pem"]) if key else None,
        provider=oidc.provider_name(instance),
        provider_key=instance["oidc_provider"],
        redirect_uri=_redirect_uri(ctx),
        jwks_url=ctx.settings.base_url + "/oidc/jwks.json",
        error=error,
        status_code=status,
    )


@router.get("/setup/sso")
def setup_sso(ctx: Public) -> Response:
    return _setup_page(ctx)


@router.post("/setup/sso")
def setup_sso_provider(
    ctx: Public,
    code: Annotated[str, Form()],
    posted: Annotated[ProviderForm, Depends()],
    oidc_client_id: Annotated[str, Form()],
    oidc_display_name: Annotated[str, Form()] = "",
) -> Response:
    """Save the provider and make the certificate to upload there. Gated, like passkey setup, by the code from the
    container log."""
    form = _posted_form(posted, oidc_client_id, oidc_display_name)
    if auth.setup_done(ctx.conn):
        return RedirectResponse("/", status_code=303)
    if not auth.check_setup_code(ctx.conn, code):
        return _setup_page(ctx, form=form, error=BAD_CODE, status=403)
    try:
        oidc.check_sign_in_key(ctx.settings.sign_in_key)
        issuer, client_id = _checked_provider(posted, oidc_client_id)
    except OIDCError as e:
        return _setup_page(ctx, form=form, code=code, error=str(e), status=422)
    ctx.conn.execute(
        "update instance set oidc_provider = %s, oidc_issuer = %s, oidc_client_id = %s, oidc_display_name = %s",
        (posted.provider, issuer, client_id, oidc_display_name.strip()[:60] or None),
    )
    # Keep a certificate that's already been made: it may be uploaded to the provider by now.
    if not oidc.usable(oidc.newest_key(ctx.conn), ctx.settings.sign_in_key):
        oidc.make_key(ctx.conn, ctx.settings.rp_id, ctx.settings.sign_in_key)
    return _setup_page(ctx, code=code)


@router.get("/setup/sso/certificate.pem")
def setup_certificate(ctx: Public) -> Response:
    # Only a certificate, the public half, which the JWKS URL publishes anyway.
    key = oidc.newest_key(ctx.conn)
    if auth.setup_done(ctx.conn) or key is None:
        raise NotFound()
    return _pem(ctx, key)


@router.post("/setup/sso/sign-in")
def setup_sso_sign_in(ctx: Public, code: Annotated[str, Form()]) -> Response:
    """Sign in at the provider. The person who does becomes the first admin."""
    if auth.setup_done(ctx.conn):
        return RedirectResponse("/", status_code=303)
    if not auth.check_setup_code(ctx.conn, code):
        return _setup_page(ctx, error=BAD_CODE, status=403)
    key = oidc.newest_key(ctx.conn)
    if key is None or not oidc.configured(ctx.instance):
        return _setup_page(ctx, code=code, error="Save the provider's settings first.", status=422)
    try:
        url = oidc.begin(ctx.conn, ctx.instance, _redirect_uri(ctx), purpose="setup", key_id_=key["id"])
    except OIDCError as e:
        return _setup_page(ctx, code=code, error=str(e), status=502)
    return RedirectResponse(url, status_code=303)


def _pem(ctx: Ctx, key: dict[str, Any]) -> Response:
    return Response(
        key["certificate_pem"],
        media_type="application/x-pem-file",
        headers={
            "Content-Disposition": f'attachment; filename="{ctx.settings.rp_id}-sign-in-{key["id"]}.pem"'
        },
    )


# The Sign-in settings page


def _page(
    ctx: Ctx,
    *,
    form: dict[str, Any] | None = None,
    error: str | None = None,
    notice: str | None = None,
    app_form: dict[str, str] | None = None,
    app_errors: dict[str, str] | None = None,
    status=200,
) -> Response:
    assert ctx.user is not None
    me = ctx.conn.execute(
        "select oidc_issuer, oidc_subject from users where id = %s", (ctx.user["id"],)
    ).fetchone()
    assert me is not None
    keys = oidc.keys(ctx.conn)
    linked = bool(me["oidc_subject"]) and me["oidc_issuer"] == ctx.instance["oidc_issuer"]
    without_passkeys = ctx.conn.execute(
        "select display_name from users u where kind = 'person' and disabled_at is null"
        " and not exists (select 1 from passkeys p where p.user_id = u.id) order by display_name"
    ).fetchall()
    return ctx.render(
        "admin/sign_in.html",
        settings_section="/admin/sign-in",
        form=form or _saved_form(ctx.instance),
        providers=oidc.PROVIDERS,
        passkey_days=oidc.PASSKEY_WINDOW.days,
        new_accounts=NEW_ACCOUNTS,
        configured=oidc.configured(ctx.instance),
        keys=keys,
        verified=any(k["verified_at"] for k in keys),
        # One that can't be decrypted can't be tested, so a new one can be made in its place.
        waiting=bool(keys)
        and keys[0]["verified_at"] is None
        and oidc.usable(oidc.newest_key(ctx.conn), ctx.settings.sign_in_key),
        unencrypted=any(k["unencrypted"] for k in keys),
        linked=linked,
        without_passkeys=[r["display_name"] for r in without_passkeys],
        redirect_uri=_redirect_uri(ctx),
        jwks_url=ctx.settings.base_url + "/oidc/jwks.json",
        provider=oidc.provider_name(ctx.instance),
        entra_apps=ctx.conn.execute("select * from entra_apps order by lower(name)").fetchall(),
        entra_accepted=entra.accepted(ctx.instance),
        app_form=app_form or {"app_name": "", "app_client_id": ""},
        app_errors=app_errors or {},
        error=error,
        notice=notice
        or (
            "Test sign-in worked. You're linked to your account at the provider."
            if ctx.request.query_params.get("tested")
            else None
        ),
        status_code=status,
    )


@router.get("/admin/sign-in")
def sign_in_settings(ctx: Admin) -> Response:
    return _page(ctx)


@router.post("/admin/sign-in/provider")
def save_provider(
    ctx: Admin,
    posted: Annotated[ProviderForm, Depends()],
    oidc_display_name: Annotated[str, Form()] = "",
    oidc_new_accounts: Annotated[str, Form()] = "invite",
    oidc_client_id: Annotated[str | None, Form()] = None,
) -> Response:
    """Save the provider's settings. The provider, issuer and client ID only change while people sign in with
    passkeys, so a mistake there can't lock everyone out."""
    instance = ctx.instance
    locked = instance["sign_in_method"] == "oidc" or posted.provider is None or oidc_client_id is None
    form = {
        **(_saved_form(instance) if locked else _posted_form(posted, oidc_client_id or "", "")),
        "oidc_display_name": oidc_display_name,
        "oidc_new_accounts": oidc_new_accounts,
    }
    provider = instance["oidc_provider"]
    issuer, client_id = instance["oidc_issuer"], instance["oidc_client_id"]
    try:
        if oidc_new_accounts not in NEW_ACCOUNTS:
            raise OIDCError("Choose who can sign in.")
        if not locked:
            if oidc.newest_key(ctx.conn) is None:
                oidc.check_sign_in_key(ctx.settings.sign_in_key)
            issuer, client_id = _checked_provider(posted, oidc_client_id or "")
            provider = posted.provider
    except OIDCError as e:
        return _page(ctx, form=form, error=str(e), status=422)
    changed = (issuer, client_id) != (instance["oidc_issuer"], instance["oidc_client_id"])
    ctx.conn.execute(
        "update instance set oidc_provider = %s, oidc_issuer = %s, oidc_client_id = %s, oidc_display_name = %s,"
        " oidc_new_accounts = %s",
        (provider, issuer, client_id, oidc_display_name.strip()[:60] or None, oidc_new_accounts),
    )
    if changed:
        # Another provider or app: every key needs a test sign-in against it again.
        ctx.conn.execute("update oidc_keys set verified_at = null")
    if oidc.newest_key(ctx.conn) is None:
        oidc.make_key(ctx.conn, ctx.settings.rp_id, ctx.settings.sign_in_key)
    assert ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "sign_in.provider",
        "instance",
        None,
        {"provider": provider, "issuer": issuer, "client_id": client_id, "new_accounts": oidc_new_accounts},
    )
    return RedirectResponse("/admin/sign-in", status_code=303)


GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@router.post("/admin/sign-in/apps")
def add_entra_app(
    ctx: Admin, app_name: Annotated[str, Form()] = "", app_client_id: Annotated[str, Form()] = ""
) -> Response:
    """Allow an app to call the API with the Entra ID access tokens of the people it signs in (entra.py)."""
    form = {"app_name": app_name.strip(), "app_client_id": app_client_id.strip().lower()}
    errors = {}
    if not 1 <= len(form["app_name"]) <= 80:
        errors["app_name"] = "Between 1 and 80 characters."
    if not GUID.fullmatch(form["app_client_id"]):
        errors["app_client_id"] = "An Application (client) ID, like 00000000-0000-0000-0000-000000000000."
    elif form["app_client_id"] == (ctx.instance["oidc_client_id"] or "").lower():
        errors["app_client_id"] = f"That's {ctx.instance['name']}'s own client ID. Add the app that calls it."
    row = None
    if not errors:
        row = ctx.conn.execute(
            "insert into entra_apps (name, client_id) values (%s, %s) on conflict do nothing returning id",
            (form["app_name"], form["app_client_id"]),
        ).fetchone()
        if row is None:
            errors["app_name"] = "Another app has this name or client ID."
    if errors:
        return _page(ctx, app_form=form, app_errors=errors, status=422)
    assert ctx.user is not None and row is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "entra_app.add",
        "entra_app",
        row["id"],
        {"name": form["app_name"], "client_id": form["app_client_id"]},
    )
    return RedirectResponse("/admin/sign-in#api-access", status_code=303)


@router.post("/admin/sign-in/apps/{app_id}/remove")
def remove_entra_app(app_id: int, ctx: Admin) -> Response:
    """Stop taking an app's Entra tokens. Each person's token for it goes too."""
    row = ctx.conn.execute(
        "delete from entra_apps where id = %s returning name, client_id", (app_id,)
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "entra_app.remove", "entra_app", app_id, dict(row))
    return RedirectResponse("/admin/sign-in#api-access", status_code=303)


@router.post("/admin/sign-in/keys")
def new_key(ctx: Admin) -> Response:
    """A new certificate, used once a test sign-in with it works: to rotate before the current one expires."""
    newest = oidc.newest_key(ctx.conn)
    if (
        newest is None
        or newest["verified_at"] is not None
        or not oidc.usable(newest, ctx.settings.sign_in_key)
    ):
        try:
            oidc.make_key(ctx.conn, ctx.settings.rp_id, ctx.settings.sign_in_key)
        except OIDCError as e:
            return _page(ctx, error=str(e), status=422)
        assert ctx.user is not None
        audit.record(ctx.conn, ctx.user["id"], "sign_in.key", "instance", None)
    return RedirectResponse("/admin/sign-in#certificate", status_code=303)


@router.get("/admin/sign-in/keys/{key_id}/certificate.pem")
def certificate(key_id: int, ctx: Admin) -> Response:
    row = ctx.conn.execute("select id, certificate_pem from oidc_keys where id = %s", (key_id,)).fetchone()
    if row is None:
        raise NotFound()
    return _pem(ctx, row)


@router.post("/admin/sign-in/test")
def test(ctx: Admin) -> Response:
    """Sign in at the provider with the newest certificate. Success links this admin and puts that key in use."""
    key = oidc.newest_key(ctx.conn)
    if key is None or not oidc.configured(ctx.instance):
        return _page(ctx, error="Save the provider's settings first.", status=422)
    assert ctx.user is not None
    try:
        url = oidc.begin(
            ctx.conn,
            ctx.instance,
            _redirect_uri(ctx),
            purpose="test",
            user_id=ctx.user["id"],
            key_id_=key["id"],
        )
    except OIDCError as e:
        return _page(ctx, error=str(e), status=502)
    return RedirectResponse(url, status_code=303)


@router.post("/admin/sign-in/method")
def set_method(ctx: Admin, method: Annotated[str, Form()]) -> Response:
    assert ctx.user is not None
    if method == "oidc":
        me = ctx.conn.execute(
            "select oidc_issuer, oidc_subject from users where id = %s", (ctx.user["id"],)
        ).fetchone()
        ready = (
            oidc.configured(ctx.instance)
            and oidc.signing_key(ctx.conn) is not None
            and me is not None
            and me["oidc_subject"] is not None
            and me["oidc_issuer"] == ctx.instance["oidc_issuer"]
        )
        if not ready:
            return _page(ctx, error="Test sign-in first, so you know you can get back in.", status=422)
    elif method != "passkeys":
        return _page(ctx, error="Choose passkeys or single sign-on.", status=422)
    if method != ctx.instance["sign_in_method"]:
        ctx.conn.execute("update instance set sign_in_method = %s", (method,))
        audit.record(ctx.conn, ctx.user["id"], "sign_in.method", "instance", None, {"method": method})
    return RedirectResponse("/admin/sign-in", status_code=303)
