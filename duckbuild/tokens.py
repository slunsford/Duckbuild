"""API tokens: what agents and apps use instead of signing in.

A token is shown once when it's made and kept only as a hash. It acts as its owner: its control scope is capped by
the owner's current role (a viewer up to read, an operator up to operate, an admin up to admin), so demoting a person
narrows their tokens at once, and disabling them ends their tokens. A viewer's read is a narrower one: only the tools
that say what they give a viewer (registry.py), which show what a viewer sees in the UI, the docs and the health of
the environments marked for them, and nothing of how the data is built.

A service account's tokens work the same way: its role caps them, and disabling it ends them. Only an admin makes
those, on the service account's page.

A grant to an MCP client through OAuth (oauth.py) is a token too, with a short-lived access token in place of the
secret, so it acts and is capped the same way. So is a person's use of an app that sends their Entra ID access token
(entra.py), which has no secret at all: the Entra token is checked instead.

A token can also be limited to some projects: it then sees and acts on nothing outside them. Otherwise it reaches
every project, as people do.

There are two kinds of scope. The control scopes, read < operate < admin, each include the ones below them. Query,
for the semantic layer, is a separate branch that none of them include, so a read token can't query data and a
query token can't see how Duckbuild is set up.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from duckbuild import audit, auth
from duckbuild.db import Conn

PREFIX = "duckbuild_"
CONTROL_SCOPES = ("read", "operate", "admin")
# The most a role's tokens may do to Duckbuild itself.
ROLE_CAP: dict[str, str] = {"viewer": "read", "operator": "operate", "admin": "admin"}
EXPIRY_DAYS = (30, 90, 365)
LABEL_MAX = 80
# last_used_at is written at most this often per token, so a busy agent doesn't write on every call.
TOUCH_EVERY = timedelta(minutes=1)


class TokenError(Exception):
    """Why a bearer token can't be used, as a sentence to send back."""


@dataclass(frozen=True)
class Identity:
    """Who is calling the API, and what the token lets them do now."""

    token_id: int
    label: str
    user: dict[str, Any]
    control: str | None
    query: bool
    # The projects it's limited to, or None for every project.
    projects: frozenset[int] | None = None

    def sees(self, project_id: int) -> bool:
        return self.projects is None or project_id in self.projects

    def allows(self, scope: str) -> bool:
        if scope == "query":
            return self.query
        return self.control is not None and CONTROL_SCOPES.index(self.control) >= CONTROL_SCOPES.index(scope)

    @property
    def scopes(self) -> list[str]:
        held = CONTROL_SCOPES[: CONTROL_SCOPES.index(self.control) + 1] if self.control else ()
        return [*held, *(["query"] if self.query else [])]


def cap(control: str | None, role: str) -> str | None:
    """A control scope, narrowed to what the owner's role allows."""
    allowed = ROLE_CAP[role]
    if control is None:
        return None
    return control if CONTROL_SCOPES.index(control) <= CONTROL_SCOPES.index(allowed) else allowed


def scopes_for(role: str) -> tuple[str, ...]:
    """The control scopes a person in this role can give a token."""
    return CONTROL_SCOPES[: CONTROL_SCOPES.index(ROLE_CAP[role]) + 1]


def blank_form(role: str) -> dict[str, Any]:
    """The token form as it starts: read, and for a viewer, who is there for the data, querying metrics too."""
    return {
        "control_scope": "read",
        "query": role == "viewer",
        "expires": "90",
        "reach": "all",
        "projects": [],
    }


def validate(
    form: dict[str, str], role: str, project_ids: list[str] | None = None, known: set[int] | None = None
) -> tuple[dict[str, Any], dict[str, str]]:
    """The token form. `project_ids` are the projects ticked when it's limited to some; `known` is every project."""
    limited = form.get("reach") == "some"
    chosen = sorted({int(p) for p in project_ids or [] if p.isdigit()})
    values: dict[str, Any] = {
        "label": (form.get("label") or "").strip(),
        # Empty for none: a token for querying metrics only.
        "control_scope": form.get("control_scope", "read") or "",
        "query": form.get("query") == "on",
        "expires": form.get("expires") or "",
        "reach": "some" if limited else "all",
        "projects": chosen if limited else [],
    }
    errs: dict[str, str] = {}
    if limited and (not chosen or (known is not None and not set(chosen) <= known)):
        errs["projects"] = "Choose the projects it may reach, or let it reach every project."
    if not 1 <= len(values["label"]) <= LABEL_MAX:
        errs["label"] = f"Name it, in up to {LABEL_MAX} characters, e.g. Claude Code on my laptop."
    if values["control_scope"] and values["control_scope"] not in scopes_for(role):
        errs["control_scope"] = "Choose what it may do, up to what the role allows."
    elif not values["control_scope"] and not values["query"]:
        errs["control_scope"] = "Choose what it may do: see settings and runs, query metrics, or both."
    if values["expires"] not in ("", *(str(d) for d in EXPIRY_DAYS)):
        errs["expires"] = "Choose when it expires."
    return values, errs


def create(
    conn: Conn,
    user_id: int,
    label: str,
    control_scope: str | None,
    expires_days: int | None,
    project_ids: list[int] | None = None,
    query: bool = False,
    actor_id: int | None = None,
) -> tuple[dict, str]:
    """Make a token for `user_id`, limited to `project_ids` when given. `actor_id` is who made it, when that's an
    admin making one for a service account. Returns its row and the token itself, which is never stored and can't
    be shown again."""
    secret = PREFIX + auth.new_token()
    expires_at = datetime.now(UTC) + timedelta(days=expires_days) if expires_days else None
    row = conn.execute(
        "insert into api_tokens (user_id, label, token_hash, hint, control_scope, query, expires_at, limited)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s) returning *",
        (
            user_id,
            label,
            auth.token_hash(secret),
            secret[-4:],
            control_scope or None,
            query,
            expires_at,
            bool(project_ids),
        ),
    ).fetchone()
    assert row is not None
    for project_id in project_ids or []:
        conn.execute(
            "insert into api_token_projects (token_id, project_id) values (%s, %s)", (row["id"], project_id)
        )
    audit.record(
        conn,
        actor_id or user_id,
        "api_token.create",
        "api_token",
        row["id"],
        {
            "label": label,
            "scope": control_scope or None,
            "query": query,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "projects": project_ids or "all",
            **({"owner": user_id} if actor_id and actor_id != user_id else {}),
        },
    )
    return row, secret


def for_user(conn: Conn, user_id: int) -> list[dict[str, Any]]:
    """A person's tokens, each with the names of the projects it's limited to."""
    return conn.execute(
        "select t.*, t.expires_at is not null and t.expires_at <= now() as expired,"
        " array(select p.name from api_token_projects tp join projects p on p.id = tp.project_id"
        "   where tp.token_id = t.id order by lower(p.name)) as project_names"
        " from api_tokens t where t.user_id = %s and t.revoked_at is null and t.oauth_client_id is null and t.entra_app_id is null"
        " order by t.created_at desc",
        (user_id,),
    ).fetchall()


def editable(conn: Conn, user_id: int, token_id: int) -> bool:
    """Whether it's one of `user_id`'s tokens that can be edited: an app's grant follows what the app was approved for,
    and an expired token is over."""
    return any(t["id"] == token_id and not t["expired"] for t in for_user(conn, user_id))


def update(
    conn: Conn,
    user_id: int,
    token_id: int,
    label: str,
    control_scope: str | None,
    query: bool,
    actor_id: int | None = None,
) -> bool:
    """Rename one of `user_id`'s tokens and set its scopes, from its next call. `actor_id` is who did, when that's an
    admin changing a service account's. False if it isn't one that can be edited."""
    before = conn.execute(
        "select label, control_scope as scope, query from api_tokens where id = %s and user_id = %s"
        " and revoked_at is null and (expires_at is null or expires_at > now())"
        " and oauth_client_id is null and entra_app_id is null for update",
        (token_id, user_id),
    ).fetchone()
    if before is None:
        return False
    after = {"label": label, "scope": control_scope or None, "query": query}
    changed = {k: {"from": before[k], "to": v} for k, v in after.items() if before[k] != v}
    if changed:
        conn.execute(
            "update api_tokens set label = %s, control_scope = %s, query = %s where id = %s",
            (label, control_scope or None, query, token_id),
        )
        owner = {"owner": user_id} if actor_id and actor_id != user_id else {}
        audit.record(
            conn,
            actor_id or user_id,
            "api_token.update",
            "api_token",
            token_id,
            {"token": label, **changed, **owner},
        )
    return True


def revoke(conn: Conn, user_id: int, token_id: int, actor_id: int | None = None) -> dict[str, Any] | None:
    """Revoke one of `user_id`'s tokens. `actor_id` is who did, when that's an admin revoking a service account's."""
    row = conn.execute(
        "update api_tokens set revoked_at = now() where id = %s and user_id = %s and revoked_at is null"
        " returning id, label, oauth_client_id, entra_app_id",
        (token_id, user_id),
    ).fetchone()
    if row:
        audit.record(
            conn, actor_id or user_id, "api_token.revoke", "api_token", token_id, {"label": row["label"]}
        )
    return row


def authenticate(conn: Conn, header: str | None) -> Identity:
    """The identity behind an `Authorization: Bearer …` header. Raises TokenError if it can't be used."""
    scheme, _, secret = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not secret.strip():
        raise TokenError("Send an API token as Authorization: Bearer <token>. Make one on your account page.")
    from duckbuild import entra  # It builds on this module, so it's imported here, not at the top.

    if entra.looks_like_one(secret.strip()):
        return entra.authenticate(conn, secret.strip())
    row = conn.execute(
        "select t.*, u.email, u.display_name, u.kind, u.role::text as role, u.disabled_at"
        " from api_tokens t join users u on u.id = t.user_id where t.token_hash = %s",
        (auth.token_hash(secret.strip()),),
    ).fetchone()
    now = datetime.now(UTC)
    if row is None or row["revoked_at"] is not None:
        raise TokenError("That token isn't valid. It may have been revoked.")
    if row["access_expires_at"] is not None and row["access_expires_at"] <= now:
        # An OAuth access token, which its client refreshes.
        raise TokenError("That access token has expired.")
    if row["expires_at"] is not None and row["expires_at"] <= now:
        raise TokenError("That token has expired. Make a new one on your account page.")
    if row["disabled_at"] is not None:
        raise TokenError("The token's owner has been disabled.")
    if row["last_used_at"] is None or now - row["last_used_at"] > TOUCH_EVERY:
        conn.execute("update api_tokens set last_used_at = now() where id = %s", (row["id"],))
    user = {k: row[k] for k in ("email", "display_name", "kind", "role")} | {"id": row["user_id"]}
    projects = (
        frozenset(
            r["project_id"]
            for r in conn.execute(
                "select project_id from api_token_projects where token_id = %s", (row["id"],)
            )
        )
        if row["limited"]
        else None
    )
    return Identity(
        token_id=row["id"],
        label=row["label"],
        user=user,
        control=cap(row["control_scope"], row["role"]),
        query=row["query"],
        projects=projects,
    )
