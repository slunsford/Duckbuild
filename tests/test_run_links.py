from tests.test_environments import ENV


def test_runs_list_links_each_run_to_its_job(admin, sql):
    from duck_wrangler import runs

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/jobs", data={"name": "Nightly build", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    runs.enqueue_job(sql, job_id, "manual")
    assert f'<a href="/jobs/{job_id}">Nightly build</a>' in browser.get("/runs").text


def test_commit_links_follow_the_repository():
    from duck_wrangler.github import commit_url

    sha = "3f9a2c1d8e7b"
    assert (
        commit_url("git@github.com:acme/analytics.git", sha)
        == f"https://github.com/acme/analytics/commit/{sha}"
    )
    assert (
        commit_url("https://github.com/acme/analytics.git", sha)
        == f"https://github.com/acme/analytics/commit/{sha}"
    )
    assert (
        commit_url("https://tok@gitlab.example.com/data/dbt.git", sha)
        == f"https://gitlab.example.com/data/dbt/commit/{sha}"
    )
    assert commit_url("ssh://git@gitlab.example.com/data/dbt.git", sha) is None
    assert commit_url(None, sha) is None


def test_runs_show_durations_in_minutes_and_hours(admin, sql):
    from duck_wrangler import runs

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/jobs", data={"name": "Nightly build", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    run_id = runs.enqueue_job(sql, job_id, "manual")
    sql.execute(
        "update runs set status = 'success', git_sha = '3f9a2c1d8e7b6a5f', started_at = now() - interval '252 seconds',"
        " finished_at = now() where id = %s",
        (run_id,),
    )
    page = browser.get("/runs").text
    assert ">4m<" in page and "/commit/3f9a2c1d8e7b6a5f" in page
