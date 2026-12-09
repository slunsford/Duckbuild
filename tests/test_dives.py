import contextlib
import json
import uuid
from pathlib import Path

import pytest

from duckbuild import dives, gitevents, operations
from duckbuild.worker import dive_api
from duckbuild.worker.errors import RunError
from tests.conftest import git
from tests.test_ci import deliver, github_setup, hub, pem, pull_request  # noqa: F401 (fixtures)
from tests.test_ingest import env_row
from tests.test_worker import TOKEN, log_text, make_env, run_row


class FakeAccount:
    """A MotherDuck account's dives, behind the same methods as DiveAPI. Others' dives can be added too."""

    def __init__(self, me="dives_sa", new_access="owner"):
        self.me = me
        # Who a new dive is shared with depends on the organization.
        self.new_access = new_access
        self.dives: dict[str, dict] = {}
        self.versions: dict[str, list[dict]] = {}
        self.deleted: list[str] = []
        self.tokens: list[str] = []
        self.calls: list[str] = []
        self.refuse_status: str | None = None

    @contextlib.contextmanager
    def open(self, token, work_dir):
        self.tokens.append(token)
        yield self

    def whoami(self):
        return self.me

    def list_dives(self):
        return [dict(d) for d in self.dives.values() if d["owner_name"] == self.me]

    def get(self, dive_id):
        if str(dive_id) not in self.dives:
            raise RunError("Dive not found")
        latest = self.versions[str(dive_id)][-1]
        return {
            **self.dives[str(dive_id)],
            "content": latest["content"],
            "required_resources": latest["resources"],
        }

    def create(self, title, description, content, resources, owner=None):
        self.calls.append("create")
        dive_id = str(uuid.uuid4())
        self.dives[dive_id] = {
            "id": dive_id,
            "title": title,
            "description": description,
            "owner_name": owner or self.me,
            "current_version": 1,
            "status": "draft",
            "status_applies_to_version": None,
            "access": self.new_access,
        }
        self.versions[dive_id] = [{"content": content, "resources": list(resources), "description": None}]
        return {"id": dive_id, "current_version": 1}

    def update(self, dive_id, content, resources, version_description):
        self.calls.append("update")
        history = self.versions[str(dive_id)]
        history.append({"content": content, "resources": list(resources), "description": version_description})
        self.dives[str(dive_id)]["current_version"] = len(history)
        return len(history)

    def update_metadata(self, dive_id, fields):
        self.calls.append("update_metadata")
        self.dives[str(dive_id)].update(fields)

    def set_status(self, dive_id, status, version):
        self.calls.append(f"set_status {status} {version}")
        if status == self.refuse_status:
            raise RunError("Only an organization admin can endorse a dive")
        self.dives[str(dive_id)].update(status=status, status_applies_to_version=version)

    def set_access(self, dive_id, access):
        self.calls.append(f"set_access {access}")
        self.dives[str(dive_id)]["access"] = access

    def delete(self, dive_id):
        self.deleted.append(str(dive_id))
        del self.dives[str(dive_id)]


SHARE = "md:_share/analytics/0b0b0b0b-0000-4000-8000-000000000000"
PIPELINE = f"""import {{ useSQLQuery }} from "@motherduck/react-sql-query";

export const REQUIRED_DATABASES = [
  {{ type: 'share', path: '{SHARE}', alias: 'analytics' }},
];

const STAGES = `SELECT stage, count(*) AS n FROM "analytics"."main"."opportunities" WHERE region = ${{region}}`;

export default function Pipeline() {{
  const stages = useSQLQuery(STAGES);
  return <main>Don't panic: {{stages.data?.length}} stages</main>;
}}
"""


def write_dive(root: Path, folder: str, source: str = PIPELINE, **meta) -> None:
    directory = root / folder
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "index.tsx").write_text(source)
    (directory / "dive.metadata.json").write_text(json.dumps({"title": "Pipeline", **meta}, indent=2))


def commit(repo: Path, folder: str, source: str = PIPELINE, message: str = "dive", **meta) -> None:
    write_dive(repo / "dives", folder, source, **meta)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def dives_env(sql, keys, slug="dives", **overrides) -> int:
    values = {"kind": "dives", "target_database": None, "dbt_target": None, "dbt_version": None, **overrides}
    env_id = make_env(sql, keys, slug=slug, **values)
    sql.execute("delete from environment_sources where environment_id = %s", (env_id,))
    return env_id


def publish(worker, sql, env_id) -> int:
    run_id, _ = operations.publish_dives(sql, env_id, "manual", None)
    assert worker.run_once()
    return run_id


# Reading the repository


def test_scan_reads_each_dive_folder(tmp_path):
    root = tmp_path / "dives"
    write_dive(root, "sales/pipeline", id="5B6102D0-E55D-47FB-914C-53F7032D0924", status="ready", version=4)
    write_dive(root, "churn", title="Churn", description="  Who left.  ", access="owner")
    write_dive(root, ".drafts/scratch")
    # A dive's folder isn't searched for more dives.
    write_dive(root, "churn/old")
    (root / "notes").mkdir()
    (root / "notes" / "index.tsx").write_text(PIPELINE)
    (root / "linked").symlink_to(root / "churn")

    found, problems = dives.scan(tmp_path, "dives")
    assert problems == ["notes: It has index.tsx but no dive.metadata.json; a dive's folder needs both."]
    assert [d.path for d in found] == ["churn", "sales/pipeline"]
    churn, pipeline = found
    assert (churn.title, churn.description, churn.access, churn.status, churn.dive_id) == (
        "Churn",
        "Who left.",
        "owner",
        None,
        None,
    )
    assert (pipeline.dive_id, pipeline.status, pipeline.description) == (
        "5b6102d0-e55d-47fb-914c-53f7032d0924",
        "ready",
        None,
    )
    assert pipeline.resources == [{"type": "share", "url": SHARE, "alias": "analytics"}]
    assert pipeline.notes == []
    assert dives.scan(tmp_path, "../outside")[1] == [
        "The dives directory ../outside must be inside the repository."
    ]


def test_the_source_is_read_as_the_cli_reads_it():
    source = dives.analyze(PIPELINE)
    assert source.queries == [
        (
            10,
            'SELECT stage, count(*) AS n FROM "analytics"."main"."opportunities" WHERE region = __dive_value__',
        )
    ]
    # Strings with escapes and quoted keys are plain strings; a re-export as default is a default export.
    other = dives.analyze(
        'export const REQUIRED_DATABASES: Resource[] = [{ "type": "database", path: "md:sales\\u005fdb",'
        " alias: 'sales' }];\nfunction D() { return null; }\nexport { D as default };\n"
    )
    assert other.resources == [{"type": "database", "url": "md:sales_db", "alias": "sales"}]


@pytest.mark.parametrize(
    "source, meta, problem",
    [
        (PIPELINE, "{not json", "Its dive.metadata.json isn't valid JSON"),
        (PIPELINE, '["Pipeline"]', "Its dive.metadata.json must be an object"),
        (PIPELINE, '{"status": "approved"}', "status must be draft, ready, endorsed or archived."),
        (PIPELINE, '{"access": "user"}', "access must be organization or owner."),
        (PIPELINE, '{"id": "nope"}', "id must be the uuid of a MotherDuck dive."),
        (
            PIPELINE.replace("export default function", "function"),
            "{}",
            "Its index.tsx has no default export",
        ),
        (PIPELINE.replace("<main>", "<main"), "{}", "Its index.tsx can't be parsed on line 11."),
        (
            PIPELINE.replace("export const REQUIRED_DATABASES", "const REQUIRED_DATABASES"),
            "{}",
            "Its index.tsx doesn't export REQUIRED_DATABASES",
        ),
        (
            PIPELINE.replace("];\n\nconst", "] as const;\n\nconst"),
            "{}",
            "REQUIRED_DATABASES must be an array literal",
        ),
        (
            PIPELINE.replace(f"path: '{SHARE}'", f"path: `{SHARE}`"),
            "{}",
            "REQUIRED_DATABASES[0] needs type, path and alias, each written as a quoted string.",
        ),
        (PIPELINE.replace("type: 'share'", "type: 'table'"), "{}", "REQUIRED_DATABASES[0] has type table"),
        (
            PIPELINE.replace(f"'{SHARE}'", "'md:analytics'"),
            "{}",
            "REQUIRED_DATABASES[0]'s share path md:analytics must look like md:_share/<share_name>/<share_id>.",
        ),
        (
            PIPELINE.replace("];\n", "  { type: 'database', path: 'md:x', alias: 'analytics' },\n];\n"),
            "{}",
            "REQUIRED_DATABASES uses the alias analytics twice.",
        ),
        (
            PIPELINE.replace('"analytics"."main"', '"crm"."main"'),
            "{}",
            "Line 10 queries crm.main.opportunities, but REQUIRED_DATABASES has no alias crm.",
        ),
    ],
)
def test_a_dive_that_cant_be_read_is_a_problem(tmp_path, source, meta, problem):
    directory = tmp_path / "dives" / "pipeline"
    directory.mkdir(parents=True)
    (directory / "index.tsx").write_text(source)
    (directory / "dive.metadata.json").write_text(meta)
    found, problems = dives.scan(tmp_path, "dives")
    assert found == [] and len(problems) == 1
    assert problems[0].startswith("pipeline: ") and problem in problems[0], problems


def test_two_dives_cant_claim_one_id_and_a_database_is_noted(tmp_path):
    shared = str(uuid.uuid4())
    write_dive(tmp_path / "dives", "a", id=shared)
    write_dive(tmp_path / "dives", "b", id=shared)
    found, problems = dives.scan(tmp_path, "dives")
    assert problems == ["b: Its id is also a's; each dive needs its own."]

    own = PIPELINE.replace(f"type: 'share', path: '{SHARE}'", "type: 'database', path: 'md:analytics'")
    write_dive(tmp_path / "other", "own", own)
    write_dive(tmp_path / "other", "private", own, access="owner")
    found, problems = dives.scan(tmp_path, "other")
    assert problems == [] and [d.notes for d in found] == [
        [
            "It reads md:analytics as a database, which only the account publishing it can query. People who"
            " open it need a share of it instead."
        ],
        [],
    ]


def test_changes_compare_only_what_the_repository_states():
    dive = dives.Dive(
        path="p",
        title="Pipeline",
        content=PIPELINE,
        resources=[{"type": "share", "url": SHARE, "alias": "a"}],
    )
    current = {
        "content": PIPELINE.replace("\n", "\r\n"),
        "required_resources": [
            {"name": "analytics", "alias": "a", "url": SHARE, "id": "x", "resource_type": "share"}
        ],
        "title": "Pipeline",
        "description": "Set by hand",
        "status": "endorsed",
        "access": "owner",
    }
    assert dives.changes(dive, current) == {}
    dive.description, dive.status, dive.access, dive.resources = "New", "ready", "organization", []
    assert list(dives.changes(dive, current)) == ["resources", "description", "access", "status"]


# Publishing


def test_publish_creates_then_reports_the_same_commit_unchanged(worker, sql, keys, repo):
    account = FakeAccount()
    worker.dive_api = account.open
    env_id = dives_env(sql, keys)
    commit(repo, "sales/pipeline", description="Open opportunities by stage.")
    commit(repo, "churn", title="Churn", access="owner", status="ready")

    first = publish(worker, sql, env_id)
    log = log_text(sql, first)
    assert run_row(sql, first)["status"] == "success", log
    sha = git(repo, "rev-parse", "HEAD")
    assert "Found 2 dives in dives/: churn, sales/pipeline" in log
    assert "Created sales/pipeline (version 1, draft, shared with the organization)" in log
    assert "Created churn (version 1, ready, shared with its owner only)" in log
    assert TOKEN not in log and account.tokens == [TOKEN]
    rows = {r["path"]: r for r in sql.execute("select * from dives where environment_id = %s", (env_id,))}
    pipeline = rows["sales/pipeline"]
    assert (pipeline["title"], pipeline["access"], pipeline["status"], pipeline["version"]) == (
        "Pipeline",
        "organization",
        "draft",
        1,
    )
    assert pipeline["published_sha"] == sha
    made = account.get(pipeline["dive_id"])
    assert made["description"] == "Open opportunities by stage." and made["content"] == PIPELINE
    assert made["required_resources"] == [{"type": "share", "url": SHARE, "alias": "analytics"}]
    # The organization's default was owner only, so the new dive was shared on its own.
    assert made["access"] == "organization"
    assert account.get(rows["churn"]["dive_id"])["status_applies_to_version"] == 1

    account.calls.clear()
    second = publish(worker, sql, env_id)
    log = log_text(sql, second)
    assert "sales/pipeline is up to date (version 1)" in log and "churn is up to date (version 1)" in log
    assert account.calls == [] and len(account.dives) == 2
    assert (
        sql.execute("select published_run_id from dives where path = 'churn'").fetchone()["published_run_id"]
        == first
    )

    # New source appends a version described by its commit, and a stated status moves to it.
    commit(
        repo,
        "churn",
        PIPELINE.replace("stages</main>", "stages!</main>"),
        title="Churn",
        access="owner",
        status="ready",
    )
    third = publish(worker, sql, env_id)
    sha = git(repo, "rev-parse", "HEAD")
    assert "Updated churn: content, status (version 2)" in log_text(sql, third)
    churn = account.get(rows["churn"]["dive_id"])
    assert churn["status_applies_to_version"] == 2
    assert (
        account.versions[str(rows["churn"]["dive_id"])][-1]["description"]
        == f"Published by Duckbuild from {sha[:12]}"
    )

    # A renamed folder is a new dive; the old one stays in MotherDuck until a person deletes it.
    git(repo, "mv", "dives/sales/pipeline", "dives/sales/funnel")
    git(repo, "commit", "-q", "-m", "rename")
    fourth = publish(worker, sql, env_id)
    log = log_text(sql, fourth)
    # Its title is still taken, by the dive the old folder published, so it isn't taken over.
    assert "Created sales/funnel (version 1, draft, shared with the organization)" in log
    assert "sales/pipeline is no longer in dives/. It stays in MotherDuck until someone deletes it" in log


def test_publish_adopts_by_id_and_takes_over_by_title(worker, sql, keys, repo):
    account = FakeAccount(new_access="organization")
    worker.dive_api = account.open
    env_id = dives_env(sql, keys, ref_kind="tag", ref_name="v3.1.0")
    # Pushed before with the CLI, by someone else: it's found by its id, whatever its title.
    pushed = account.create("Old pipeline", "", "old source", [], owner="analyst")
    # Pushed by hand as the service account: it's taken over by its title.
    by_hand = account.create("Churn", "Who left", PIPELINE, [{"url": SHARE, "alias": "analytics"}])
    commit(repo, "pipeline", id=pushed["id"], version=7)
    commit(repo, "churn", title="Churn")
    git(repo, "tag", "v3.1.0")
    sha = git(repo, "rev-parse", "HEAD")

    first = publish(worker, sql, env_id)
    log = log_text(sql, first)
    assert run_row(sql, first)["status"] == "success", log
    assert "Adopting pipeline: its id is Old pipeline in MotherDuck (version 1)." in log
    assert "Updated pipeline: content, resources, title (version 2)" in log
    assert "Taking over churn: dives_sa already has a dive called Churn in MotherDuck." in log
    assert "churn is up to date (version 1)" in log
    assert len(account.dives) == 2
    assert (
        account.versions[pushed["id"]][-1]["description"]
        == f"Published by Duckbuild from v3.1.0 ({sha[:12]})"
    )
    rows = {r["path"]: str(r["dive_id"]) for r in sql.execute("select * from dives")}
    assert rows == {"pipeline": pushed["id"], "churn": by_hand["id"]}

    second = publish(worker, sql, env_id)
    log = log_text(sql, second)
    assert "pipeline is up to date (version 2)" in log and "churn is up to date (version 1)" in log
    assert len(account.dives) == 2


def test_one_bad_dive_publishes_nothing(worker, sql, keys, repo):
    account = FakeAccount()
    worker.dive_api = account.open
    env_id = dives_env(sql, keys)
    commit(repo, "good")
    commit(repo, "bad", PIPELINE.replace("export default function", "function"))
    run_id = publish(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "failed"
    assert "Couldn't read bad: Its index.tsx has no default export" in log
    assert "Didn't publish anything: every dive in dives/ has to be right before any is." in log
    assert account.dives == {}


def test_a_dive_that_fails_doesnt_stop_the_rest(worker, sql, keys, repo):
    account = FakeAccount()
    account.refuse_status = "endorsed"
    worker.dive_api = account.open
    env_id = dives_env(sql, keys)
    commit(repo, "a", title="A", status="endorsed")
    commit(repo, "b", title="B")
    run_id = publish(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "failed"
    assert "Couldn't publish a: Only an organization admin can endorse a dive" in log
    assert "Created b (version 1, draft, shared with the organization)" in log


def test_another_environments_dive_isnt_adopted(worker, sql, keys, repo):
    account = FakeAccount()
    worker.dive_api = account.open
    first = dives_env(sql, keys)
    commit(repo, "pipeline")
    publish(worker, sql, first)
    taken = str(sql.execute("select dive_id from dives").fetchone()["dive_id"])
    # Another environment publishing as the same account.
    connection = sql.execute("select connection_id from environments where id = %s", (first,)).fetchone()
    second = dives_env(sql, keys, slug="dives-two", connection_id=connection["connection_id"])
    commit(repo, "copy", id=taken)
    run_id = publish(worker, sql, second)
    assert f"Its id is dive {taken}, which another environment publishing as" in log_text(sql, run_id)


def test_a_push_publishes_the_dives_environments_following_it(sql, keys):
    env_id = dives_env(sql, keys)
    project = sql.execute("select project_id from environments where id = %s", (env_id,)).fetchone()[
        "project_id"
    ]
    status, message = gitevents.push(sql, project, {"ref": "refs/heads/main", "after": "abc1234"})
    assert status == "done" and "Publishing the dives of 1 environment." in message
    status, message = gitevents.push(sql, project, {"ref": "refs/heads/main", "after": "def5678"})
    assert "(1 already waiting)" in message
    runs = sql.execute("select trigger, kind from runs where environment_id = %s", (env_id,)).fetchall()
    assert runs == [{"trigger": "git", "kind": "dives_publish"}]


def test_dive_api_writes_literals():
    class Conn:
        def __init__(self):
            self.sql: list[str] = []

        def execute(self, sql):
            self.sql.append(sql)
            return self

        description = (("version",),)

        def fetchall(self):
            return [(2,)]

    conn = Conn()
    api = dive_api.DiveAPI(conn)  # type: ignore[arg-type]
    assert api.update("d1", "it's", [{"url": SHARE, "alias": "a"}], "v") == 2
    assert conn.sql[0] == (
        "select version from MD_UPDATE_DIVE_CONTENT(id := 'd1'::UUID, content := 'it''s', description := 'v',"
        f" required_resources := [{{url: '{SHARE}', alias: 'a'}}]::STRUCT(url VARCHAR, alias VARCHAR)[])"
    )
    api.set_access("d1", "owner")
    assert conn.sql[-1] == "REVOKE READ ON DIVE 'd1' FROM ORGANIZATION"


# The UI


def test_a_dives_environment_from_the_form(admin, sql, worker, repo):
    browser, _ = admin
    data = {
        "kind": "dives",
        "name": "Dives",
        "slug": "dives",
        "ref_kind": "branch",
        "ref_name": "main",
        "connection_id": "1",
        "dives_dir": "/apps/dives/",
        "target_database": "ignored",
    }
    created = browser.post("/projects/main/environments", data=data, follow_redirects=False)
    assert created.status_code == 303, created.text
    assert created.headers["location"].endswith("/dives")
    env = env_row(sql, "dives")
    assert (env["kind"], env["dives_dir"], env["target_database"]) == ("dives", "apps/dives", None)
    bad = browser.post("/projects/main/environments", data={**data, "slug": "d2", "dives_dir": "../up"})
    assert bad.status_code == 422 and "A directory in the repository, such as dives." in bad.text

    page = browser.get("/dives")
    assert "Dives environment" in page.text and "<code>apps/dives/</code>" in page.text
    assert "Nothing published yet." in page.text and "/dives/publish" in page.text
    assert browser.get("/dives/settings/databases").status_code == 404
    assert 'name="dives_dir"' in browser.get("/dives/settings").text
    listed = browser.get("/environments").text
    assert "fa-chart-column" in listed and "Publishes <code>apps/dives/</code>" in listed

    from duckbuild import reconcile

    assert "dives" not in [e["slug"] for e in reconcile.load_environments(sql, env["project_id"])]

    published = browser.post("/dives/publish", follow_redirects=False)
    run_id = int(published.headers["location"].rsplit("/", 1)[1])
    assert sql.execute("select kind from runs where id = %s", (run_id,)).fetchone()["kind"] == "dives_publish"
    assert "Publish Dives" in browser.get("/dives").text


def test_a_dropped_dive_is_deleted_only_when_a_person_asks(admin, sql, worker, repo):
    browser, _ = admin
    account = FakeAccount(me="prod_sa")
    worker.dive_api = account.open
    browser.post(
        "/projects/main/environments",
        data={
            "kind": "dives",
            "name": "Dives",
            "slug": "dives",
            "ref_kind": "branch",
            "ref_name": "main",
            "connection_id": "1",
        },
    )
    env = env_row(sql, "dives")
    commit(repo, "pipeline")
    commit(repo, "churn", title="Churn")
    publish(worker, sql, env["id"])
    git(repo, "rm", "-rq", "dives/churn")
    git(repo, "commit", "-q", "-m", "remove")
    publish(worker, sql, env["id"])
    churn = sql.execute("select * from dives where path = 'churn'").fetchone()
    pipeline = sql.execute("select * from dives where path = 'pipeline'").fetchone()

    page = browser.get("/dives").text
    assert "Not in the Repository" in page and f"/dives/dives/{churn['id']}/delete" in page
    assert browser.post(f"/dives/dives/{pipeline['id']}/delete").status_code == 404

    asked = browser.post(f"/dives/dives/{churn['id']}/delete", follow_redirects=False)
    assert asked.status_code == 303
    assert worker.run_once()
    run_id = int(asked.headers["location"].rsplit("/", 1)[1])
    assert "Deleted churn (Churn) from MotherDuck, as" in log_text(sql, run_id)
    assert account.deleted == [str(churn["dive_id"])]
    assert sql.execute(
        "select 1 from audit_log where action = 'dives.delete' and target_id = 'churn'"
    ).fetchone()


# Checking a pull request's dives


def dives_branch(repo: Path, name: str, changes: dict[str, str | dict | None]) -> str:
    """A branch that writes a dive's source (a string), its metadata (a dict) or removes it (None)."""
    git(repo, "checkout", "-q", "-b", name, "main")
    for folder, change in changes.items():
        directory = repo / "dives" / folder
        if change is None:
            git(repo, "rm", "-rq", f"dives/{folder}")
        elif isinstance(change, dict):
            write_dive(repo / "dives", folder, **change)
        else:
            write_dive(repo / "dives", folder, change)
            assert directory.is_dir()
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", name)
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return sha


def test_compare_lists_what_publishing_would_change():
    def dive(path, title="Pipeline", content="x", **kw):
        return dives.Dive(path=path, title=title, content=content, **kw)

    published = [
        {"path": "same", "title": "Pipeline", "stated": dives.stated(dive("same")), "missing_since": None},
        {
            "path": "edited",
            "title": "Pipeline",
            "stated": dives.stated(dive("edited")),
            "missing_since": None,
        },
        {"path": "gone", "title": "Gone", "stated": dives.stated(dive("gone")), "missing_since": None},
        {"path": "back", "title": "Pipeline", "stated": dives.stated(dive("back")), "missing_since": "x"},
    ]
    found = [
        dive("same"),
        dive(
            "edited", content="y", status="ready", resources=[{"type": "share", "url": SHARE, "alias": "a"}]
        ),
        dive("back"),
        dive("new"),
    ]
    assert dives.compare(found, published)["changes"][0]["change"] == "unknown"
    report = dives.compare(found, published, {"new": {"change": "new"}})
    assert report["unchanged"] == 1
    assert [(c["path"], c["change"], c["fields"]) for c in report["changes"]] == [
        ("new", "new", []),
        ("edited", "changed", ["content", "resources", "status"]),
        ("back", "back", []),
        ("gone", "gone", []),
    ]


def test_a_pull_request_checks_its_dives_and_fails_naming_the_file(
    app,
    sql,
    keys,
    worker,
    hub,  # noqa: F811
    github_setup,  # noqa: F811
    repo,
):
    account = FakeAccount()
    worker.dive_api = account.open
    env_id = dives_env(sql, keys, name="Dives")
    commit(repo, "pipeline")
    commit(repo, "churn", title="Churn")
    publish(worker, sql, env_id)

    sha = dives_branch(
        repo,
        "edit-dives",
        {
            "pipeline": PIPELINE.replace("stages</main>", "stages today</main>"),
            "retention": {"title": "Retention"},
            "churn": None,
        },
    )
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    run = sql.execute("select * from runs where kind = 'dives_check'").fetchone()
    assert (run["environment_id"], run["pr_number"], run["pr_sha"]) == (env_id, 7, sha)
    [queued] = hub.to("/check-runs", "POST")
    assert queued["name"] == "Duckbuild: Dives" and queued["status"] == "queued"

    assert worker.run_once()
    log = log_text(sql, run["id"])
    assert run_row(sql, run["id"])["status"] == "success", log
    # It publishes nothing; it opens the token only to ask MotherDuck about retention, which has no record.
    assert len(account.dives) == 2 and account.tokens == [TOKEN, TOKEN]
    assert "retention: New" in log and "pipeline: Changes content" in log
    assert "churn: Leaves the repository; stays in MotherDuck until someone deletes it" in log
    [done] = [p for p in hub.to("/check-runs", "PATCH") if p.get("status") == "completed"]
    assert done["conclusion"] == "success" and done["output"]["title"] == "3 dives would change"
    assert "| Retention `retention` | New |" in done["output"]["summary"]
    [comment] = hub.to("/issues/7/comments", "POST")
    assert "#### Dives: Dives" in comment["body"] and "3 dives would change" in comment["body"]

    # Broken metadata or REQUIRED_DATABASES fails the check, naming the folder and file.
    broken = dives_branch(
        repo,
        "broken-dives",
        {
            "pipeline": PIPELINE.replace("alias: 'analytics'", "alias: 42"),
        },
    )
    deliver(app, pull_request("synchronize", broken))
    worker.process_webhooks()
    check = sql.execute("select * from runs where kind = 'dives_check' order by id desc").fetchone()
    assert worker.run_once()
    assert run_row(sql, check["id"])["status"] == "failed"
    [failed] = [p for p in hub.to("/check-runs", "PATCH") if p.get("conclusion") == "failure"]
    assert failed["output"]["title"] == "1 problem in dives"
    assert "pipeline: REQUIRED_DATABASES[0] needs type, path and alias" in failed["output"]["text"]

    bad_meta = dives_branch(repo, "bad-metadata", {"pipeline": {"status": "approved"}})
    deliver(app, pull_request("synchronize", bad_meta))
    worker.process_webhooks()
    assert worker.run_once()
    report = sql.execute(
        "select dives_report from runs where kind = 'dives_check' order by id desc"
    ).fetchone()
    assert report["dives_report"]["problems"] == [
        "pipeline: status must be draft, ready, endorsed or archived."
    ]


def test_a_forks_dives_are_checked_too(app, sql, keys, worker, hub, github_setup, repo):  # noqa: F811
    worker.dive_api = FakeAccount().open
    dives_env(sql, keys)
    sha = dives_branch(repo, "forked", {"pipeline": PIPELINE})
    deliver(app, pull_request("opened", sha, head_repo="stranger/analytics"))
    worker.process_webhooks()
    run = sql.execute("select * from runs where kind = 'dives_check'").fetchone()
    assert run is not None
    assert worker.run_once()
    assert run_row(sql, run["id"])["status"] == "success"
    assert "pipeline: New" in log_text(sql, run["id"])


def test_publishes_alert_when_they_start_failing_and_recover(worker, sql, keys, repo):
    account = FakeAccount()
    account.refuse_status = "endorsed"
    worker.dive_api = account.open
    env_id = dives_env(sql, keys)
    sql.execute(
        "insert into alert_recipients (environment_id, email) values (%s, 'ops@example.com')", (env_id,)
    )
    commit(repo, "pipeline", status="endorsed")
    assert run_row(sql, publish(worker, sql, env_id))["status"] == "failed"
    alert = sql.execute("select kind, subject, body from alerts").fetchone()
    assert alert["kind"] == "failure" and alert["subject"].endswith(
        "Failed: Publishing dives in Main › Dives"
    )
    assert "Couldn't publish pipeline: Only an organization admin can endorse a dive" in alert["body"]
    assert "Dives it couldn't publish keep the version they had." in alert["body"]
    account.refuse_status = None
    publish(worker, sql, env_id)
    assert sql.execute("select kind from alerts order by id desc").fetchone()["kind"] == "recovery"


# Sharing a database a dive reads

READS_DATABASE = PIPELINE.replace(
    f"{{ type: 'share', path: '{SHARE}', alias: 'analytics' }}",
    "{ type: 'database', path: 'md:analytics_prod', alias: 'analytics' }",
)


def test_an_admin_shares_a_database_a_dive_reads_in_one_step(app, admin, sql, worker, repo):
    from tests.test_environments import ENV
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    assert browser.post("/projects/main/environments", data=ENV).status_code in (200, 303)
    browser.post(
        "/projects/main/environments",
        data={
            "kind": "dives",
            "name": "Dives",
            "slug": "dives",
            "ref_kind": "branch",
            "ref_name": "main",
            "connection_id": "1",
        },
    )
    env = env_row(sql, "dives")
    account = FakeAccount(me="prod_sa", new_access="organization")
    worker.dive_api = account.open
    commit(repo, "pipeline", READS_DATABASE)
    run_id = publish(worker, sql, env["id"])
    row = sql.execute("select unshared from dives where path = 'pipeline'").fetchone()
    assert row["unshared"] == [
        {"url": "md:analytics_prod", "database": "analytics_prod", "alias": "analytics"}
    ]

    # The Dives tab and the run offer admins the share; operators only see that an admin can.
    for page in (browser.get("/dives").text, browser.get(f"/runs/{run_id}").text):
        assert "Databases to Share" in page and "Share analytics_prod" in page
    operator = make_viewer(app, browser, "operator")
    assert "An admin can share it." in operator.get("/dives").text
    action = "/main/dives/dives/share"
    assert operator.post(action, data={"database": "analytics_prod"}).status_code == 403
    assert browser.post(action, data={"database": "nowhere"}).status_code == 404

    shared = browser.post(
        action, data={"database": "analytics_prod", "back": f"/runs/{run_id}"}, follow_redirects=False
    )
    assert shared.status_code == 303 and shared.headers["location"] == f"/runs/{run_id}"
    share = sql.execute(
        "select s.*, e.slug from environment_shares s join environments e on e.id = s.environment_id"
    ).fetchone()
    assert (share["slug"], share["name"], share["database_name"], share["access"], share["visibility"]) == (
        "prod",
        "analytics_prod",
        "analytics_prod",
        "organization",
        "discoverable",
    )
    plan = sql.execute("select kind, share_id, status from reconcile_plans").fetchone()
    assert plan == {"kind": "share", "share_id": share["id"], "status": "requested"}
    assert "Sharing it as <code>analytics_prod</code>" in browser.get("/dives").text

    # Read, then only the share's create applied straight away, and its URL read from its owner.
    url = "md:_share/analytics_prod/0c0c0c0c-0000-4000-8000-000000000000"
    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod", "stray"],
        "shares": [],
    }
    ran: list[list[str]] = []
    worker.run_statements = lambda token, statements, work_dir: ran.append(statements)
    worker.share_url = lambda token, name, work_dir: url
    worker.process_reconcile()
    assert len(ran) == 1 and ran[0][0].startswith(
        'create share if not exists "analytics_prod" from "analytics_prod"'
    )
    plan = sql.execute("select status, operations from reconcile_plans").fetchone()
    assert plan["status"] == "applied"
    assert [o["action"] for o in plan["operations"] if o.get("selected")] == ["create_share"]
    assert sql.execute("select url from environment_shares").fetchone()["url"] == url

    page = browser.get("/dives").text
    assert f"{{ type: &#39;share&#39;, path: &#39;{url}&#39;, alias: &#39;analytics&#39; }}" in page
    assert "Share analytics_prod" not in page

    # A second dive reading it reuses the share, rather than making another.
    browser.post(action, data={"database": "analytics_prod"})
    assert sql.execute("select count(*) as n from environment_shares").fetchone()["n"] == 1
