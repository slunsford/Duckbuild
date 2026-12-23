"""What viewers see: the health and freshness of the data going into BI, and nothing of how it's built.

Viewers see only the environments an admin marked for them, usually production, and in those only the jobs
that build what BI reads, never CI. For each job: whether its last run passed, when it last succeeded and when it
runs next. For each environment: when its data was last built, and when the raw data it reads last landed. A run
opens to a summary (status, times, the models it built and how many tests passed) with no log, steps, SQL or
messages, since those are for the people who build the data.
"""

from typing import Any

from duckbuild import ingest, job_types, steps
from duckbuild.db import Conn

BUILT = ("model", "seed", "snapshot")


def environments(conn: Conn, project_id: int | None) -> list[dict[str, Any]]:
    envs = conn.execute(
        "select e.*, (select slug from projects where id = e.project_id) as project_slug,"
        " (select max(finished_at) from runs r where r.environment_id = e.id and r.kind = 'job'"
        f"   and r.pr_number is null and r.finished_at is not null and {steps.BUILT_SQL}) as last_built"
        " from environments e where e.project_id = %s and e.for_viewers and e.active order by e.production desc, e.name",
        (project_id,),
    ).fetchall()
    for env in envs:
        read = [f["id"] for f in ingest.all_read(conn, env)]
        env["raw_landed"] = conn.execute(
            "select max(coalesce(fr.ended_at, fr.created_at)) as at from flight_runs fr"
            " join flights f on f.id = fr.flight_id where f.environment_id = any(%s) and fr.status = 'succeeded'"
            " and (f.raw_since is null or fr.created_at >= f.raw_since)",
            (read,),
        ).fetchone()["at"]
        env["jobs"] = [
            job
            for job in conn.execute(
                "select j.*, last.id as last_id, last.number as last_number, last.status as last_status,"
                " last.finished_at as last_finished, ok.id as ok_id, ok.number as ok_number, ok.finished_at as last_success,"
                " (select min(s.next_run_at) from job_schedules s where s.job_id = j.id and s.enabled"
                "   and not j.schedules_paused) as next_run_at"
                " from jobs j"
                " left join lateral (select id, number, status::text as status, finished_at from runs where job_id = j.id"
                "   and pr_number is null and kind = 'job' and status not in ('queued', 'running')"
                "   order by id desc limit 1) last on true"
                " left join lateral (select r.id, r.number, r.finished_at from runs r where r.job_id = j.id"
                "   and r.pr_number is null and r.kind = 'job' and r.status = 'success'"
                "   order by r.id desc limit 1) ok on true"
                ' where j.environment_id = %s and j.enabled and j.steps @> \'[{"kind": "dbt"}]\' order by j.name',
                (env["id"],),
            ).fetchall()
            # A CI job checks pull requests; it builds nothing BI reads.
            if job_types.kind_of(job) != job_types.CI
        ]
    return envs


# Whether a viewer may open run `r` of environment `e`.
VISIBLE_RUN_SQL = f"(r.kind = 'job' and {steps.HAS_DBT_SQL} and r.pr_number is null and e.for_viewers)"


def can_see_run(conn: Conn, run_id: int) -> bool:
    """Whether a viewer may open a run: a run that builds, not for a pull request, in an environment marked for them."""
    row = conn.execute(
        "select 1 from runs r join environments e on e.id = r.environment_id"
        f" where r.id = %s and {VISIBLE_RUN_SQL}",
        (run_id,),
    ).fetchone()
    return row is not None


def run_summary(conn: Conn, run_id: int) -> dict[str, Any]:
    """The models a run built with their status, and its tests as counts. No messages or SQL."""
    nodes = conn.execute(
        "select distinct on (unique_id) unique_id, resource_type, status from run_nodes where run_id = %s"
        " order by unique_id, step desc",
        (run_id,),
    ).fetchall()
    built = [
        {"name": n["unique_id"].split(".")[-1], "type": n["resource_type"], "status": n["status"]}
        for n in nodes
        if n["resource_type"] in BUILT
    ]
    tests = [n for n in nodes if n["resource_type"] == "test"]
    return {
        "built": sorted(built, key=lambda n: (n["status"] == "success", n["name"])),
        "tests_passed": sum(1 for t in tests if t["status"] == "pass"),
        "tests_warned": sum(1 for t in tests if t["status"] == "warn"),
        "tests_failed": sum(1 for t in tests if t["status"] in ("fail", "error")),
    }
