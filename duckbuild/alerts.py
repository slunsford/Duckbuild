"""Alerts: email on a new failure and on recovery, not on every failed run.

When a run finishes, its job's alert state may change. A change creates an
alert with one delivery per recipient, and a push to each of their devices
that has notifications on (see push.py). The worker delivers pending
deliveries through Resend: one email per address, each with an idempotency
key, so a retry never sends twice and one bad address doesn't stop the rest.
"""

import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from duckbuild import mail, sealing
from duckbuild.db import Conn
from duckbuild.settings import Settings

log = logging.getLogger(__name__)

RESEND_URL = "https://api.resend.com/emails"
EMAIL = re.compile(r"^[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+$")
# Minutes to wait after each failed attempt.
BACKOFF_MINUTES = (1, 5, 15, 60, 240)
# Resend keeps idempotency keys for 24 hours; an alert older than that is stale anyway.
EXPIRE_AFTER = timedelta(hours=24)
# A claimed delivery is retried after this if the worker dies mid-send.
LEASE = timedelta(minutes=5)


def valid_email(address: str) -> bool:
    return bool(EMAIL.match(address))


# Deciding when to alert


def recipients(
    conn: Conn, *, environment_id: int, job_id: int | None = None, flight_id: int | None = None
) -> list[str]:
    """Who hears about something in an environment: its own recipients, the environment's and its project's."""
    rows = conn.execute(
        "select distinct lower(email) as email from alert_recipients"
        " where job_id = %s or flight_id = %s or environment_id = %s"
        " or project_id = (select project_id from environments where id = %s) order by 1",
        (job_id, flight_id, environment_id, environment_id),
    ).fetchall()
    return [r["email"] for r in rows]


def create_alert(
    conn: Conn,
    message: mail.Message,
    *,
    to: list[str],
    job_id: int | None = None,
    run_id: int | None = None,
) -> int:
    from duckbuild import push

    body, html = mail.render(message)
    alert = conn.execute(
        "insert into alerts (kind, job_id, run_id, subject, body, html, push_title, push_body, link)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
        (
            message.kind,
            job_id,
            run_id,
            message.subject,
            body,
            html,
            message.headline,
            message.intro,
            message.link,
        ),
    ).fetchone()
    assert alert is not None
    emails = list(dict.fromkeys(a.strip().lower() for a in to if a.strip()))
    for email in emails:
        conn.execute("insert into alert_deliveries (alert_id, email) values (%s, %s)", (alert["id"], email))
    # The devices of everyone it's emailed to get it too. A test email stays an email.
    if message.kind != "test":
        push.queue(conn, alert["id"], emails)
    return alert["id"]


def test_message(conn: Conn, base_url: str) -> mail.Message:
    """What Settings → Email sends: a job's failure alert, as one would arrive, with example contents.

    It names a real job and environment when there is one, so it reads like the alerts that will come.
    """
    instance = _instance(conn)
    job = conn.execute(
        "select j.name, j.environment_id, e.name as environment_name from jobs j"
        " join environments e on e.id = j.environment_id order by j.id limit 1"
    ).fetchone()
    where = (
        f"{job['name']} in {environment_label(conn, job['environment_id'], job['environment_name'])}"
        if job
        else "Nightly in Analytics › Production"
    )
    return mail.Message(
        kind="test",
        instance_name=instance["name"],
        accent=instance["accent_color"],
        subject=f"[{instance['name']}] Test: Failed: {where}",
        headline=f"{where} failed",
        intro="This is a test of how a failure alert looks. Nothing failed: the run, step and models below are"
        " examples.",
        facts=[
            mail.Fact("Run", "#128", href=f"{base_url}/admin/email"),
            mail.Fact("Step", "2 of 2: dbt build --select tag:nightly", code=True),
            mail.Fact("Commit", "main at 3f2a9c1e8b7d", code=True),
            mail.Fact("Took", "4m 12s"),
            mail.Fact("Finished", _fmt(datetime.now(UTC))),
        ],
        error="Database Error in model orders (models/marts/orders.sql)\n"
        '  Binder Error: Referenced column "amount" not found in FROM clause!',
        nodes=[
            mail.Node(
                "model.analytics.orders",
                "error",
                'Binder Error: Referenced column "amount" not found in FROM clause!',
            ),
            mail.Node(
                "test.analytics.not_null_orders_order_id", "fail", "Got 3 results, configured to fail if != 0"
            ),
        ],
        link=f"{base_url}/admin/email",
        link_label="Open Email Settings",
        note="You won't get another email for this job until it succeeds again.",
    )


def on_run_finished(conn: Conn, run_id: int, base_url: str) -> int | None:
    """Apply the state-change rule to a finished run. Returns the alert created, if any."""
    kind = conn.execute("select kind from runs where id = %s", (run_id,)).fetchone()
    if kind and kind["kind"] in ("deploy", "publish", "dives_publish"):
        reminded = on_new_flights(conn, run_id, base_url) if kind["kind"] == "deploy" else None
        return on_deploy_finished(conn, run_id, base_url) or reminded
    run = conn.execute(
        "select r.id, r.status::text as status, r.error, r.git_ref, r.git_sha, r.started_at, r.finished_at,"
        " r.dbt_version, r.job_id, r.environment_id, j.name as job_name, e.name as environment_name"
        " from runs r join jobs j on j.id = r.job_id join environments e on e.id = r.environment_id"
        " where r.id = %s",
        (run_id,),
    ).fetchone()
    if run is None or run["status"] not in ("success", "failed", "error", "blocked"):
        return None  # No job, still running, or cancelled: cancelling isn't a failure.
    run["environment_name"] = environment_label(conn, run["environment_id"], run["environment_name"])

    if run["status"] == "success":
        changed = conn.execute(
            "update jobs set alert_state = 'ok', failing_since_run_id = null"
            " where id = %s and alert_state = 'failing'"
            # Postgres 18: `old` is the row before this update, which still names the failing run.
            " returning old.failing_since_run_id as since_id,"
            " (select r.finished_at from runs r where r.id = old.failing_since_run_id) as since_at",
            (run["job_id"],),
        ).fetchone()
        if changed is None:
            return None
        message = _recovery(conn, run, changed, base_url)
    else:
        changed = conn.execute(
            "update jobs set alert_state = 'failing', failing_since_run_id = %s"
            " where id = %s and alert_state = 'ok' returning id",
            (run["id"], run["job_id"]),
        ).fetchone()
        if changed is None:
            return None  # Already failing: one email per failure, not one per failed run.
        message = _failure(conn, run, base_url)

    to = recipients(conn, job_id=run["job_id"], environment_id=run["environment_id"])
    if not to:
        log.info("%s alert for run %s has no recipients", message.kind, run["id"])
        return None
    return create_alert(conn, message, to=to, job_id=run["job_id"], run_id=run["id"])


def on_deploy_finished(conn: Conn, run_id: int, base_url: str) -> int | None:
    """The state-change rule for a flights environment's deploys and a guides or dives environment's publishes,
    mailed to the environment's recipients and its project's."""
    run = conn.execute(
        "select r.id, r.kind, r.status::text as status, r.error, r.git_ref, r.git_sha, r.started_at, r.finished_at,"
        " r.environment_id, e.name as environment_name from runs r join environments e on e.id = r.environment_id"
        " where r.id = %s",
        (run_id,),
    ).fetchone()
    if run is None or run["status"] not in ("success", "failed", "error"):
        return None
    run["environment_name"] = environment_label(conn, run["environment_id"], run["environment_name"])
    if run["status"] == "success":
        changed = conn.execute(
            "update environments set deploy_alert_state = 'ok', deploy_failing_since_run_id = null"
            " where id = %s and deploy_alert_state = 'failing'"
            " returning old.deploy_failing_since_run_id as since_id,"
            " (select r.finished_at from runs r where r.id = old.deploy_failing_since_run_id) as since_at",
            (run["environment_id"],),
        ).fetchone()
    else:
        changed = conn.execute(
            "update environments set deploy_alert_state = 'failing', deploy_failing_since_run_id = %s"
            " where id = %s and deploy_alert_state = 'ok' returning id",
            (run["id"], run["environment_id"]),
        ).fetchone()
    if changed is None:
        return None
    instance = _instance(conn)
    publishing = run["kind"] in ("publish", "dives_publish")
    things = {"publish": "guides", "dives_publish": "dives"}.get(run["kind"], "flights")
    doing, attempt = ("Publishing", "publish") if publishing else ("Deploying", "deploy")
    where = f"{doing} {things} in {run['environment_name']}"
    link = f"{base_url}/runs/{run['id']}"
    if run["status"] == "success":
        since = f"run #{changed['since_id']}" if changed["since_id"] else f"an earlier {attempt}"
        when = f" at {_fmt(changed['since_at'])}" if changed["since_at"] else ""
        message = mail.Message(
            kind="recovery",
            instance_name=instance["name"],
            accent=instance["accent_color"],
            subject=f"[{instance['name']}] Recovered: {where}",
            headline=f"{where} works again",
            intro=f"Run #{run['id']} {'published' if publishing else 'deployed'} them. It's the first {attempt} to"
            f" succeed since {since} failed{when}.",
            facts=_run_facts(run, link),
            link=link,
            link_label="View Run",
        )
    else:
        lines = conn.execute(
            "select line from run_logs where run_id = %s and (line like 'Couldn''t %%' or line like 'Didn''t %%'"
            " or line like 'Run stopped%%') order by seq limit 10",
            (run["id"],),
        ).fetchall()
        message = mail.Message(
            kind="failure",
            instance_name=instance["name"],
            accent=instance["accent_color"],
            subject=f"[{instance['name']}] Failed: {where}",
            headline=f"{where} failed",
            intro=f"Run #{run['id']} failed. It's the first {attempt} to fail since one last succeeded. "
            + (
                f"{things.capitalize()} it couldn't publish keep the version they had."
                if publishing
                else "Flights it couldn't push keep the version they had."
            ),
            facts=_run_facts(run, link),
            error="\n".join(r["line"] for r in lines) or run["error"],
            link=link,
            link_label="View Run",
            note=f"You won't get another email about {doing.lower()} these {things} until a {attempt} succeeds"
            " again.",
        )
    to = recipients(conn, environment_id=run["environment_id"])
    if not to:
        return None
    return create_alert(conn, message, to=to, run_id=run["id"])


def on_new_flights(conn: Conn, run_id: int, base_url: str) -> int | None:
    """Remind the environment's recipients and its project's to schedule the flights a deploy created, whether or
    not the deploy went on to succeed: they're in MotherDuck either way."""
    flights = conn.execute(
        "select f.name, e.id as environment_id, e.name as environment_name, e.slug, p.slug as project_slug"
        " from flights f join environments e on e.id = f.environment_id join projects p on p.id = e.project_id"
        " where f.deployed_run_id = %s and f.remind_to_schedule"
        " and not exists (select 1 from flight_schedules s where s.flight_id = f.id) order by lower(f.name)",
        (run_id,),
    ).fetchall()
    if not flights:
        return None
    first = flights[0]
    to = recipients(conn, environment_id=first["environment_id"])
    if not to:
        return None
    instance = _instance(conn)
    where = environment_label(conn, first["environment_id"], first["environment_name"])
    names = [f["name"] for f in flights]
    one = len(names) == 1
    link = base_url + (
        flight_path(first["project_slug"], first["slug"], names[0])
        if one
        else f"/{first['project_slug']}/{first['slug']}#flights"
    )
    message = mail.Message(
        kind="reminder",
        instance_name=instance["name"],
        accent=instance["accent_color"],
        subject=f"[{instance['name']}] Schedule {'it' if one else 'them'}: new flight{'' if one else 's'} in {where}",
        headline=f"New flight{'' if one else 's'} in {where} {'has' if one else 'have'} no schedule",
        intro=f"Run #{run_id} created {_and(names)}. {'It runs' if one else 'They run'} only when started by hand"
        " until given a schedule.",
        facts=[mail.Fact("Run", f"#{run_id}", href=f"{base_url}/runs/{run_id}")],
        link=link,
        link_label="Add a Schedule" if one else "View Flights",
    )
    return create_alert(conn, message, to=to, run_id=run_id)


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def flight_path(project_slug: str, environment_slug: str, name: str) -> str:
    return f"/{project_slug}/{environment_slug}/flights/{quote(name, safe='')}"


def on_flight_run_finished(
    conn: Conn, flight_run_id: int, base_url: str, *, quiet: bool = False
) -> int | None:
    """The state-change rule for a flight: mail on a new failure and on recovery. Returns the alert, if any.

    A failed or interrupted run is a failure; a cancelled one isn't. `quiet` moves the state without mailing,
    for history read the first time.
    """
    run = conn.execute(
        "select r.*, f.name as flight_name, f.environment_id, e.name as environment_name, e.slug,"
        " p.slug as project_slug from flight_runs r join flights f on f.id = r.flight_id"
        " join environments e on e.id = f.environment_id join projects p on p.id = e.project_id where r.id = %s",
        (flight_run_id,),
    ).fetchone()
    if run is None or run["status"] not in ("succeeded", "failed", "interrupted"):
        return None
    if run["status"] == "succeeded":
        changed = conn.execute(
            "update flights set alert_state = 'ok', failing_since_id = null"
            " where id = %s and alert_state = 'failing'"
            " returning old.failing_since_id as since_id,"
            " (select x.run_number from flight_runs x where x.id = old.failing_since_id) as since_number,"
            " (select x.ended_at from flight_runs x where x.id = old.failing_since_id) as since_at",
            (run["flight_id"],),
        ).fetchone()
    else:
        changed = conn.execute(
            "update flights set alert_state = 'failing', failing_since_id = %s"
            " where id = %s and alert_state = 'ok' returning id",
            (run["id"], run["flight_id"]),
        ).fetchone()
    if changed is None or quiet:
        return None
    instance = _instance(conn)
    where = (
        f"{run['flight_name']} in {environment_label(conn, run['environment_id'], run['environment_name'])}"
    )
    link = f"{base_url}{flight_path(run['project_slug'], run['slug'], run['flight_name'])}/runs/{run['id']}"
    facts = [mail.Fact("Run", f"#{run['run_number']}", href=link)]
    if run["flight_version"]:
        facts.append(mail.Fact("Version", str(run["flight_version"])))
    if run["started_at"] and run["ended_at"]:
        facts.append(mail.Fact("Took", _duration((run["ended_at"] - run["started_at"]).total_seconds())))
    if run["ended_at"]:
        facts.append(mail.Fact("Finished", _fmt(run["ended_at"])))
    if run["status"] == "succeeded":
        since = f"run #{changed['since_number']}" if changed["since_number"] else "an earlier run"
        when = f" at {_fmt(changed['since_at'])}" if changed["since_at"] else ""
        message = mail.Message(
            kind="recovery",
            instance_name=instance["name"],
            accent=instance["accent_color"],
            subject=f"[{instance['name']}] Recovered: {where}",
            headline=f"{where} has recovered",
            intro=f"Run #{run['run_number']} succeeded"
            + (" on its schedule" if run["is_scheduled"] else "")
            + f". It's the first success since {since} failed{when}.",
            facts=facts,
            link=link,
            link_label="View Run",
        )
    else:
        how = (
            "was interrupted: it ended without an exit code, so something outside the flight stopped it"
            if run["status"] == "interrupted"
            else f"failed with exit code {run['exit_code']}"
        )
        tail = "\n".join((run["log"] or "").splitlines()[-20:]) or None
        message = mail.Message(
            kind="failure",
            instance_name=instance["name"],
            accent=instance["accent_color"],
            subject=f"[{instance['name']}] {'Interrupted' if run['status'] == 'interrupted' else 'Failed'}: {where}",
            headline=f"{where} {'was interrupted' if run['status'] == 'interrupted' else 'failed'}",
            intro=f"Run #{run['run_number']} {how}. It's the first failure since the flight last succeeded.",
            facts=facts,
            error=tail,
            link=link,
            link_label="View Run",
            note="You won't get another email for this flight until it succeeds again.",
        )
    to = recipients(conn, flight_id=run["flight_id"], environment_id=run["environment_id"])
    if not to:
        log.info("%s alert for flight run %s has no recipients", message.kind, run["id"])
        return None
    alert_id = create_alert(conn, message, to=to, run_id=None)
    conn.execute(
        "update alerts set flight_id = %s, flight_run_id = %s where id = %s",
        (run["flight_id"], run["id"], alert_id),
    )
    return alert_id


def environment_label(conn: Conn, environment_id: int, name: str) -> str:
    """An environment's name in an alert, after its project's (Analytics → Production): environment names are only
    unique within a project."""
    row = conn.execute(
        "select p.name from environments e join projects p on p.id = e.project_id where e.id = %s",
        (environment_id,),
    ).fetchone()
    return f"{row['name']} › {name}" if row else name


def _instance(conn: Conn) -> dict[str, Any]:
    instance = conn.execute("select name, accent_color from instance").fetchone()
    assert instance is not None
    return instance


def _run_facts(run: dict[str, Any], link: str) -> list[mail.Fact]:
    facts = [mail.Fact("Run", f"#{run['id']}", href=link)]
    if run["git_sha"]:
        facts.append(mail.Fact("Commit", f"{run['git_ref']} at {run['git_sha'][:12]}", code=True))
    if run["started_at"] and run["finished_at"]:
        facts.append(mail.Fact("Took", _duration((run["finished_at"] - run["started_at"]).total_seconds())))
    if run["finished_at"]:
        facts.append(mail.Fact("Finished", _fmt(run["finished_at"])))
    return facts


def _failure(conn: Conn, run: dict[str, Any], base_url: str) -> mail.Message:
    instance = _instance(conn)
    blocked = run["status"] == "blocked"
    where = f"{run['job_name']} in {run['environment_name']}"
    link = f"{base_url}/runs/{run['id']}"
    facts = _run_facts(run, link)
    step = conn.execute(
        "select position, array_to_string(args, ' ') as command, (select count(*) from run_steps where run_id = %s)"
        " as total from run_steps where run_id = %s and status in ('failed', 'error') order by position limit 1",
        (run["id"], run["id"]),
    ).fetchone()
    if step:
        facts.insert(
            1, mail.Fact("Step", f"{step['position']} of {step['total']}: dbt {step['command']}", code=True)
        )
    failing = conn.execute(
        "select unique_id, status, message from run_nodes where run_id = %s"
        " and status in ('error', 'fail', 'runtime error') order by step, unique_id limit 11",
        (run["id"],),
    ).fetchall()
    return mail.Message(
        kind="failure",
        instance_name=instance["name"],
        accent=instance["accent_color"],
        subject=f"[{instance['name']}] {'Blocked' if blocked else 'Failed'}: {where}",
        headline=f"{where} {'is blocked' if blocked else 'failed'}",
        intro=(
            f"Run #{run['id']} didn't start dbt: its MotherDuck account is missing something the run reads. Its page"
            " shows what, and can fix it and run it again."
            if blocked
            else f"Run #{run['id']} failed."
        )
        + " It's the first failure since the job last succeeded.",
        facts=facts,
        error=run["error"],
        nodes=[mail.Node(n["unique_id"], n["status"], n["message"]) for n in failing[:10]],
        more_nodes=len(failing) > 10,
        link=link,
        link_label="View Run",
        note="You won't get another email for this job until it succeeds again.",
    )


def _recovery(conn: Conn, run: dict[str, Any], changed: dict[str, Any], base_url: str) -> mail.Message:
    instance = _instance(conn)
    where = f"{run['job_name']} in {run['environment_name']}"
    link = f"{base_url}/runs/{run['id']}"
    since = f"run #{changed['since_id']}" if changed["since_id"] else "an earlier run"
    when = f" at {_fmt(changed['since_at'])}" if changed["since_at"] else ""
    return mail.Message(
        kind="recovery",
        instance_name=instance["name"],
        accent=instance["accent_color"],
        subject=f"[{instance['name']}] Recovered: {where}",
        headline=f"{where} has recovered",
        intro=f"Run #{run['id']} succeeded. It's the first success since {since} failed{when}.",
        facts=_run_facts(run, link),
        link=link,
        link_label="View Run",
    )


def _duration(seconds: float) -> str:
    s = round(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {(s % 3600) // 60:02d}m"


def _fmt(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


# Delivering


@dataclass(frozen=True)
class SendResult:
    outcome: str  # sent, dropped (this address can't be mailed), retry
    detail: str | None = None
    provider_id: str | None = None


type Sender = Callable[..., SendResult]


def resend_send(
    *,
    api_key: str,
    sender: str,
    to: str,
    subject: str,
    text: str,
    idempotency_key: str,
    html: str | None = None,
) -> SendResult:
    email: dict[str, Any] = {"from": sender, "to": [to], "subject": subject, "text": text}
    if html:
        email["html"] = html
    payload = json.dumps(email).encode()
    request = urllib.request.Request(
        RESEND_URL,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
            "User-Agent": "duckbuild",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return SendResult("sent", provider_id=json.load(response).get("id"))
    except urllib.error.HTTPError as e:
        try:
            error = json.load(e)
        except ValueError:
            error = {}
        return classify(e.code, error)
    except OSError as e:
        return SendResult("retry", f"Couldn't reach Resend: {e}")


def classify(status: int, error: dict[str, Any]) -> SendResult:
    """Turn a Resend error into what to do about it."""
    name = str(error.get("name", ""))
    message = str(error.get("message", "")) or f"HTTP {status}"
    if status == 400 and name == "validation_error" and re.search(r"`to`|\bto\b|recipient", message, re.I):
        return SendResult("dropped", message)
    # Everything else is retried: rate limits, server errors, and setup problems such as a
    # bad key or an unverified domain, which an admin can fix before the alert expires.
    return SendResult("retry", f"{name or 'error'} ({status}): {message}")


def deliver_pending(conn: Conn, settings: Settings, send: Sender = resend_send, limit: int = 50) -> int:
    """Send what's due. Returns how many deliveries were attempted."""
    now = datetime.now(UTC)
    claimed = conn.execute(
        "update alert_deliveries d set next_attempt_at = %s, attempts = attempts + 1"
        " where d.id in (select id from alert_deliveries where status = 'pending' and next_attempt_at <= %s"
        "                order by next_attempt_at limit %s for update skip locked)"
        " returning d.id, d.email, d.attempts, d.alert_id,"
        " (select a.subject from alerts a where a.id = d.alert_id) as subject,"
        " (select a.body from alerts a where a.id = d.alert_id) as body,"
        " (select a.html from alerts a where a.id = d.alert_id) as html,"
        " (select a.created_at from alerts a where a.id = d.alert_id) as created_at",
        (now + LEASE, now, limit),
    ).fetchall()
    if not claimed:
        return 0

    config_error, api_key, sender = resend_config(conn, settings)
    for d in claimed:
        if now - d["created_at"] > EXPIRE_AFTER:
            _settle(conn, d["id"], "failed", "Not sent within 24 hours; dropped as stale.")
            continue
        if not valid_email(d["email"]):
            log.warning("Dropping alert email to %r: not a valid address", d["email"])
            _settle(conn, d["id"], "dropped", "Not a valid email address.")
            continue
        if config_error:
            _retry(conn, d, config_error)
            continue
        assert api_key and sender
        result = send(
            api_key=api_key,
            sender=sender,
            to=d["email"],
            subject=d["subject"],
            text=d["body"],
            html=d["html"],
            idempotency_key=f"duckbuild-alert-delivery-{d['id']}",
        )
        if result.outcome == "sent":
            conn.execute(
                "update alert_deliveries set status = 'sent', sent_at = now(), provider_id = %s, last_error = null"
                " where id = %s",
                (result.provider_id, d["id"]),
            )
        elif result.outcome == "dropped":
            log.warning("Dropping alert email to %s: %s", d["email"], result.detail)
            _settle(conn, d["id"], "dropped", result.detail)
        else:
            _retry(conn, d, result.detail or "Unknown error")
    return len(claimed)


def resend_config(conn: Conn, settings: Settings) -> tuple[str | None, str | None, str | None]:
    """(error, api key, sender). The error explains what's missing, if anything."""
    row = conn.execute(
        "select i.name, i.sender_address, s.sealed from instance i left join secrets s on s.id = i.resend_secret_id"
    ).fetchone()
    assert row is not None
    if row["sealed"] is None:
        return "Resend isn't set up: add an API key under Settings → Email.", None, None
    if not row["sender_address"]:
        return "No sender address: set one under Settings → Email.", None, None
    if not settings.secrets_private_key:
        return (
            "This process has no DUCKBUILD_SECRETS_PRIVATE_KEY, so it can't open the Resend key.",
            None,
            None,
        )
    try:
        api_key = sealing.open_sealed(settings.secrets_private_key, bytes(row["sealed"]))
    except Exception:
        return "The Resend key couldn't be opened. Was the key pair changed? Set it again.", None, None
    name = row["name"].replace('"', "'")
    return None, api_key, f'"{name}" <{row["sender_address"]}>'


def _settle(conn: Conn, delivery_id: int, status: str, error: str | None) -> None:
    conn.execute(
        "update alert_deliveries set status = %s, last_error = %s where id = %s", (status, error, delivery_id)
    )


def _retry(conn: Conn, delivery: dict[str, Any], error: str) -> None:
    wait = BACKOFF_MINUTES[min(delivery["attempts"], len(BACKOFF_MINUTES)) - 1]
    conn.execute(
        "update alert_deliveries set last_error = %s, next_attempt_at = now() + make_interval(mins => %s)"
        " where id = %s",
        (error, wait, delivery["id"]),
    )
