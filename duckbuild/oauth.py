"""OAuth for MCP clients that can't take a pasted token, such as claude.ai's and ChatGPT's connectors.

Duckbuild is its own authorization server, built on the MCP SDK's handlers, with this module as their provider. A
client registers itself (RFC 7591), then sends a person to /oauth/authorize, which keeps the request and sends them on
to /oauth/approve. There they sign in as usual and choose what the client may do and which projects it reaches, as
they would for a token; approving gives the client a code it exchanges, with PKCE, for an access token and a refresh
token. Registering grants nothing, and a client no one approves within a day is deleted.

A grant is an API token (tokens.py) like any other, so it acts as the person who approved it, capped by their role,
and is listed on their account page under Connected Apps, where they can revoke it. Its access token lasts an hour;
the refresh token gets a new one, and both are replaced each time. A grant ends when it goes 90 days without a
refresh. Only hashes of the tokens and codes are kept.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import anyio
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.shared.auth import OAuthClientInformationFull, OAuthMetadata, OAuthToken, ProtectedResourceMetadata
from psycopg.types.json import Jsonb
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp

from duckbuild import audit, auth, branding, tokens
from duckbuild.db import Conn
from duckbuild.settings import Settings

# The scopes a client can ask for: an API token's control scopes and query.
SCOPES = (*tokens.CONTROL_SCOPES, "query")
ACCESS_LIFETIME = timedelta(hours=1)
GRANT_LIFETIME = timedelta(days=90)
REQUEST_LIFETIME = timedelta(minutes=10)
CODE_LIFETIME = timedelta(minutes=5)
UNUSED_CLIENT_LIFETIME = timedelta(days=1)
DEFAULT_NAME = "MCP client"
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
UNSAFE_SCHEMES = {"javascript", "data", "vbscript", "file", "blob", "about", "ftp", "ws", "wss"}

AUTHORIZE_PATH = "/oauth/authorize"
TOKEN_PATH = "/oauth/token"
REGISTER_PATH = "/oauth/register"
REVOKE_PATH = "/oauth/revoke"
APPROVE_PATH = "/oauth/approve"
SERVER_METADATA_PATH = "/.well-known/oauth-authorization-server"
RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"
# What clients call without the session cookie, which the same-origin check leaves to them.
CLIENT_PATHS = (AUTHORIZE_PATH, TOKEN_PATH, REGISTER_PATH, REVOKE_PATH)


def resource(settings: Settings) -> str:
    """The MCP server's address, which a client names as the resource its tokens are for."""
    return settings.base_url + "/mcp"


def resource_metadata_url(settings: Settings) -> str:
    return settings.base_url + RESOURCE_METADATA_PATH + "/mcp"


def scope_list(control: str | None, query: bool) -> list[str]:
    """A grant's scopes as OAuth names them: each control scope it holds, and query."""
    held = tokens.CONTROL_SCOPES[: tokens.CONTROL_SCOPES.index(control) + 1] if control else ()
    return [*held, *(["query"] if query else [])]


def redirect_allowed(uri: str) -> bool:
    """An HTTPS address, an HTTP one on this computer (a desktop client listening for its answer), or a desktop app's
    own scheme, such as cursor:// (RFC 8252). Never one a browser would run or read locally."""
    parts = urlsplit(uri)
    if parts.scheme == "https":
        return bool(parts.hostname)
    if parts.scheme == "http":
        return parts.hostname in LOOPBACK
    return bool(parts.scheme) and parts.scheme not in UNSAFE_SCHEMES


def destination(uri: str) -> str:
    """Where a client's redirect leads, for a person approving it to check."""
    parts = urlsplit(uri)
    if parts.scheme in ("http", "https"):
        return "an app on this computer" if parts.hostname in LOOPBACK else parts.hostname or uri
    return f"the {parts.scheme} app"


# Clients


def register(conn: Conn, info: OAuthClientInformationFull) -> None:
    for uri in info.redirect_uris or []:
        if not redirect_allowed(str(uri)):
            raise RegistrationError(
                "invalid_redirect_uri", f"{uri} can't be used: redirects go to HTTPS or to this computer."
            )
    # Clients no one approved, and whose requests have lapsed.
    conn.execute(
        "delete from oauth_clients c where created_at < now() - %s"
        " and not exists (select 1 from api_tokens where oauth_client_id = c.id)"
        " and not exists (select 1 from oauth_requests where client_id = c.id and expires_at > now())",
        (UNUSED_CLIENT_LIFETIME,),
    )
    conn.execute("delete from oauth_requests where expires_at <= now()")
    name = " ".join((info.client_name or "").split())[: tokens.LABEL_MAX] or DEFAULT_NAME
    conn.execute(
        "insert into oauth_clients (id, name, info) values (%s, %s, %s)",
        (info.client_id, name, Jsonb(info.model_dump(mode="json", exclude_none=True))),
    )


def client(conn: Conn, client_id: str) -> OAuthClientInformationFull | None:
    row = conn.execute("select info from oauth_clients where id = %s", (client_id,)).fetchone()
    return OAuthClientInformationFull.model_validate(row["info"]) if row else None


# Authorization requests


def start(conn: Conn, settings: Settings, client_id: str, params: AuthorizationParams) -> str:
    """Keep a client's authorization request, and return the page where a person approves it."""
    if params.resource is not None and params.resource.rstrip("/") != resource(settings):
        raise AuthorizeError("invalid_target", f"Tokens here are only for {resource(settings)}.")
    secret = auth.new_token()
    conn.execute(
        "insert into oauth_requests (request_hash, client_id, state, scopes, code_challenge, redirect_uri,"
        " redirect_explicit, resource, expires_at) values (%s, %s, %s, %s, %s, %s, %s, %s, now() + %s)",
        (
            auth.token_hash(secret),
            client_id,
            params.state,
            params.scopes,
            params.code_challenge,
            str(params.redirect_uri),
            params.redirect_uri_provided_explicitly,
            params.resource,
            REQUEST_LIFETIME,
        ),
    )
    return f"{settings.base_url}{APPROVE_PATH}?request={secret}"


def pending(conn: Conn, secret: str) -> dict[str, Any] | None:
    """A request waiting for a person to approve it, with its client's name."""
    return conn.execute(
        "select r.*, c.name as client_name from oauth_requests r join oauth_clients c on c.id = r.client_id"
        " where r.request_hash = %s and r.code_hash is null and r.expires_at > now()",
        (auth.token_hash(secret),),
    ).fetchone()


def requested_form(role: str, scopes: list[str] | None) -> dict[str, Any]:
    """The approval form as it starts: what the client asked for, within the role, or a new token's defaults when it
    asked for nothing in particular (no scopes, or every one)."""
    form = tokens.blank_form(role)
    if not scopes or set(scopes) >= set(SCOPES):
        return form
    allowed = tokens.scopes_for(role)
    asked = [s for s in tokens.CONTROL_SCOPES if s in scopes]
    control = tokens.cap(asked[-1], role) if asked else None
    return form | {
        "control_scope": control or "",
        # A viewer's grant can only query, so it always does.
        "query": "query" in scopes or not allowed or not control,
    }


def approve(conn: Conn, request: dict[str, Any], user_id: int, values: dict[str, Any]) -> str:
    """Approve a request with what the person chose, and return where to send them: back to the client, with a code."""
    code = auth.new_token()
    conn.execute(
        "update oauth_requests set code_hash = %s, user_id = %s, control_scope = %s, query = %s, projects = %s,"
        " expires_at = now() + %s where id = %s",
        (
            auth.token_hash(code),
            user_id,
            values["control_scope"] or None,
            values["query"],
            values["projects"] or None,
            CODE_LIFETIME,
            request["id"],
        ),
    )
    audit.record(
        conn,
        user_id,
        "oauth.approve",
        "oauth_client",
        request["client_id"],
        {
            "client": request["client_name"],
            "scope": values["control_scope"] or None,
            "query": values["query"],
            "projects": values["projects"] or "all",
        },
    )
    return construct_redirect_uri(request["redirect_uri"], code=code, state=request["state"])


def deny(conn: Conn, request: dict[str, Any]) -> str:
    conn.execute("delete from oauth_requests where id = %s", (request["id"],))
    return construct_redirect_uri(
        request["redirect_uri"],
        error="access_denied",
        error_description="The request wasn't approved.",
        state=request["state"],
    )


# Codes and tokens


class Code(AuthorizationCode):
    request_id: int


class Refresh(RefreshToken):
    token_id: int


class Access(AccessToken):
    token_id: int


def load_code(conn: Conn, client_id: str, code: str) -> Code | None:
    row = conn.execute(
        "select * from oauth_requests where code_hash = %s and client_id = %s and expires_at > now()",
        (auth.token_hash(code), client_id),
    ).fetchone()
    if row is None:
        return None
    return Code(
        code=code,
        request_id=row["id"],
        scopes=scope_list(row["control_scope"], row["query"]),
        expires_at=row["expires_at"].timestamp(),
        client_id=client_id,
        code_challenge=row["code_challenge"],
        redirect_uri=row["redirect_uri"],
        redirect_uri_provided_explicitly=row["redirect_explicit"],
        resource=row["resource"],
        subject=str(row["user_id"]),
    )


def _issue(conn: Conn, token_id: int, control: str | None, query: bool) -> OAuthToken:
    """New access and refresh tokens for a grant, replacing any it had."""
    access, refresh = tokens.PREFIX + auth.new_token(), tokens.PREFIX + auth.new_token()
    now = datetime.now(UTC)
    conn.execute(
        "update api_tokens set token_hash = %s, refresh_hash = %s, hint = %s, access_expires_at = %s, expires_at = %s"
        " where id = %s",
        (
            auth.token_hash(access),
            auth.token_hash(refresh),
            access[-4:],
            now + ACCESS_LIFETIME,
            now + GRANT_LIFETIME,
            token_id,
        ),
    )
    return OAuthToken(
        access_token=access,
        expires_in=int(ACCESS_LIFETIME.total_seconds()),
        scope=" ".join(scope_list(control, query)),
        refresh_token=refresh,
    )


def exchange_code(conn: Conn, code: Code) -> OAuthToken:
    """Turn an approved request into a grant. A code works once: a second try finds it gone."""
    row = conn.execute(
        "delete from oauth_requests r using oauth_clients c, users u"
        " where r.id = %s and r.code_hash is not null and c.id = r.client_id and u.id = r.user_id"
        " and u.disabled_at is null returning r.*, c.name as client_name",
        (code.request_id,),
    ).fetchone()
    if row is None:
        raise TokenError("invalid_grant", "That code was already used, or whoever approved it was disabled.")
    projects = row["projects"] or []
    # Its hash is replaced at once by its first access token's.
    token = conn.execute(
        "insert into api_tokens (user_id, label, token_hash, hint, control_scope, query, limited, oauth_client_id)"
        " values (%s, %s, %s, '', %s, %s, %s, %s) returning id",
        (
            row["user_id"],
            row["client_name"],
            auth.token_hash(auth.new_token()),
            row["control_scope"],
            row["query"],
            bool(projects),
            row["client_id"],
        ),
    ).fetchone()
    assert token is not None
    for project_id in projects:
        conn.execute(
            "insert into api_token_projects (token_id, project_id) select %s, id from projects where id = %s",
            (token["id"], project_id),
        )
    audit.record(
        conn,
        row["user_id"],
        "api_token.create",
        "api_token",
        token["id"],
        {
            "label": row["client_name"],
            "scope": row["control_scope"],
            "query": row["query"],
            "projects": projects or "all",
            "oauth_client": row["client_id"],
        },
    )
    return _issue(conn, token["id"], row["control_scope"], row["query"])


_GRANT = (
    "select t.*, u.role::text as role from api_tokens t join users u on u.id = t.user_id"
    " where t.oauth_client_id is not null and t.revoked_at is null and t.expires_at > now()"
    " and u.disabled_at is null"
)


def load_refresh(conn: Conn, client_id: str, secret: str) -> Refresh | None:
    row = conn.execute(
        _GRANT + " and t.refresh_hash = %s and t.oauth_client_id = %s", (auth.token_hash(secret), client_id)
    ).fetchone()
    if row is None:
        return None
    return Refresh(
        token=secret,
        token_id=row["id"],
        client_id=client_id,
        scopes=scope_list(tokens.cap(row["control_scope"], row["role"]), row["query"]),
        expires_at=int(row["expires_at"].timestamp()),
        subject=str(row["user_id"]),
    )


def exchange_refresh(conn: Conn, refresh: Refresh) -> OAuthToken:
    """New tokens for a grant. Locked, so two refreshes with the same token can't both succeed."""
    row = conn.execute(
        _GRANT + " and t.id = %s and t.refresh_hash = %s for update of t",
        (refresh.token_id, auth.token_hash(refresh.token)),
    ).fetchone()
    if row is None:
        raise TokenError("invalid_grant", "That refresh token was already used.")
    return _issue(conn, row["id"], tokens.cap(row["control_scope"], row["role"]), row["query"])


def load_access(conn: Conn, secret: str) -> Access | None:
    row = conn.execute(
        _GRANT + " and t.token_hash = %s and t.access_expires_at > now()", (auth.token_hash(secret),)
    ).fetchone()
    if row is None:
        return None
    return Access(
        token=secret,
        token_id=row["id"],
        client_id=row["oauth_client_id"],
        scopes=scope_list(tokens.cap(row["control_scope"], row["role"]), row["query"]),
        expires_at=int(row["access_expires_at"].timestamp()),
        resource=None,
        subject=str(row["user_id"]),
    )


def revoke(conn: Conn, token_id: int) -> None:
    """A client giving up its grant. Both its tokens stop working."""
    row = conn.execute(
        "update api_tokens set revoked_at = now() where id = %s and revoked_at is null returning user_id, label",
        (token_id,),
    ).fetchone()
    if row:
        audit.record(
            conn,
            row["user_id"],
            "api_token.revoke",
            "api_token",
            token_id,
            {"label": row["label"], "via": "oauth"},
        )


def connected_apps(conn: Conn, user_id: int) -> list[dict[str, Any]]:
    """A person's grants that still work, newest first, each with the names of the projects it's limited to."""
    return conn.execute(
        "select t.*, array(select p.name from api_token_projects tp join projects p on p.id = tp.project_id"
        "   where tp.token_id = t.id order by lower(p.name)) as project_names"
        " from api_tokens t where t.user_id = %s and t.oauth_client_id is not null and t.revoked_at is null"
        " and t.expires_at > now() order by t.created_at desc",
        (user_id,),
    ).fetchall()


# The provider and routes


class _Refused(Exception):
    def __init__(self, error: Exception):
        self.error = error


class Provider:
    """What the SDK's OAuth handlers call. Each runs its database work in a thread, in one transaction."""

    def __init__(self, app_state: Any):
        self.app_state = app_state

    async def _run(self, fn, *args):
        def go():
            with self.app_state.pool.connection() as conn:
                try:
                    return fn(conn, *args)
                except (RegistrationError, AuthorizeError, TokenError) as e:
                    # The SDK's errors are frozen, which the pool's context manager can't re-raise; this rolls back.
                    raise _Refused(e) from None

        try:
            return await anyio.to_thread.run_sync(go)
        except _Refused as refused:
            raise refused.error from None

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return await self._run(client, client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await self._run(register, client_info)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        assert client.client_id is not None
        return await self._run(start, self.app_state.settings, client.client_id, params)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        assert client.client_id is not None
        return await self._run(load_code, client.client_id, authorization_code)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: Code):
        return await self._run(exchange_code, authorization_code)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        assert client.client_id is not None
        return await self._run(load_refresh, client.client_id, refresh_token)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: Refresh, scopes
    ):
        return await self._run(exchange_refresh, refresh_token)

    async def load_access_token(self, token: str) -> Access | None:
        return await self._run(load_access, token)

    async def revoke_token(self, token: Access | Refresh) -> None:
        await self._run(revoke, token.token_id)

    async def exchange_identity_assertion(self, client, params):
        raise TokenError(
            "unsupported_grant_type", "Only the authorization code and refresh token grants are offered."
        )


def _revoke_endpoint(provider: Provider, authenticator: ClientAuthenticator):
    """RFC 7009 revocation. The SDK's own handler wants a client_secret even from a public client, which sends none."""

    async def revoke_handler(request: Request) -> Response:
        try:
            client_info = await authenticator.authenticate_request(request)
        except AuthenticationError as e:
            return JSONResponse({"error": "invalid_client", "error_description": e.message}, status_code=401)
        secret = (await request.form()).get("token")
        if not isinstance(secret, str) or not secret:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "Send the token."}, status_code=400
            )
        assert client_info.client_id is not None
        found = await provider.load_access_token(secret) or await provider.load_refresh_token(
            client_info, secret
        )
        if found is not None and found.client_id == client_info.client_id:
            await provider.revoke_token(found)
        # The same answer whether or not the token was known (RFC 7009 §2.2).
        return Response(status_code=200, headers={"Cache-Control": "no-store"})

    return revoke_handler


def _for_clients(app: ASGIApp, methods: list[str]) -> ASGIApp:
    """Open to scripts on any site, which a browser-based client is, with a cap on what they send."""
    limited = RequestBodyLimitMiddleware(app, DEFAULT_MAX_REQUEST_BODY_SIZE)
    return CORSMiddleware(
        limited, allow_origins="*", allow_methods=methods, allow_headers=["mcp-protocol-version"]
    )


def routes(app_state: Any) -> list[Route]:
    """The authorization server's endpoints and both metadata documents. The approval page is a UI page, in
    web/routes_oauth.py."""
    settings: Settings = app_state.settings
    base = settings.base_url
    provider = Provider(app_state)
    authenticator = ClientAuthenticator(provider)
    server = OAuthMetadata(
        issuer=base,
        authorization_endpoint=base + AUTHORIZE_PATH,
        token_endpoint=base + TOKEN_PATH,
        registration_endpoint=base + REGISTER_PATH,
        revocation_endpoint=base + REVOKE_PATH,
        scopes_supported=list(SCOPES),
        response_types_supported=["code"],
        grant_types_supported=["authorization_code", "refresh_token"],
        token_endpoint_auth_methods_supported=["client_secret_post", "client_secret_basic", "none"],
        revocation_endpoint_auth_methods_supported=["client_secret_post", "client_secret_basic", "none"],
        code_challenge_methods_supported=["S256"],
        service_documentation=base + "/api",
    )

    async def protected(request: Request) -> Response:
        """The protected resource metadata, under the instance's name, which clients show while connecting."""

        def name() -> str:
            with app_state.pool.connection() as conn:
                return branding.instance_name(conn)

        metadata = ProtectedResourceMetadata(
            resource=resource(settings),
            authorization_servers=[base],
            scopes_supported=list(SCOPES),
            resource_name=await anyio.to_thread.run_sync(name),
            resource_documentation=base + "/api",
        )
        return JSONResponse(
            metadata.model_dump(mode="json", exclude_none=True), headers={"Cache-Control": "no-cache"}
        )

    registration = RegistrationHandler(
        provider,
        ClientRegistrationOptions(enabled=True, valid_scopes=list(SCOPES), default_scopes=list(SCOPES)),
    )
    read = ["GET", "OPTIONS"]
    post = ["POST", "OPTIONS"]
    resource_doc = _for_clients(request_response(protected), read)
    return [
        Route(
            SERVER_METADATA_PATH,
            _for_clients(request_response(MetadataHandler(server).handle), read),
            methods=read,
        ),
        Route(RESOURCE_METADATA_PATH + "/mcp", resource_doc, methods=read),
        Route(RESOURCE_METADATA_PATH, resource_doc, methods=read),
        # Never fetched by a script: a client sends the person's browser here.
        Route(
            AUTHORIZE_PATH,
            RequestBodyLimitMiddleware(
                request_response(AuthorizationHandler(provider).handle), DEFAULT_MAX_REQUEST_BODY_SIZE
            ),
            methods=["GET", "POST"],
        ),
        Route(
            TOKEN_PATH,
            _for_clients(request_response(TokenHandler(provider, authenticator).handle), post),
            methods=post,
        ),
        Route(REGISTER_PATH, _for_clients(request_response(registration.handle), post), methods=post),
        Route(
            REVOKE_PATH,
            _for_clients(request_response(_revoke_endpoint(provider, authenticator)), post),
            methods=post,
        ),
    ]
