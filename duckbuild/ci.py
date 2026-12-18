"""CI: pull requests start runs, and their results go back to GitHub as a check run and one comment.

A pull request run builds the PR's head commit into a database of its own, `<target database>_pr_<number>`
(or, if the job asks, into schemas `ci_pr_<number>` and `ci_pr_<number>_<custom schema>` of the target
database). Closing the PR queues a cleanup task in the same environment's queue, so it can never drop
anything under a build.

A CI job's Publish Guides and Publish Dives steps publish the pull request's guides and dives as previews in its
environment, shared with the people its data is shared with, and say what publishing them would change
(worker/previews.py). Their links go in the comment.

A CI job's Check Flights step lists what deploying the pull request's flights would change in the environment that
deploys them on a merge or release, and fails on a problem (worker/flights.py check_step). Its Run Flights step runs
each changed flight once, as a flight of the pull request's own that writes to a zero-copy clone of the environment's
raw database, `<raw database>_pr_<number>`, which the job's dbt steps then read.
"""

import logging
from collections.abc import Iterable
from typing import Any

from duckbuild import branding, diffs, flight_checks, flights, guides, runs, tasks
from duckbuild.db import Conn
from duckbuild.github import GitHubApp, GitHubError

log = logging.getLogger(__name__)

COMMENT_MARKER = "<!-- duckbuild-ci -->"
# What starts a run. Other actions (edited, labeled, assigned…) don't change the code.
BUILD_ACTIONS = {"opened", "reopened", "synchronize", "ready_for_review"}
FAILING = ("error", "fail", "runtime error")
# Models listed per job in the pull request comment; the run page has the rest.
COMMENT_MODELS = 15
# Guides or dives listed per CI run in the comment.
COMMENT_GUIDES = 15
# The kinds of run a pull request starts.
PR_KINDS = ["job"]
# Flights listed per check in the comment, and in a check run's summary.
COMMENT_FLIGHTS = 15
CHECK_FLIGHTS = 50
# GitHub takes up to 65,535 characters of a check run's text.
CHECK_TEXT = 60_000

CONCLUSIONS = {
    "success": "success",
    "failed": "failure",
    "error": "failure",
    "cancelled": "cancelled",
    "blocked": "action_required",
}
LABELS = {
    "queued": "⏸ Queued",
    "running": "⏳ Running",
    "success": "✅ Passed",
    "failed": "❌ Failed",
    "error": "⚠️ Couldn't finish",
    "cancelled": "⚪ Cancelled",
    "blocked": "🛑 Blocked",
}


def schema_prefix(number: int) -> str:
    return f"ci_pr_{number}"


def pr_database(target_database: str, number: int) -> str:
    return f"{target_database}_pr_{number}"


def owned_schemas(names: Iterable[str], number: int) -> list[str]:
    """The schemas a pull request's runs made: its own, and one per custom schema a model builds into.

    `ci_pr_1` must not claim `ci_pr_12`, so the prefix has to end at an underscore or at the name's end.
    """
    prefix = schema_prefix(number)
    return sorted(n for n in names if n == prefix or n.startswith(prefix + "_"))


def _built_into(run: dict[str, Any]) -> str | None:
    if run["database_override"]:
        return f"database `{run['database_override']}`"
    return f"schema `{run['schema_override']}`" if run["schema_override"] else None


def check_name(app_name: str, job_name: str) -> str:
    """A job's check run on a pull request, under the instance's name. Branch protection requires checks by this
    name, so renaming the instance means updating a rule that requires one."""
    return f"{app_name}: {job_name}"


def enqueue_build(
    conn: Conn,
    job_id: int,
    number: int,
    sha: str,
    installation: int | None,
    triggered_by: int | None = None,
) -> int:
    """Queue a job's run of a pull request's commit, into a database or schemas of the pull request's own. One in an
    environment that builds nothing only runs flights, into a clone of its raw database."""
    job = conn.execute(
        "select j.steps, j.environment_id, j.pr_isolation, e.target_database from jobs j"
        " join environments e on e.id = j.environment_id where j.id = %s",
        (job_id,),
    ).fetchone()
    if job is None:
        raise LookupError(f"No job {job_id}")
    isolation = job["pr_isolation"] if job["target_database"] else None
    return runs.enqueue(
        conn,
        environment_id=job["environment_id"],
        steps=job["steps"],
        trigger="ci",
        triggered_by=triggered_by,
        job_id=job_id,
        pr_number=number,
        pr_sha=sha,
        schema_override=schema_prefix(number) if isolation == "schema" else None,
        database_override=pr_database(job["target_database"], number) if isolation == "database" else None,
        installation_id=installation,
    )


# Handling pull request events


class Dispatcher:
    """Turns verified pull request events into runs, and keeps GitHub told about them."""

    def __init__(self, conn: Conn, app: GitHubApp | None, project_id: int, repo: str, base_url: str):
        self.conn = conn
        self.app = app
        self.project_id = project_id
        self.repo = repo
        self.base_url = base_url

    def pull_request(self, payload: dict[str, Any]) -> tuple[str, str]:
        """Returns (status, note) for the delivery: 'done' if something happened, else 'ignored'."""
        action = payload.get("action")
        pr = payload["pull_request"]
        if action != "closed" and action not in BUILD_ACTIONS:
            return "ignored", f"Nothing to do for {action}."
        installation = (payload.get("installation") or {}).get("id")
        number = pr["number"]
        self.conn.execute(
            "insert into pull_requests (project_id, number, title, url, head_sha, state, installation_id)"
            " values (%s, %s, %s, %s, %s, %s, %s)"
            " on conflict (project_id, number) do update set title = excluded.title, url = excluded.url,"
            " head_sha = excluded.head_sha, state = excluded.state,"
            " installation_id = coalesce(excluded.installation_id, pull_requests.installation_id),"
            " updated_at = now()",
            (
                self.project_id,
                number,
                pr["title"][:300],
                pr["html_url"],
                pr["head"]["sha"],
                "closed" if action == "closed" else "open",
                installation,
            ),
        )
        if action == "closed":
            return self._closed(number, installation)
        return self._build(number, pr, installation)

    def _build(self, number: int, pr: dict[str, Any], installation: int | None) -> tuple[str, str]:
        jobs = self.conn.execute(
            "select j.id, j.name from jobs j join environments e on e.id = j.environment_id"
            " where j.on_pull_request and j.enabled and e.active and e.project_id = %s order by j.id",
            (self.project_id,),
        ).fetchall()
        if not jobs:
            return "ignored", "No enabled job runs on pull requests."
        sha = pr["head"]["sha"]
        head_repo = ((pr["head"].get("repo") or {}).get("full_name") or "").lower()
        # Code from a fork would run with the environment's token. Only branches in this repository
        # build; whoever can push one already has write access.
        from_fork = head_repo != self.repo
        started = 0
        for job in jobs:
            self._supersede(number, job["id"])
            if from_fork:
                self._skipped_check(installation, job["name"], sha)
                continue
            run_id = enqueue_build(self.conn, job["id"], number, sha, installation)
            self._report(run_id, lambda reporter, run_id=run_id: reporter.queued(run_id))
            started += 1
        if from_fork:
            return "done", "Pull requests from forks don't run: they would use the environment's token."
        return "done", f"Queued {started} run{'s' if started != 1 else ''} for #{number}."

    def _supersede(self, number: int, job_id: int) -> None:
        """A newer commit replaces older runs of the same job: queued ones are dropped, running ones stopped."""
        for old in self.conn.execute(
            "select id from runs where project_id = %s and pr_number = %s and job_id = %s and kind = 'job'"
            " and status in ('queued', 'running')",
            (self.project_id, number, job_id),
        ).fetchall():
            if runs.request_cancel(self.conn, old["id"]) == "cancelled":
                # A queued run never reaches the worker, so close its check here.
                self._report(old["id"], lambda reporter, run_id=old["id"]: reporter.finished(run_id))

    def _closed(self, number: int, installation: int | None) -> tuple[str, str]:
        for active in self.conn.execute(
            "select id from runs where project_id = %s and pr_number = %s and kind = any(%s)"
            " and status in ('queued', 'running')",
            (self.project_id, number, PR_KINDS),
        ).fetchall():
            if runs.request_cancel(self.conn, active["id"]) == "cancelled":
                self._report(active["id"], lambda reporter, run_id=active["id"]: reporter.finished(run_id))
        # Each environment its runs made something in, so cleanup touches exactly that and nothing else: a database its
        # builds went into, one its flights loaded, or schemas.
        made = self.conn.execute(
            "select environment_id, bool_or(schema_override is not null) as schemas,"
            " max(database_override) as database from runs where project_id = %s and pr_number = %s and kind = 'job'"
            " group by environment_id order by environment_id",
            (self.project_id, number),
        ).fetchall()
        queued = 0
        for env in made:
            pending = self.conn.execute(
                "select 1 from tasks where project_id = %s and pr_number = %s and environment_id = %s"
                " and kind = 'cleanup' and status = 'queued'",
                (self.project_id, number, env["environment_id"]),
            ).fetchone()
            if pending:
                continue
            tasks.enqueue(
                self.conn,
                environment_id=env["environment_id"],
                kind="cleanup",
                trigger="ci",
                pr_number=number,
                schema_override=schema_prefix(number) if env["schemas"] else None,
                database_override=env["database"],
            )
            queued += 1
        if not made:
            return "ignored", f"#{number} never ran here, so there's nothing to clean up."
        return (
            "done",
            f"Queued {queued} cleanup{'s' if queued != 1 else ''} of #{number}.",
        )

    def _skipped_check(self, installation: int | None, job_name: str, sha: str) -> None:
        if self.app is None or installation is None:
            return
        try:
            check = self.app.create_check_run(
                installation,
                self.repo,
                name=check_name(branding.instance_name(self.conn), job_name),
                head_sha=sha,
                status="completed",
                conclusion="neutral",
                output={
                    "title": "Skipped: the pull request is from a fork",
                    "summary": "Builds run with the environment's credentials, so"
                    f" {branding.instance_name(self.conn)} only builds branches in this repository. Push the branch"
                    " here to run CI.",
                },
            )
            log.info("Check run %s: skipped a fork's pull request", check)
        except GitHubError as e:
            log.warning("Couldn't report a skipped check: %s", e)

    def _report(self, run_id: int, action) -> None:
        if self.app is not None:
            action(Reporter(self.conn, self.app, self.project_id, self.repo, self.base_url))


# Telling GitHub


def summarize(conn: Conn, base_url: str, run: dict[str, Any]) -> tuple[str, str, str]:
    """The check's title, a markdown summary, and the failing nodes."""
    counts = conn.execute(
        "select resource_type, count(*) as n from run_nodes where run_id = %s"
        " and resource_type in ('model', 'test', 'seed', 'snapshot') group by 1 order by 1",
        (run["id"],),
    ).fetchall()
    failing = conn.execute(
        "select unique_id, message from run_nodes where run_id = %s and status = any(%s)"
        " order by step, unique_id limit 21",
        (run["id"], list(FAILING)),
    ).fetchall()
    warned = conn.execute(
        "select count(*) as n from run_nodes where run_id = %s and status = 'warn'", (run["id"],)
    ).fetchone()
    warnings = warned["n"] if warned else 0
    built = ", ".join(f"{c['n']} {c['resource_type']}{'' if c['n'] == 1 else 's'}" for c in counts)
    status = run["status"]
    if status == "success":
        title = "Passed" + (f" with {warnings} warning{'s' if warnings != 1 else ''}" if warnings else "")
    elif status == "failed":
        title = f"{min(len(failing), 20)}{'+' if len(failing) > 20 else ''} failing" if failing else ""
        deploy = run.get("deploy_report")
        deploying = _flights_title(deploy) if deploy and _deploy_problems(deploy) else ""
        title = ", ".join(filter(None, [deploying, _failed_runs(run["flights_report"]), title])) or "Failed"
    elif status == "error":
        title = "Couldn't finish"
    elif status == "blocked":
        title = "Blocked: MotherDuck isn't set up for this run"
    else:
        title = "Cancelled" if not run["error"] else run["error"][:100]
    link = _run_url(base_url, run)
    lines = [f"**{LABELS.get(status, status)}**" + (f" · {built}" if built else "")]
    if run["error"]:
        lines.append(run["error"])
    if run["pr_sha"]:
        into = _built_into(run)
        lines.append(
            f"[View the run]({link}) · commit `{run['pr_sha'][:7]}`" + (f" · {into}" if into else "")
        )
    deploy = run.get("deploy_report")
    if deploy and deploy["flights"]:
        lines.append(
            f"Compared with what's deployed in {deploy.get('environment')}, deploying its flights would change these."
        )
        lines.append("\n".join(_flight_rows(_runs_url(base_url, run), deploy, CHECK_FLIGHTS, link)))
    elif deploy and not _deploy_problems(deploy):
        lines.append(f"Deploying its flights would change nothing in {deploy.get('environment')}.")
    report = run["flights_report"]
    if report and report["flights"]:
        if report["database"]:
            lines.append(f"Its changed flights loaded `{report['database']}`, a clone the build then read.")
        lines.append("\n".join(_flight_rows(_runs_url(base_url, run), report, CHECK_FLIGHTS, link)))
    diff = diffs.load(conn, run["id"])
    if diff is not None:
        lines.append(f"**Data diff:** {diffs.headline(diff)} · [see the diff]({link}#data-diff)")
    text = "\n".join(
        [f"- {_cell(p)}" for p in (_deploy_problems(deploy) if deploy else [])]
        + [f"- `{n['unique_id']}`: {(n['message'] or '').strip()[:300]}" for n in failing[:20]]
    )
    if len(failing) > 20:
        text += f"\n- …and more; see [the run]({link})."
    if report:
        text = "\n".join(
            filter(None, [text, *_flight_details(_runs_url(base_url, run), report, link, len(text.encode()))])
        )
    return title, "\n\n".join(lines), text


class Reporter:
    """Check runs and the pull request comment. A failure here is logged, never allowed to fail a run."""

    def __init__(self, conn: Conn, app: GitHubApp, project_id: int, repo: str, base_url: str):
        self.conn = conn
        self.app = app
        self.project_id = project_id
        self.repo = repo
        self.base_url = base_url

    def _run(self, run_id: int) -> dict[str, Any] | None:
        run = self.conn.execute(
            "select r.id, r.number, r.kind, r.status::text as status, r.pr_number, r.pr_sha, r.installation_id,"
            " r.check_run_id, r.error, r.started_at, r.finished_at, r.schema_override, r.database_override,"
            " r.guides_report, r.flights_report, r.dives_report, r.deploy_report, j.name as job_name, e.project_id,"
            " e.id as environment_id, e.name as environment_name, p.slug as project_slug"
            " from runs r join jobs j on j.id = r.job_id join environments e on e.id = r.environment_id"
            " join projects p on p.id = r.project_id where r.id = %s and r.kind = 'job'",
            (run_id,),
        ).fetchone()
        if run is None or run["pr_number"] is None or run["installation_id"] is None:
            return None
        return run

    def queued(self, run_id: int) -> None:
        run = self._run(run_id)
        if run is not None:
            self._create(run, "queued")

    def _create(self, run: dict[str, Any], status: str) -> None:
        run_id = run["id"]
        try:
            check = self.app.create_check_run(
                run["installation_id"],
                self.repo,
                name=check_name(branding.instance_name(self.conn), run["job_name"]),
                head_sha=run["pr_sha"],
                status=status,
                details_url=_run_url(self.base_url, run),
                external_id=str(run_id),
            )
        except GitHubError as e:
            log.warning("Couldn't create the check run for run %s: %s", run_id, e)
            return
        self.conn.execute("update runs set check_run_id = %s where id = %s", (check, run_id))

    def started(self, run_id: int) -> None:
        run = self._run(run_id)
        if run is None:
            return
        if run["check_run_id"] is None:
            # The web app queues reruns, and it can't sign in to GitHub, so their check starts here.
            self._create(run, "in_progress")
            return
        try:
            self.app.update_check_run(
                run["installation_id"], self.repo, run["check_run_id"], status="in_progress"
            )
        except GitHubError as e:
            log.warning("Couldn't update the check run for run %s: %s", run_id, e)

    def finished(self, run_id: int) -> None:
        run = self._run(run_id)
        if run is None:
            return
        title, summary, text = self.summarize(run)
        output = {"title": title, "summary": summary, **({"text": text} if text else {})}
        try:
            if run["check_run_id"] is None:
                # Creating it failed when the run was queued; make it now that the result is known.
                check = self.app.create_check_run(
                    run["installation_id"],
                    self.repo,
                    name=check_name(branding.instance_name(self.conn), run["job_name"]),
                    head_sha=run["pr_sha"],
                    status="completed",
                    conclusion=CONCLUSIONS.get(run["status"], "failure"),
                    details_url=_run_url(self.base_url, run),
                    external_id=str(run_id),
                    output=output,
                )
                self.conn.execute("update runs set check_run_id = %s where id = %s", (check, run_id))
            else:
                self.app.update_check_run(
                    run["installation_id"],
                    self.repo,
                    run["check_run_id"],
                    status="completed",
                    conclusion=CONCLUSIONS.get(run["status"], "failure"),
                    output=output,
                )
        except GitHubError as e:
            log.warning("Couldn't complete the check run for run %s: %s", run_id, e)
        if run["status"] != "cancelled":
            self.comment(run["pr_number"], run["installation_id"])

    def summarize(self, run: dict[str, Any]) -> tuple[str, str, str]:
        return summarize(self.conn, self.base_url, run)

    def comment(self, number: int, installation: int) -> None:
        """Create the pull request's comment, or update it in place."""
        pr = self.conn.execute(
            "select comment_id, head_sha from pull_requests where project_id = %s and number = %s",
            (self.project_id, number),
        ).fetchone()
        if pr is None:
            return
        body = self.comment_body(number)
        try:
            if pr["comment_id"]:
                try:
                    self.app.update_comment(installation, self.repo, pr["comment_id"], body)
                    return
                except GitHubError as e:
                    if e.status != 404:
                        raise
                    # Someone deleted it; start a new one.
            comment = self.app.create_comment(installation, self.repo, number, body)
            self.conn.execute(
                "update pull_requests set comment_id = %s where project_id = %s and number = %s",
                (comment, self.project_id, number),
            )
        except GitHubError as e:
            log.warning("Couldn't update the comment on #%s: %s", number, e)

    def comment_body(self, number: int) -> str:
        latest = self.conn.execute(
            "select distinct on (r.job_id) r.id, r.number, r.status::text as status, r.pr_sha, r.flights_report,"
            " r.guides_report, r.dives_report, r.deploy_report,"
            " j.name as job_name, p.slug as project_slug"
            " from runs r join jobs j on j.id = r.job_id join projects p on p.id = r.project_id"
            " where r.project_id = %s and r.pr_number = %s and r.kind = 'job' order by r.job_id, r.id desc",
            (self.project_id, number),
        ).fetchall()
        rows = [
            f"| {r['job_name']} | {LABELS.get(r['status'], r['status'])} | `{(r['pr_sha'] or '')[:7]}` |"
            f" [Run #{r['number']}]({_run_url(self.base_url, r)}) |"
            for r in sorted(latest, key=lambda r: r["job_name"])
        ]
        lines = [
            COMMENT_MARKER,
            f"### {branding.instance_name(self.conn)} CI",
            "",
            "| Job | Result | Commit | |",
            "| --- | --- | --- | --- |",
            *rows,
        ]
        previews = self.conn.execute(
            "select e.slug, e.name, p.slug as project_slug, (select count(*) from projects) as projects"
            " from docs_sites d join environments e on e.id = d.environment_id join projects p on p.id = e.project_id"
            " where p.id = %s and d.pr_number = %s order by lower(e.name)",
            (self.project_id, number),
        ).fetchall()
        if previews:
            links = ", ".join(
                f"[{d['name']}]({self.base_url}"
                f"{docs_preview_path(d['projects'], d['project_slug'], d['slug'], number)})"
                for d in previews
            )
            lines += ["", f"Docs preview: {links}"]
        for r in sorted(latest, key=lambda r: r["job_name"]):
            lines += flights_section(self.base_url, r)
            lines += flight_runs_section(self.base_url, r)
            lines += published_section(self.base_url, r, "guide")
            lines += published_section(self.base_url, r, "dive")
            lines += diff_section(self.conn, self.base_url, r)
        return "\n".join(lines)


def _runs_url(base_url: str, run: dict[str, Any]) -> str:
    """Where the pages of the run's project's runs are."""
    return f"{base_url}/{run['project_slug']}/runs"


def _run_url(base_url: str, run: dict[str, Any]) -> str:
    return f"{_runs_url(base_url, run)}/{run['number']}"


def docs_preview_path(projects: int, project_slug: str, environment_slug: str, number: int) -> str:
    """Where a pull request's preview of an environment's docs is served (see web/routes_docs.py)."""
    base = f"/docs/{environment_slug}/" if projects == 1 else f"/docs/{project_slug}/{environment_slug}/"
    return f"{base}pr-{number}/"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def diff_section(conn: Conn, base_url: str, run: dict[str, Any]) -> list[str]:
    """The comment's data diff for one job's run: a line for the whole of it, and a row per model that changed."""
    diff = diffs.load(conn, run["id"])
    if diff is None:
        return []
    link = f"{_run_url(base_url, run)}#data-diff"
    out = [
        "",
        f"#### Data diff: {_cell(run['job_name'])}",
        "",
        f"{diffs.headline(diff)} · [Full diff]({link})",
    ]
    shown = [m for m in diff["models"] if m["differs"] or m["change"] == "error"]
    if not shown:
        return out
    if diff["raw_counts"]:
        out += ["", diffs.NEWER]
    out += [
        "",
        "| Model | Rows | Added | Removed | Changed | Columns |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for m in shown[:COMMENT_MODELS]:
        if m["change"] == "compared":
            changed = "—" if m["primary_key"] is None else f"{m['changed_rows']:,}"
            cells = [
                diffs.rows_summary(m),
                f"{m['added_rows']:,}",
                f"{m['removed_rows']:,}",
                changed,
                ", ".join(m["column_changes"]) or "",
            ]
        else:
            cells = [
                {"added": "Added", "removed": "Removed", "error": "Error"}.get(m["change"], ""),
                "",
                "",
                "",
                "",
            ]
        out.append(f"| `{_cell(m['name'])}` | " + " | ".join(_cell(c) for c in cells) + " |")
    if len(shown) > COMMENT_MODELS:
        out.append(f"\n…and {len(shown) - COMMENT_MODELS} more in [the full diff]({link}).")
    return out


# A CI run's Publish Guides and Publish Dives steps: their previews, and what publishing would change.


def _published_title(report: dict[str, Any], noun: str) -> str:
    problems, changes = len(report["problems"]), len(report["changes"])
    errors = sum(1 for c in report["changes"] if c["change"] == "error")
    if problems:
        return f"{problems} problem{'s' if problems != 1 else ''} in {noun}s"
    if errors:
        return f"{errors} {noun}{'s' if errors != 1 else ''} can't be published"
    if changes:
        return f"{changes} {noun}{'s' if changes != 1 else ''} would change"
    return f"No changes to {noun}s"


def _change_rows(changes: list[dict[str, Any]], limit: int, link: str, noun: str) -> list[str]:
    rows = [f"| {noun.capitalize()} | Change |", "| --- | --- |"]
    rows += [
        f"| {_cell(c['title'])} `{_cell(c['path'])}` | {_cell(guides.change_words(c))} |"
        for c in changes[:limit]
    ]
    if len(changes) > limit:
        rows.append(f"\n…and {len(changes) - limit} more on [the run]({link}).")
    return rows


def published_section(base_url: str, run: dict[str, Any], noun: str) -> list[str]:
    """The comment's section for one CI run's guides or dives: links to their previews, the problems that kept them
    from being published, and what publishing them would change."""
    report = run["guides_report" if noun == "guide" else "dives_report"]
    if not report or "problems" not in report:
        return []
    link = _run_url(base_url, run)
    out = ["", f"#### {noun.capitalize()}s: {_cell(run['job_name'])}", "", _published_title(report, noun)]
    shown = report.get("previews") or []
    if shown:
        out += ["", "| Preview | Path |", "| --- | --- |"]
        out += [
            f"| [{_cell(p['title'])}]({p['url']}) | `{_cell(p['path'])}` |" for p in shown[:COMMENT_GUIDES]
        ]
        if len(shown) > COMMENT_GUIDES:
            out.append(f"\n…and {len(shown) - COMMENT_GUIDES} more on [the run]({link}).")
    if report["problems"]:
        out += [""] + [f"- {_cell(p)}" for p in report["problems"][:COMMENT_GUIDES]]
        if len(report["problems"]) > COMMENT_GUIDES:
            out.append(f"- …and {len(report['problems']) - COMMENT_GUIDES} more on [the run]({link}).")
    if report["changes"]:
        out += [
            "",
            f"Compared with what {_cell(report.get('environment') or '')} last published, publishing would change:",
            "",
            *_change_rows(report["changes"], COMMENT_GUIDES, link, noun),
        ]
    return out


# A CI run's Check Flights step: what deploying the pull request's flights would change.


def _flights_title(report: dict[str, Any]) -> str:
    problems = len(report["problems"]) + sum(1 for f in report["flights"] if f["change"] == "refused")
    if problems:
        return f"{problems} problem{'s' if problems != 1 else ''} in flights"
    changes = len(report["flights"])
    return (
        f"{changes} flight{'s' if changes != 1 else ''} would change" if changes else "No changes to flights"
    )


def _failed_runs(report: dict[str, Any] | None) -> str:
    """How many of a pull request's flights failed, if any, in words."""
    ran = [f["run"] for f in (report or {}).get("flights", []) if f.get("run")]
    failed = [r for r in ran if r["status"] not in flight_checks.PASSED]
    if not failed:
        return ""
    title = f"{len(failed)} flight run{'s' if len(failed) != 1 else ''} failed"
    return title + (", possibly external" if all(r.get("external") for r in failed) else "")


def flight_runs_section(base_url: str, run: dict[str, Any]) -> list[str]:
    """The comment's flight runs for one job's run: each flight the pull request changes and how its run went."""
    report = run["flights_report"]
    if not report or not report["flights"]:
        return []
    link = _run_url(base_url, run)
    return [
        "",
        f"#### Flights: {_cell(run['job_name'])}",
        "",
        *_flight_rows(_runs_url(base_url, run), report, COMMENT_FLIGHTS, link),
    ]


def _flight_rows(runs_url: str, report: dict[str, Any], limit: int, link: str) -> list[str]:
    shown = report["flights"][:limit]
    if any(f.get("run") for f in report["flights"]):
        rows = ["| Flight | Change | Pull Request Run |", "| --- | --- | --- |"]
        rows += [
            f"| {_cell(f['name'])} | {_cell(flights.change_words(f))} | {_flight_run_link(runs_url, f.get('run'))} |"
            for f in shown
        ]
    else:
        rows = ["| Flight | Change |", "| --- | --- |"]
        rows += [f"| {_cell(f['name'])} | {_cell(flights.change_words(f))} |" for f in shown]
    if len(report["flights"]) > limit:
        rows.append(f"\n…and {len(report['flights']) - limit} more on [the run]({link}).")
    return rows


def _flight_run_link(runs_url: str, run: dict[str, Any] | None) -> str:
    if not run:
        return ""
    words = _cell(flight_checks.status_words(run))
    return f"[{words}]({runs_url}/{run['check_run_number']}/flights/{run['id']})" if "id" in run else words


def _flight_run_details(runs_url: str, f: dict[str, Any]) -> list[str]:
    """One flight's pull request run in the check's text: what it did, its rows beside production's, and warnings."""
    run = f["run"]
    out = ["", f"### {f['name']}", "", _flight_run_link(runs_url, run)]
    for note in flight_checks.notes(run):
        out.append(f"- {_cell(note)}")
    out += [f"- ⚠️ {_cell(w)}" for w in run.get("warnings") or []]
    tables = run.get("tables") or []
    if tables:
        out += ["", f"| Table | Rows | {_cell(flight_checks.beside(run))} |", "| --- | --- | --- |"]
        out += [
            f"| {_cell(t['name'])} | {t['rows']} | {t['production']} |" for t in tables[: flight_checks.SHOWN]
        ]
        if len(tables) > flight_checks.SHOWN:
            out += ["", f"…and {len(tables) - flight_checks.SHOWN} more tables on the flight run's page."]
    if run["status"] not in flight_checks.PASSED and run.get("tail"):
        out += ["", "The end of its log:", "```", *run["tail"], "```"]
    return out


def _flight_details(runs_url: str, report: dict[str, Any], link: str, used: int) -> list[str]:
    """Each flight run's details, failures first. GitHub refuses a text over its limit, so whatever doesn't fit after
    what's already there is left to the run's page."""
    text: list[str] = []
    ran = [f for f in report["flights"] if f.get("run")]
    for f in sorted(ran, key=lambda f: f["run"]["status"] in flight_checks.PASSED):
        details = _flight_run_details(runs_url, f)
        if used + len("\n".join(text + details).encode()) > CHECK_TEXT:
            return [*text, "", f"The rest is on [the run]({link})."]
        text += details
    return text


def _deploy_problems(report: dict[str, Any]) -> list[str]:
    return report["problems"] + [f"{f['name']}: {f['error']}" for f in report["flights"] if f.get("error")]


def flights_section(base_url: str, run: dict[str, Any]) -> list[str]:
    """The comment's section for one CI run's Check Flights step: its problems, then what deploying would change."""
    report = run.get("deploy_report")
    if report is None:
        return []
    link = _run_url(base_url, run)
    out = ["", f"#### Flights Deploy: {_cell(run['job_name'])}", "", _flights_title(report)]
    problems = _deploy_problems(report)
    if problems:
        out += [""] + [f"- {_cell(p)}" for p in problems[:COMMENT_FLIGHTS]]
    if report["flights"]:
        out += [
            "",
            f"Compared with what's deployed in {_cell(report.get('environment') or '')}, deploying would change:",
            "",
            *_flight_rows(_runs_url(base_url, run), report, COMMENT_FLIGHTS, link),
        ]
    return out
