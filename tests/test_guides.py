import contextlib
import json
import uuid
from pathlib import Path

import pytest

from duckbuild import ci, gitevents, guides, operations
from duckbuild.worker import guide_api
from duckbuild.worker.errors import RunError
from tests.conftest import git
from tests.test_ci import deliver, github_setup, hub, pem, pull_request  # noqa: F401 (fixtures)
from tests.test_ingest import add_connection, env_row
from tests.test_worker import TOKEN, log_text, make_env, make_job, run_row, shipping_job, task_log


class FakeAccount:
    """A MotherDuck account's guides, behind the same methods as GuideAPI. Others' guides can be added too."""

    def __init__(self, me="guides_sa"):
        self.me = me
        self.guides: dict[str, dict] = {}
        self.versions: dict[str, list[dict]] = {}
        self.deleted: list[str] = []
        self.tokens: list[str] = []
        self.fail_create: str | None = None
        self.fail_grant: str | None = None
        self.grants: dict[str, set] = {}

    @contextlib.contextmanager
    def open(self, token, work_dir):
        self.tokens.append(token)
        yield self

    def whoami(self):
        return self.me

    def list_guides(self, topic):
        return [dict(g) for g in self.guides.values() if g["topic"] == topic]

    def get(self, guide_id):
        if str(guide_id) not in self.guides:
            raise RunError("Could not find guide")
        return {**self.guides[str(guide_id)], **self.versions[str(guide_id)][-1]}

    def create(self, fields, external_id, comment, owner=None):
        if self.fail_create:
            raise RunError(self.fail_create)
        gid = str(uuid.uuid4())
        self.guides[gid] = {
            "id": gid,
            "title": fields["title"],
            "topic": fields.get("topic"),
            "description": fields.get("description") or "",
            "owner_name": owner or self.me,
            "access": fields["access"],
            "current_version": 1,
        }
        self.versions[gid] = [
            {
                "content": fields["content"],
                "references": fields.get("references") or [],
                "external_id": external_id,
                "comment": comment,
            }
        ]
        return dict(self.guides[gid])

    def update(self, guide_id, content, references, external_id, comment):
        history = self.versions[str(guide_id)]
        history.append(
            {
                "content": content,
                "references": history[-1]["references"] if references is None else references,
                "external_id": external_id,
                "comment": comment,
            }
        )
        self.guides[str(guide_id)]["current_version"] = len(history)
        return dict(self.guides[str(guide_id)])

    def update_metadata(self, guide_id, fields):
        self.guides[str(guide_id)].update({k: v or None if k == "topic" else v for k, v in fields.items()})

    def set_access(self, guide_id, access):
        self.guides[str(guide_id)]["access"] = access

    def grant(self, guide_id, grantees):
        if self.fail_grant:
            raise RunError(self.fail_grant)
        self.grants.setdefault(str(guide_id), set()).update(grantees)

    def delete(self, guide_id):
        if str(guide_id) not in self.guides:
            raise RunError("Could not find guide")
        self.deleted.append(str(guide_id))
        del self.guides[str(guide_id)]


def write(repo: Path, path: str, text: str, message: str = "guide") -> None:
    file = repo / "guides" / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def remove(repo: Path, path: str) -> None:
    git(repo, "rm", "-q", f"guides/{path}")
    git(repo, "commit", "-q", "-m", "remove")


def guides_env(sql, keys, slug="guides", **overrides) -> int:
    values = {
        "target_database": None,
        "dbt_target": None,
        "dbt_version": None,
        **overrides,
    }
    env_id = make_env(sql, keys, slug=slug, **values)
    sql.execute("delete from environment_sources where environment_id = %s", (env_id,))
    return env_id


def publish(worker, sql, env_id) -> int:
    run_id, _ = operations.publish_guides(sql, env_id, "manual", None)
    assert worker.run_once()
    return run_id


NRR = """---
title: Net revenue retention
description: How we compute   NRR.
references:
  - type: catalog
    url: md:analytics_prod
    schema: main
    table: fct_revenue
---
# NRR

Revenue from last year's customers this year, over their revenue last year.
"""


# Reading the repository


def test_scan_reads_each_markdown_file_with_its_folder_as_topic(tmp_path):
    root = tmp_path / "guides"
    (root / "revenue" / "billing").mkdir(parents=True)
    (root / "revenue" / "nrr.md").write_text(NRR)
    (root / "revenue" / "billing" / "invoices.md").write_text("# Invoices\n\nOne row per invoice.\n")
    (root / "joins.md").write_text("Join orders to customers on customer_id.\n")
    (root / "README.md").write_text("# What this folder is\n")
    (root / ".drafts").mkdir()
    (root / ".drafts" / "wip.md").write_text("# Not yet\n")
    (root / "chart.png").write_bytes(b"\x89PNG")
    (root / "outside.md").symlink_to(tmp_path / "secret.md")

    found, problems = guides.scan(tmp_path, "guides")
    assert problems == []
    by_path = {g.path: g for g in found}
    assert sorted(by_path) == ["joins.md", "revenue/billing/invoices.md", "revenue/nrr.md"]
    nrr = by_path["revenue/nrr.md"]
    assert (nrr.title, nrr.topic, nrr.description, nrr.access) == (
        "Net revenue retention",
        "revenue",
        "How we compute NRR.",
        None,
    )
    assert nrr.content.startswith("# NRR\n") and "---" not in nrr.content
    assert nrr.references == [
        {"type": "catalog", "url": "md:analytics_prod", "schema": "main", "table": "fct_revenue"}
    ]
    # The first heading names a guide without a title; the file's name names one without either.
    assert (by_path["revenue/billing/invoices.md"].title, by_path["revenue/billing/invoices.md"].topic) == (
        "Invoices",
        "revenue/billing",
    )
    assert (by_path["joins.md"].title, by_path["joins.md"].topic) == ("Joins", None)
    assert guides.scan(tmp_path, "../elsewhere") == (
        [],
        ["The guides directory ../elsewhere must be inside the repository."],
    )
    assert guides.scan(tmp_path, "missing") == ([], [])


@pytest.mark.parametrize(
    ("path", "text", "problem"),
    [
        ("Revenue/nrr.md", "# NRR\n", "Its folder is its topic, so Revenue must be lowercase"),
        ("nrr.md", "---\ntitle: [unclosed\n---\n# NRR\n", "Its front matter isn't valid YAML"),
        ("nrr.md", "---\n- a list\n---\n# NRR\n", "Its front matter must be a mapping"),
        ("nrr.md", "---\ntitle: NRR\n---\n\n", "It has nothing in it besides its front matter."),
        ("nrr.md", "---\naccess: everyone\n---\n# NRR\n", "access must be organization or user."),
        ("nrr.md", "---\nreferences: md:x\n---\n# NRR\n", "references must be a list."),
        ("nrr.md", "---\nreferences:\n  - type: table\n---\n# NRR\n", "Reference 1's type must be catalog"),
        ("nrr.md", "---\nreferences:\n  - type: catalog\n---\n# NRR\n", "Reference 1 needs a url"),
        (
            "nrr.md",
            "---\nreferences:\n  - type: catalog\n    url: md:a\n    table: t\n---\n# NRR\n",
            "Reference 1 needs the schema its table, view or macro is in.",
        ),
        (
            "nrr.md",
            "---\nreferences:\n  - type: dive\n    uuid: nope\n---\n# NRR\n",
            "Reference 1 needs the uuid of the dive it names.",
        ),
        (
            "nrr.md",
            "---\nreferences:\n  - type: catalog\n    url: md:a\n    colour: blue\n---\n# NRR\n",
            "Reference 1 has colour, which a reference can't have.",
        ),
    ],
)
def test_a_guide_that_cant_be_read_is_a_problem(tmp_path, path, text, problem):
    file = tmp_path / "guides" / path
    file.parent.mkdir(parents=True)
    file.write_text(text)
    found, problems = guides.scan(tmp_path, "guides")
    assert found == [] and len(problems) == 1
    assert problems[0].startswith(f"{path}: {problem}"), problems


def test_changes_compare_only_what_the_repository_states():
    guide = guides.Guide(path="nrr.md", title="NRR", topic="revenue", content="# NRR\n\nText.\n")
    current = {
        "title": "NRR",
        "topic": "revenue",
        "description": "Set in MotherDuck",
        "access": "user",
        "content": "# NRR\r\n\r\nText.",
        "references": [{"type": "catalog", "url": "md:a", "schema": None, "uuid": None}],
    }
    # Line endings and trailing newlines aren't changes, and what the file leaves out keeps MotherDuck's.
    assert guides.changes(guide, current) == {}
    guide.references = [{"type": "catalog", "url": "md:a"}]
    assert guides.changes(guide, current) == {}
    guide.title, guide.topic, guide.access, guide.description = (
        "Net revenue retention",
        None,
        "organization",
        "",
    )
    guide.content = "# NRR\n\nNew text.\n"
    assert guides.changes(guide, current) == {
        "content": "# NRR\n\nNew text.\n",
        "title": "Net revenue retention",
        "topic": "",
        "description": "",
        "access": "organization",
    }


def test_references_are_written_as_motherduck_takes_them():
    sql = guide_api._references(
        [{"type": "catalog", "url": "md:a", "schema": "main", "table": "t"}, {"type": "guide", "uuid": "x'y"}]
    )
    assert sql.startswith("[{'type': 'catalog', 'url': 'md:a', 'schema': 'main', 'table': 't'}::STRUCT(")
    assert "'uuid': 'x''y'}::STRUCT(" in sql and sql.endswith("[]")


# Publishing


def test_publish_creates_updates_and_leaves_alone(worker, sql, keys, repo):
    account = FakeAccount()
    worker.guide_api = account.open
    env_id = guides_env(sql, keys)
    write(repo, "revenue/nrr.md", NRR)
    write(repo, "joins.md", "---\naccess: user\nowner: me\n---\n# Joins\n\nOn customer_id.\n")

    first = publish(worker, sql, env_id)
    log = log_text(sql, first)
    assert run_row(sql, first)["status"] == "success", log
    sha = git(repo, "rev-parse", "HEAD")
    assert "Found 2 guides in guides/: joins.md, revenue/nrr.md" in log
    assert "Created revenue/nrr.md (version 1, shared with the organization)" in log
    assert "Created joins.md (version 1, shared with its owner only)" in log
    assert "joins.md: Ignored owner in its front matter." in log
    assert TOKEN not in log and account.tokens == [TOKEN]
    rows = {r["path"]: r for r in sql.execute("select * from guides where environment_id = %s", (env_id,))}
    nrr = rows["revenue/nrr.md"]
    assert (nrr["title"], nrr["topic"], nrr["access"], nrr["version"], nrr["published_sha"]) == (
        "Net revenue retention",
        "revenue",
        "organization",
        1,
        sha,
    )
    made = account.get(nrr["guide_id"])
    assert made["description"] == "How we compute NRR." and made["external_id"] == sha
    assert made["comment"] == f"Published by Duckbuild from {sha[:12]}"
    assert made["references"][0]["table"] == "fct_revenue"

    second = publish(worker, sql, env_id)
    assert "revenue/nrr.md is up to date (version 1)" in log_text(sql, second)
    assert (
        sql.execute("select published_run_id from guides where path = 'joins.md'").fetchone()[
            "published_run_id"
        ]
        == first
    )

    # A new text appends a version; a new title or folder changes its metadata; access is set on its own.
    write(repo, "revenue/nrr.md", NRR.replace("over their", "divided by their"))
    git(repo, "mv", "guides/joins.md", "guides/joins-howto.md")
    git(repo, "commit", "-q", "-m", "rename")
    account.set_access(rows["joins.md"]["guide_id"], "organization")  # Changed by hand in MotherDuck.
    third = publish(worker, sql, env_id)
    log = log_text(sql, third)
    assert "Updated revenue/nrr.md: content (version 2)" in log
    # A renamed file is a new guide; the old one stays in MotherDuck until a person deletes it.
    assert "Created joins-howto.md (version 1, shared with its owner only)" in log
    assert "joins.md is no longer in guides/. It stays in MotherDuck until someone deletes it" in log
    assert sql.execute("select missing_since from guides where path = 'joins.md'").fetchone()["missing_since"]
    assert account.get(nrr["guide_id"])["current_version"] == 2


def test_metadata_and_access_follow_the_file(worker, sql, keys, repo):
    account = FakeAccount()
    worker.guide_api = account.open
    env_id = guides_env(sql, keys)
    write(repo, "nrr.md", "# NRR\n\nText.\n")
    publish(worker, sql, env_id)
    guide_id = sql.execute("select guide_id from guides").fetchone()["guide_id"]

    write(
        repo,
        "nrr.md",
        "---\ntitle: Net revenue retention\naccess: user\ndescription: NRR\n---\n# NRR\n\nText.\n",
    )
    run_id = publish(worker, sql, env_id)
    assert "Updated nrr.md: title, description, access (version 1)" in log_text(sql, run_id)
    found = account.get(guide_id)
    assert (found["title"], found["description"], found["access"], found["current_version"]) == (
        "Net revenue retention",
        "NRR",
        "user",
        1,
    )
    assert sql.execute("select access from guides").fetchone()["access"] == "user"


def test_one_bad_guide_publishes_nothing(worker, sql, keys, repo):
    account = FakeAccount()
    worker.guide_api = account.open
    env_id = guides_env(sql, keys)
    write(repo, "nrr.md", "# NRR\n")
    write(repo, "Bad Topic/joins.md", "# Joins\n")
    run_id = publish(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "failed"
    assert "Couldn't read Bad Topic/joins.md: Its folder is its topic" in log
    assert "Didn't publish anything: every guide in guides/ has to be right before any is." in log
    assert account.guides == {} and account.tokens == []


def test_publish_takes_over_and_republishes(worker, sql, keys, repo):
    account = FakeAccount()
    worker.guide_api = account.open
    env_id = guides_env(sql, keys)
    # Written by hand before: taken over. One by someone else, or by another environment, is left alone.
    mine = account.create({"title": "NRR", "topic": "revenue", "access": "user", "content": "old"}, "", "")
    account.create(
        {"title": "Joins", "topic": None, "access": "organization", "content": "x"}, "", "", owner="someone"
    )
    theirs = account.create({"title": "Churn", "topic": None, "access": "user", "content": "x"}, "", "")
    other = guides_env(sql, keys, slug="other")
    connection = sql.execute("select connection_id from environments where id = %s", (env_id,)).fetchone()
    sql.execute(
        "update environments set connection_id = %s where id = %s", (connection["connection_id"], other)
    )
    sql.execute(
        "insert into guides (environment_id, path, guide_id, title, access) values (%s, 'churn.md', %s, 'Churn',"
        " 'user')",
        (other, theirs["id"]),
    )
    write(repo, "revenue/nrr.md", "# NRR\n\nNew.\n")
    write(repo, "joins.md", "# Joins\n")
    write(repo, "churn.md", "# Churn\n")

    run_id = publish(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "Taking over revenue/nrr.md: guides_sa already has a guide called NRR in MotherDuck." in log
    assert "Updated revenue/nrr.md: content (version 2)" in log
    assert "Created joins.md" in log and "Created churn.md" in log
    assert (
        str(sql.execute("select guide_id from guides where path = 'revenue/nrr.md'").fetchone()["guide_id"])
        == (mine["id"])
    )

    # Deleted in MotherDuck by someone: published again.
    del account.guides[mine["id"]]
    run_id = publish(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert "revenue/nrr.md is no longer in MotherDuck; publishing it again." in log
    assert "Created revenue/nrr.md" in log


def test_a_guide_that_fails_doesnt_stop_the_rest(worker, sql, keys, repo):
    account = FakeAccount()
    worker.guide_api = account.open
    env_id = guides_env(sql, keys)
    write(repo, "nrr.md", "# NRR\n")
    account.fail_create = "Permission denied: organization guides"
    run_id = publish(worker, sql, env_id)
    assert run_row(sql, run_id)["status"] == "failed"
    assert "Couldn't publish nrr.md: Permission denied: organization guides" in log_text(sql, run_id)
    assert sql.execute("select count(*) as n from guides").fetchone()["n"] == 0


def test_a_push_starts_the_jobs_that_publish_guides(sql, keys):
    env_id = guides_env(sql, keys)
    project = sql.execute("select project_id from environments where id = %s", (env_id,)).fetchone()[
        "project_id"
    ]
    shipping_job(sql, env_id, "publish guides")
    status, message = gitevents.push(sql, project, {"ref": "refs/heads/main", "after": "abc1234"})
    assert status == "done" and "queued 1 of 1 job." in message
    # One still waiting covers the next push too.
    status, message = gitevents.push(sql, project, {"ref": "refs/heads/main", "after": "def5678"})
    assert "queued 0 of 1 job." in message
    runs = sql.execute(
        "select r.trigger, r.kind, s.kind as step from runs r join run_steps s on s.run_id = r.id where r.environment_id = %s",
        (env_id,),
    ).fetchall()
    assert runs == [{"trigger": "git", "kind": "job", "step": "publish_guides"}]


# The UI


def test_an_environment_that_only_publishes_guides(admin, sql, worker, repo):
    browser, _ = admin
    add_connection(browser, name="Guides", account="guides_sa")
    data = {
        "name": "Guides",
        "slug": "guides",
        "ref_kind": "branch",
        "ref_name": "main",
        "connection_id": "2",
    }
    created = browser.post("/projects/main/environments", data=data, follow_redirects=False)
    assert created.status_code == 303, created.text
    env = env_row(sql, "guides")
    assert (env["raw_database"], env["target_database"], env["dbt_target"]) == (
        None,
        None,
        None,
    )
    page = browser.get("/guides")
    assert "New Job" in page.text and "Run Command" not in page.text
    assert "/guides/settings/databases" not in browser.get("/guides/settings").text
    assert browser.get("/guides/settings/databases").status_code == 404
    # It has no target database, so its jobs publish and run no dbt.
    refused = browser.post("/guides/jobs", data={"name": "Build", "steps": ["build"], "enabled": "on"})
    assert refused.status_code == 422 and "Guides has no target database" in refused.text
    made = browser.post(
        "/guides/jobs",
        data={
            "name": "Publish",
            "steps": ["publish guides"],
            "enabled": "on",
            "on_merges_and_releases": "on",
        },
        follow_redirects=False,
    )
    assert made.status_code == 303, made.text
    page = browser.get("/guides")
    assert "Nothing published yet." in page.text and "<code>guides/</code>" in page.text

    # Reconcile has nothing to read for it.
    from duckbuild import reconcile

    assert [e["slug"] for e in reconcile.load_environments(sql, env["project_id"])] == []

    published = browser.post("/guides/guides/publish", follow_redirects=False)
    run_id = int(published.headers["location"].rsplit("/", 1)[1])
    step = sql.execute("select kind from run_steps where run_id = %s", (run_id,)).fetchone()
    assert step == {"kind": "publish_guides"}
    assert "Publish Guides" in browser.get("/guides").text


def test_a_dropped_guide_is_deleted_only_when_a_person_asks(admin, sql, worker, repo):
    browser, _ = admin
    account = FakeAccount(me="prod_sa")
    worker.guide_api = account.open
    browser.post(
        "/projects/main/environments",
        data={
            "name": "Guides",
            "slug": "guides",
            "ref_kind": "branch",
            "ref_name": "main",
            "connection_id": "1",
        },
    )
    env = env_row(sql, "guides")
    write(repo, "nrr.md", "# NRR\n")
    write(repo, "joins.md", "# Joins\n")
    publish(worker, sql, env["id"])
    remove(repo, "joins.md")
    publish(worker, sql, env["id"])
    joins = sql.execute("select * from guides where path = 'joins.md'").fetchone()
    nrr = sql.execute("select * from guides where path = 'nrr.md'").fetchone()

    page = browser.get("/guides").text
    assert "Not in the Repository" in page and f"/guides/guides/{joins['id']}/delete" in page
    # A guide still in the repository can't be deleted here.
    assert browser.post(f"/guides/guides/{nrr['id']}/delete").status_code == 404

    asked = browser.post(f"/guides/guides/{joins['id']}/delete", follow_redirects=False)
    assert asked.status_code == 303
    assert "Deleting" in browser.get("/guides").text
    assert worker.run_once()
    # It stays on the environment's page, where the row says it's being deleted.
    assert asked.headers["location"].endswith("#guides")
    task_id = sql.execute("select max(id) as id from tasks").fetchone()["id"]
    log = task_log(sql, task_id)
    assert "Deleted joins.md (Joins) from MotherDuck, as" in log
    assert account.deleted == [str(joins["guide_id"])]
    assert sql.execute("select count(*) as n from guides where path = 'joins.md'").fetchone()["n"] == 0
    assert sql.execute(
        "select 1 from audit_log where action = 'guides.delete' and target_id = 'joins.md'"
    ).fetchone()


# Checking a pull request's guides


def guides_branch(repo: Path, name: str, changes: dict[str, str | None]) -> str:
    """A branch that writes (or, for None, removes) guides, and its SHA. The checkout goes back to main."""
    git(repo, "checkout", "-q", "-b", name, "main")
    for path, text in changes.items():
        file = repo / "guides" / path
        if text is None:
            file.unlink()
        else:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", name)
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return sha


def test_compare_lists_what_publishing_would_change():
    def guide(path, title="T", content="text\n", **kw):
        return guides.Guide(path=path, title=title, topic=guides.topic_of(path), content=content, **kw)

    published = [
        {"path": "same.md", "title": "T", "stated": guides.stated(guide("same.md")), "missing_since": None},
        {
            "path": "edited.md",
            "title": "T",
            "stated": guides.stated(guide("edited.md")),
            "missing_since": None,
        },
        {
            "path": "gone.md",
            "title": "Gone",
            "stated": guides.stated(guide("gone.md")),
            "missing_since": None,
        },
        {"path": "old.md", "title": "Old", "stated": guides.stated(guide("old.md")), "missing_since": "x"},
        {"path": "back.md", "title": "T", "stated": guides.stated(guide("back.md")), "missing_since": "x"},
    ]
    found = [
        guide("same.md"),
        guide("edited.md", title="New title", content="new text\n", access="user"),
        guide("back.md"),
        guide("revenue/new.md"),
    ]
    # A guide with no record is compared with MotherDuck, or said to be unknown when it couldn't be.
    assert next((c["path"], c["change"]) for c in guides.compare(found, published)["changes"]) == (
        "revenue/new.md",
        "unknown",
    )
    report = guides.compare(found, published, {"revenue/new.md": {"change": "new"}})
    assert report["unchanged"] == 1
    assert [(c["path"], c["change"], c["fields"]) for c in report["changes"]] == [
        ("revenue/new.md", "new", []),
        ("edited.md", "changed", ["content", "title", "access"]),
        ("back.md", "back", []),
        ("gone.md", "gone", []),
    ]
    assert guides.change_words(report["changes"][1]) == "Changes content, title, access"


def preview_env(sql, keys, step: str) -> int:
    """A CI job's environment, whose databases are shared with a role and a user, with a CI job that has this step."""
    env_id = guides_env(sql, keys, slug="dev", name="Development")
    share = sql.execute(
        "insert into environment_shares (environment_id, name, database_name) values (%s, 'dev', 'analytics_dev')"
        " returning id",
        (env_id,),
    ).fetchone()["id"]
    sql.execute(
        "insert into share_grants (share_id, grantee_type, grantee) values (%s, 'role', 'builders'), (%s, 'user', 'ana')",
        (share, share),
    )
    make_job(sql, env_id, name="CI Job", steps=[step], on_pull_request=True)
    return env_id


def test_a_ci_job_publishes_a_pull_requests_guides_as_previews(
    app,
    sql,
    keys,
    worker,
    hub,  # noqa: F811
    github_setup,  # noqa: F811
    repo,
):
    account = FakeAccount()
    worker.guide_api = account.open
    prod = guides_env(sql, keys, name="Production")
    shipping_job(sql, prod, "publish guides")
    write(repo, "revenue/nrr.md", NRR)
    write(repo, "joins.md", "# Joins\n")
    publish(worker, sql, prod)
    dev = preview_env(sql, keys, "publish guides")

    sha = guides_branch(
        repo,
        "edit-guides",
        {
            "revenue/nrr.md": NRR.replace("Net revenue retention", "NRR"),
            "churn.md": "# Churn\n\nSee [[Joins]].\n",
        },
    )
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    # Only the CI job runs: there's no check of guides of its own any more.
    [run] = sql.execute("select * from runs where pr_number = 7").fetchall()
    assert (run["environment_id"], run["kind"]) == (dev, "job")
    assert worker.run_once()
    log = log_text(sql, run["id"])
    assert run_row(sql, run["id"])["status"] == "success", log
    assert "Compared with what Production last published, publishing this commit would:" in log
    assert "churn.md: New" in log and "revenue/nrr.md: Changes title" in log

    previews = {g["title"]: g for g in account.guides.values() if g["title"].startswith("PR #7")}
    assert set(previews) == {"PR #7 · Churn", "PR #7 · Joins", "PR #7 · NRR"}
    churn = previews["PR #7 · Churn"]
    # Private to the account, then shared with whoever Development's databases are shared with.
    assert churn["access"] == "user"
    assert account.grants[churn["id"]] == {("role", "builders"), ("user", "ana")}
    # A mention names the other preview, never the published guide.
    joins = previews["PR #7 · Joins"]["id"]
    assert {"type": "guide", "uuid": joins} in account.get(churn["id"])["references"]
    assert (
        f"Published the preview of churn.md: https://app.motherduck.com/guides/pr-7-churn-{churn['id']}"
        in log
    )
    assert "Previews are shared with role builders, user ana, as Development's databases are." in log

    [comment] = hub.to("/issues/7/comments", "POST")
    assert "#### Guides: CI Job" in comment["body"] and "2 guides would change" in comment["body"]
    assert (
        f"| [Churn](https://app.motherduck.com/guides/pr-7-churn-{churn['id']}) | `churn.md` |"
        in comment["body"]
    )
    assert "Duckbuild: Guides" not in str(hub.to("/check-runs", "POST"))

    # A later commit updates the same previews, and deletes one that's gone from the pull request.
    later = guides_branch(
        repo, "edit-guides-2", {"revenue/nrr.md": NRR.replace("Net revenue retention", "NRR")}
    )
    deliver(app, pull_request("synchronize", later))
    worker.process_webhooks()
    assert worker.run_once()
    titles = sorted(g["title"] for g in account.guides.values() if g["title"].startswith("PR #7"))
    assert titles == ["PR #7 · Joins", "PR #7 · NRR"] and account.deleted == [churn["id"]]
    assert account.guides[joins]["current_version"] == 3

    # A broken guide publishes nothing and fails the step.
    broken = guides_branch(repo, "broken-guides", {"Bad Topic/x.md": "# X\n"})
    deliver(app, pull_request("synchronize", broken))
    worker.process_webhooks()
    third = sql.execute("select * from runs where pr_number = 7 order by id desc").fetchone()
    assert worker.run_once()
    assert run_row(sql, third["id"])["status"] == "failed"
    assert "Didn't publish any previews" in log_text(sql, third["id"])

    # Closing the pull request deletes the previews.
    deliver(app, pull_request("closed", broken))
    worker.process_webhooks()
    cleanup = sql.execute("select * from tasks where kind = 'cleanup'").fetchone()
    assert worker.run_once()
    assert "Deleted the guide preview of joins.md" in task_log(sql, cleanup["id"])
    assert not [g for g in account.guides.values() if g["title"].startswith("PR #7")]
    assert sql.execute("select count(*) as n from pull_request_previews").fetchone()["n"] == 0
    # What Production published is untouched.
    assert sorted(g["title"] for g in account.guides.values()) == ["Joins", "Net revenue retention"]


# The `motherduck guide` CLI's layout


def cli_guide(root: Path, folder: str, content: str, **meta) -> None:
    directory = root / folder
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "guide.md").write_text(content)
    (directory / "guide.metadata.json").write_text(json.dumps(meta))


START = """# Warehouse

<!-- guide-lint: ignore fct_x -->
Start with [[Sales metrics index]].


<!-- generated:tables domain=sales -->
| table |
<!-- /generated -->

```sql
select 1 -- [[not a mention]] <!-- kept -->
```
"""


def test_scan_reads_the_cli_layout(tmp_path):
    root = tmp_path / "guides"
    sales_id = str(uuid.uuid4())
    cli_guide(root, "warehouse", START, title="Warehouse: start here", topic="", access="organization")
    cli_guide(
        root,
        "sales/sales-metrics",
        "Every metric.\n",
        id=sales_id.upper(),
        title="Sales metrics index",
        topic="sales",
        description="Every governed metric.",
        references=[{"type": "catalog", "url": "md:_share/x/1", "schema": "marts", "table": "fact_sales"}],
    )
    (root / "sales" / "notes.md").write_text("# Notes\n\nA plain guide beside them.\n")
    (root / "README.md").write_text("# About\n")

    found, problems = guides.scan(tmp_path, "guides")
    assert problems == []
    by_path = {g.path: g for g in found}
    assert sorted(by_path) == ["sales/notes.md", "sales/sales-metrics", "warehouse"]
    metrics = by_path["sales/sales-metrics"]
    # The metadata's topic wins over the folder, and an empty one is the top level.
    assert (metrics.topic, metrics.guide_id, metrics.description) == (
        "sales",
        sales_id,
        "Every governed metric.",
    )
    assert metrics.references == [
        {"type": "catalog", "url": "md:_share/x/1", "schema": "marts", "table": "fact_sales"}
    ]
    start = by_path["warehouse"]
    assert (start.title, start.topic, start.access, start.guide_id) == (
        "Warehouse: start here",
        None,
        "organization",
        None,
    )
    # Comments go and mentions are bold, except in code blocks.
    assert start.content == (
        "# Warehouse\n\nStart with **Sales metrics index**.\n\n| table |\n\n"
        "```sql\nselect 1 -- [[not a mention]] <!-- kept -->\n```\n"
    )
    assert start.mentions == ["sales/sales-metrics"]
    assert by_path["sales/notes.md"].topic == "sales"


@pytest.mark.parametrize(
    ("meta", "content", "problem"),
    [
        (
            {"title": "A"},
            "See [[Nowhere]].\n",
            "a: It mentions [[Nowhere]], but no guide here has that title.",
        ),
        ({"title": "A", "id": "nope"}, "Text.\n", "a: id must be the uuid of a MotherDuck guide."),
        ({"title": "A", "topic": "Sales"}, "Text.\n", "a: topic is a MotherDuck topic, so Sales must be"),
        ({"title": "A", "colour": "blue"}, "<!-- only a comment -->\n", "a: Its guide.md has nothing in it."),
    ],
)
def test_a_cli_guide_that_cant_be_read_is_a_problem(tmp_path, meta, content, problem):
    cli_guide(tmp_path / "guides", "a", content, **meta)
    _, problems = guides.scan(tmp_path, "guides")
    assert len(problems) == 1 and problems[0].startswith(problem), problems


def test_two_guides_cant_claim_one_id(tmp_path):
    same = str(uuid.uuid4())
    cli_guide(tmp_path / "guides", "a", "A.\n", id=same, title="A")
    cli_guide(tmp_path / "guides", "b", "B.\n", id=same, title="B")
    (tmp_path / "guides" / "bad.json").write_text("{")
    assert guides.scan(tmp_path, "guides")[1] == ["b: Its id is also a's; each guide needs its own."]


def test_references_compare_as_motherduck_returns_them():
    target = str(uuid.uuid4())
    returned = [
        {"type": "guide", "url": None, "schema": None, "guide_id": uuid.UUID(target), "dive_id": None},
        {"type": "catalog", "url": "md:a", "schema": "main", "table": "t", "guide_id": None},
    ]
    assert guides.normal_references(returned) == [
        {"type": "guide", "uuid": target},
        {"type": "catalog", "url": "md:a", "schema": "main", "table": "t"},
    ]
    guide = guides.Guide(
        path="a",
        title="A",
        topic=None,
        content="A.\n",
        references=[
            {"type": "catalog", "url": "md:a", "schema": "main", "table": "t"},
            {"type": "guide", "uuid": target.upper()},
        ],
    )
    # Order and the uuid's case aren't changes.
    assert guides.changes(guide, {"title": "A", "content": "A.", "references": returned}) == {}


def test_publish_adopts_by_id_and_links_mentions(worker, sql, keys, repo):
    account = FakeAccount()
    worker.guide_api = account.open
    env_id = guides_env(sql, keys, ref_kind="tag", ref_name="v2.0.0")
    # Published before by another script: one is found by its id, whoever made it and whatever its title.
    metrics = account.create(
        {"title": "Sales metrics", "topic": "sales", "access": "organization", "content": "Old."},
        "",
        "",
        owner="data_team",
    )
    # A copy under the same topic and title is never taken over by title, since a file's id claims it.
    account.create(
        {"title": "Sales metrics index", "topic": "sales", "access": "organization", "content": "x"}, "", ""
    )
    for folder, content, meta in [
        ("warehouse", START, {"title": "Warehouse: start here", "topic": ""}),
        (
            "sales/sales-metrics",
            "Every metric. See [[Warehouse: start here]].\n",
            {"id": metrics["id"], "title": "Sales metrics index", "topic": "sales"},
        ),
    ]:
        directory = repo / "guides" / folder
        directory.mkdir(parents=True)
        (directory / "guide.md").write_text(content)
        (directory / "guide.metadata.json").write_text(json.dumps(meta))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "guides")
    git(repo, "tag", "v2.0.0")
    sha = git(repo, "rev-parse", "HEAD")

    first = publish(worker, sql, env_id)
    log = log_text(sql, first)
    assert run_row(sql, first)["status"] == "success", log
    assert "Adopting sales/sales-metrics: its id is Sales metrics in MotherDuck (version 1)." in log
    assert "Created warehouse (version 1, shared with the organization)" in log
    assert "Updated sales/sales-metrics: content, references, title (version 2)" in log
    assert len(account.guides) == 3
    rows = {r["path"]: r for r in sql.execute("select * from guides where environment_id = %s", (env_id,))}
    warehouse_id = str(rows["warehouse"]["guide_id"])
    assert str(rows["sales/sales-metrics"]["guide_id"]) == metrics["id"]
    # The new guide was created first, so the guide mentioning it references it, and the other way round.
    adopted = account.get(metrics["id"])
    assert adopted["references"] == [{"type": "guide", "uuid": warehouse_id}]
    assert adopted["content"] == "Every metric. See **Warehouse: start here**.\n"
    assert account.get(warehouse_id)["references"] == [{"type": "guide", "uuid": metrics["id"]}]
    assert "<!--" not in account.get(warehouse_id)["content"].split("```")[0]
    assert adopted["comment"] == f"Published by Duckbuild from v2.0.0 ({sha[:12]})"
    assert adopted["external_id"] == sha

    second = publish(worker, sql, env_id)
    log = log_text(sql, second)
    assert (
        "sales/sales-metrics is up to date (version 2)" in log
        and "warehouse is up to date (version 1)" in log
    )


def test_a_preview_compares_unpublished_guides_with_motherduck(worker, sql, keys, repo):
    account = FakeAccount()
    worker.guide_api = account.open
    env_id = guides_env(sql, keys)
    shipping_job(sql, env_id, "publish guides")
    dev = preview_env(sql, keys, "publish guides")
    held = account.create(
        {"title": "Held", "topic": "sales", "access": "organization", "content": "Same.\n"}, "", "", owner="x"
    )
    for name in ("Dup", "Dup"):
        account.create({"title": name, "topic": None, "access": "organization", "content": "x"}, "", "")
    sha = guides_branch(
        repo,
        "adopt",
        {
            "sales/held/guide.md": "Changed.\n",
            "sales/held/guide.metadata.json": json.dumps(
                {"id": held["id"], "title": "Held", "topic": "sales"}
            ),
            "dup.md": "# Dup\n",
            "brand-new.md": "# Brand new\n",
        },
    )
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 't', 'u', %s, 'open' from environments where id = %s",
        (sha, env_id),
    )
    job = sql.execute("select id from jobs where environment_id = %s", (dev,)).fetchone()["id"]
    run_id = ci.enqueue_build(sql, job, 7, sha, None)
    assert worker.run_once()
    report = sql.execute("select guides_report from runs where id = %s", (run_id,)).fetchone()[
        "guides_report"
    ]
    words = {c["path"]: guides.change_words(c) for c in report["changes"]}
    assert words == {
        "dup.md": "Can't be published: guides_sa has 2 guides called Dup in no topic ("
        + words["dup.md"].split("(")[1],
        "brand-new.md": "New",
        "sales/held": "Adopts Held (version 1), changes content",
    }
    # A guide that couldn't be published there fails the step, though each still gets its preview.
    assert run_row(sql, run_id)["status"] == "failed"
    assert len(account.guides) == 6


def test_a_preview_that_cant_be_shared_stays_private_and_is_kept(worker, sql, keys, repo):
    account = FakeAccount()
    account.fail_grant = 'Parser Error: syntax error at or near "GUIDE"'
    worker.guide_api = account.open
    dev = preview_env(sql, keys, "publish guides")
    write(repo, "joins.md", "# Joins\n")
    sha = guides_branch(repo, "edit", {"joins.md": "# Joins\n\nEdited.\n"})
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 't', 'u', %s, 'open' from environments where id = %s",
        (sha, dev),
    )
    job = sql.execute("select id from jobs where environment_id = %s", (dev,)).fetchone()["id"]
    first = ci.enqueue_build(sql, job, 7, sha, None)
    assert worker.run_once()
    log = log_text(sql, first)
    # The preview is still published and recorded, so a later run updates it and closing the pull request deletes it.
    assert run_row(sql, first)["status"] == "success", log
    assert (
        "Couldn't share the preview of joins.md with role builders, user ana, so only dev_sa can open it:"
        ' Parser Error: syntax error at or near "GUIDE"' in log
    ), log
    assert "Previews are shared with" not in log
    [preview] = account.guides.values()
    assert preview["access"] == "user" and account.grants == {}
    assert sql.execute("select count(*) as n from pull_request_previews").fetchone()["n"] == 1
    second = ci.enqueue_build(sql, job, 7, sha, None)
    assert worker.run_once()
    assert "Updated the preview of joins.md" in log_text(sql, second)
    assert len(account.guides) == 1


def test_stated_references_that_match_motherduck_arent_a_change(worker, sql, keys, repo):
    account = FakeAccount()
    worker.guide_api = account.open
    prod = guides_env(sql, keys, name="Production")
    shipping_job(sql, prod, "publish guides")
    write(repo, "joins.md", "# Joins\n")
    write(repo, "churn.md", "# Churn\n\nSee [[Joins]].\n")
    write(repo, "orders.md", "# Orders\n")
    publish(worker, sql, prod)
    ids = {g["title"]: g["id"] for g in account.guides.values()}
    dev = preview_env(sql, keys, "publish guides")
    # The pull request writes down the references the guides already have, and gives one a new one.
    sha = guides_branch(
        repo,
        "state-references",
        {
            "churn.md": f"---\nreferences:\n  - type: guide\n    uuid: {ids['Joins'].upper()}\n---\n"
            "# Churn\n\nSee [[Joins]].\n",
            "orders.md": f"---\nreferences:\n  - type: guide\n    uuid: {ids['Joins']}\n---\n# Orders\n",
        },
    )
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 't', 'u', %s, 'open' from environments where id = %s",
        (sha, prod),
    )
    job = sql.execute("select id from jobs where environment_id = %s", (dev,)).fetchone()["id"]
    run_id = ci.enqueue_build(sql, job, 7, sha, None)
    assert worker.run_once()
    report = sql.execute("select guides_report from runs where id = %s", (run_id,)).fetchone()[
        "guides_report"
    ]
    assert [(c["path"], guides.change_words(c)) for c in report["changes"]] == [
        ("orders.md", "Changes references")
    ]
    assert report["unchanged"] == 2


def test_compare_checks_changed_references_against_motherduck():
    joins = str(uuid.uuid4())
    before = guides.Guide(path="churn.md", title="Churn", topic=None, content="x\n")
    after = guides.Guide(
        path="churn.md",
        title="Churn",
        topic=None,
        content="x\n",
        references=[{"type": "guide", "uuid": joins}],
    )
    published = [
        {"path": "churn.md", "title": "Churn", "stated": guides.stated(before), "missing_since": None}
    ]
    assert guides.restated_references([after], published) == {"churn.md"}
    assert guides.restated_references([before], published) == set()
    changed = [{"path": "churn.md", "title": "Churn", "change": "changed", "fields": ["references"]}]
    # Without MotherDuck's references the stated change stands; with them, it's a change only if they differ.
    assert guides.compare([after], published)["changes"] == changed
    assert guides.compare([after], published, None)["changes"] == changed
    assert guides.compare([after], published, {"churn.md": None}) == {"changes": [], "unchanged": 1}
    looked_up = {"churn.md": {"change": "changed", "fields": ["references"]}}
    assert guides.compare([after], published, looked_up)["changes"] == changed
