"""A person's own MotherDuck tokens, for creating the databases they develop in.

Each is sealed to the worker's public key, used only when its owner asks, and only to sign in and create the databases
a local environment's targets build into. The worker answers on the thread that answers Validate buttons.
"""

from typing import Any

from psycopg import errors

from duckbuild import audit, checks, sealing
from duckbuild.db import Conn
from duckbuild.settings import Settings

NAME_TAKEN = "Another of your tokens uses this name."
# Where a request stands: checking, failed or valid, as a Validate button's status is.
_STATE = "case when r.finished_at is null then 'checking' when r.error is not null then 'failed' else 'valid' end as state"


def for_user(conn: Conn, user_id: int, project_id: int | None = None) -> list[dict[str, Any]]:
    """A person's tokens, or only those for one project, each with what its latest sign-in found."""
    return conn.execute(
        f"select t.id, t.name, t.limited, t.created_at, s.hint, r.signed_in_as, r.error, {_STATE},"
        " array(select project_id from motherduck_token_projects where token_id = t.id) as projects,"
        " array(select p.name from motherduck_token_projects tp join projects p on p.id = tp.project_id"
        "   where tp.token_id = t.id order by lower(p.name)) as project_names"
        " from motherduck_tokens t join secrets s on s.id = t.secret_id"
        " join lateral (select * from motherduck_token_requests where token_id = t.id and databases = '{}'"
        "   order by id desc limit 1) r on true"
        " where t.user_id = %(user)s and (%(project)s::bigint is null or not t.limited or exists ("
        "   select 1 from motherduck_token_projects where token_id = t.id and project_id = %(project)s))"
        " order by lower(t.name)",
        {"user": user_id, "project": project_id},
    ).fetchall()


def validate(name: str, projects: list[int] | None) -> dict[str, str]:
    """What's wrong with a token's name or projects, by field. `projects` is None for every project."""
    errs: dict[str, str] = {}
    if not 1 <= len(name) <= 60:
        errs["name"] = "Between 1 and 60 characters."
    if projects == []:
        errs["projects"] = "Choose at least one project."
    return errs


def add(
    conn: Conn, settings: Settings, user_id: int, name: str, token: str, projects: list[int] | None = None
) -> dict[str, str]:
    """Save a token and have the worker sign in with it. Returns what's wrong, by field, if it can't be saved."""
    name, token = name.strip(), token.strip()
    errs = validate(name, projects)
    if not token:
        errs["token"] = "Paste a MotherDuck access token."
    elif not settings.secrets_public_key:
        errs["token"] = "Tokens can't be saved: DUCKBUILD_SECRETS_PUBLIC_KEY isn't set on the web service."
    if errs:
        return errs
    assert settings.secrets_public_key
    try:
        with conn.transaction():
            row = conn.execute(
                "with s as (insert into secrets (purpose, sealed, hint, created_by) values (%s, %s, %s, %s) returning id)"
                " insert into motherduck_tokens (user_id, name, secret_id) select %s, %s, id from s returning id",
                (
                    f"motherduck_token:user:{user_id}",
                    sealing.seal(settings.secrets_public_key, token),
                    sealing.hint(token),
                    user_id,
                    user_id,
                    name,
                ),
            ).fetchone()
            assert row is not None
            _set_projects(conn, row["id"], projects)
    except errors.UniqueViolation:
        return {"name": NAME_TAKEN}
    detail = {"name": name, "projects": projects}
    audit.record(conn, user_id, "motherduck_token.add", "motherduck_token", row["id"], detail)
    _request(conn, row["id"], [])
    return {}


def update(
    conn: Conn, user_id: int, token_id: int, name: str, projects: list[int] | None
) -> dict[str, str] | None:
    """Rename one of a person's tokens and set its projects. Returns what's wrong, by field, or None if they don't
    have it."""
    name = name.strip()
    errs = validate(name, projects)
    try:
        with conn.transaction():
            owned = conn.execute(
                "select 1 from motherduck_tokens where id = %s and user_id = %s", (token_id, user_id)
            ).fetchone()
            if not owned or errs:
                return errs if owned else None
            conn.execute("update motherduck_tokens set name = %s where id = %s", (name, token_id))
            _set_projects(conn, token_id, projects)
    except errors.UniqueViolation:
        return {"name": NAME_TAKEN}
    detail = {"name": name, "projects": projects}
    audit.record(conn, user_id, "motherduck_token.update", "motherduck_token", token_id, detail)
    return {}


def _set_projects(conn: Conn, token_id: int, projects: list[int] | None) -> None:
    conn.execute("update motherduck_tokens set limited = %s where id = %s", (projects is not None, token_id))
    conn.execute("delete from motherduck_token_projects where token_id = %s", (token_id,))
    for project_id in projects or []:
        conn.execute(
            "insert into motherduck_token_projects (token_id, project_id) values (%s, %s)",
            (token_id, project_id),
        )


def remove(conn: Conn, user_id: int, token_id: int) -> bool:
    """Delete one of a person's tokens, sealed copy and all. Returns whether they had it."""
    row = conn.execute(
        "delete from secrets where id = (select secret_id from motherduck_tokens where id = %s and user_id = %s)"
        " returning id",
        (token_id, user_id),
    ).fetchone()
    if row:
        audit.record(conn, user_id, "motherduck_token.remove", "motherduck_token", token_id)
    return row is not None


def create_databases(
    conn: Conn, user_id: int, token_id: int, databases: list[str], env: dict[str, Any]
) -> bool:
    """Ask the worker to create a local environment's databases in a person's own account. Returns whether the token
    is theirs and for its project. Asking again while it's being done changes nothing."""
    # Locked, so a double click asks once.
    conn.execute("select 1 from motherduck_tokens where id = %s for update", (token_id,))
    if token_id not in {t["id"] for t in for_user(conn, user_id, env["project_id"])}:
        return False
    if not conn.execute(
        "select 1 from motherduck_token_requests"
        " where token_id = %s and environment_id = %s and databases = %s and finished_at is null",
        (token_id, env["id"], databases),
    ).fetchone():
        _request(conn, token_id, databases, env["id"])
        detail = {"databases": databases, "token": token_id}
        audit.record(conn, user_id, "motherduck_token.create_databases", "environment", env["slug"], detail)
    return True


def creation(conn: Conn, user_id: int, databases: list[str], env: dict[str, Any]) -> dict[str, Any]:
    """What the button that creates a local environment's databases needs: the person's tokens for its project, and
    how their latest request went."""
    return {
        "tokens": for_user(conn, user_id, env["project_id"]),
        "latest": conn.execute(
            f"select r.token_id, r.signed_in_as, r.error, r.finished_at, {_STATE}"
            " from motherduck_token_requests r join motherduck_tokens t on t.id = r.token_id"
            " where t.user_id = %s and r.environment_id = %s and r.databases = %s order by r.id desc limit 1",
            (user_id, env["id"], databases),
        ).fetchone(),
    }


def _request(conn: Conn, token_id: int, databases: list[str], environment_id: int | None = None) -> None:
    conn.execute(
        "insert into motherduck_token_requests (token_id, databases, environment_id) values (%s, %s, %s)",
        (token_id, databases, environment_id),
    )
    conn.execute(f"notify {checks.NOTIFY_CHANNEL}")
