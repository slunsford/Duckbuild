"""Webhook deliveries GitHub couldn't make, as while an update restarts the web app, are sent again."""

from datetime import UTC, datetime, timedelta

import pytest

from duckbuild import webhooks
from tests.test_ci import REPO, FakeGitHub, github_setup, pem  # noqa: F401  (fixtures)

NOW = datetime(2026, 12, 16, 9, 40, tzinfo=UTC)


def at(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


class DeliveriesHub(FakeGitHub):
    """GitHub listing the app's deliveries, two to a page, newest first."""

    def __init__(self, hook_url: str):
        super().__init__()
        self.hook_url = hook_url
        self.deliveries: list[dict] = []
        self.sent_again: list[int] = []
        self.payloads: dict[int, dict] = {}

    def made(self, id, guid, minutes_ago, status_code, event="push", action=None, ref="refs/heads/main"):
        self.payloads[id] = {"ref": ref, "repository": {"full_name": REPO}}
        self.deliveries.append(
            {
                "id": id,
                "guid": guid,
                "delivered_at": at(minutes_ago),
                "status_code": status_code,
                "status": "OK" if status_code == 202 else "Invalid HTTP Response: 502",
                "event": event,
                "action": action,
            }
        )

    def __call__(self, method, url, headers, body):
        path = url.removeprefix("https://api.github.com")
        self.calls.append((method, path, None))
        if path == "/app/hook/config":
            return 200, {"url": self.hook_url, "content_type": "json"}, {}
        if path.startswith("/app/hook/deliveries?"):
            newest_first = sorted(self.deliveries, key=lambda d: -d["id"])
            start = int(path.partition("cursor=")[2] or 0)
            page = newest_first[start : start + 2]
            more = start + 2 < len(newest_first)
            link = f'<https://api.github.com/app/hook/deliveries?per_page=100&cursor={start + 2}>; rel="next"'
            return 200, page, {"link": link} if more else {}
        if path.startswith("/app/hook/deliveries/") and method == "GET":
            return 200, {"request": {"payload": self.payloads[int(path.split("/")[-1])]}}, {}
        if path.endswith("/attempts"):
            self.sent_again.append(int(path.split("/")[-2]))
            return 202, {}, {}
        return 404, {"message": "Not Found"}, {}


@pytest.fixture
def hub(worker, github_setup):  # noqa: F811
    fake = DeliveriesHub(f"{worker.settings.base_url}/webhooks/github")
    worker.github_transport = fake
    return fake


def sweep(worker, sql, now=NOW):
    sql.execute("update instance set webhooks_swept_at = %s", (now - timedelta(minutes=5),))
    with worker.connect() as conn:
        app = worker.github_config(conn).app
        return webhooks.redeliver_missed(conn, app, worker.settings.rp_id, now)


def test_failed_deliveries_that_never_arrived_are_sent_again(worker, sql, hub):
    hub.made(1, "merge-283", 16, 502)  # Before the last sweep less its overlap: seen then.
    hub.made(2, "merge-284", 9, 0)
    hub.made(3, "merge-285", 8, 502)
    hub.made(4, "merge-285", 7, 202)  # Sent again by hand, and it arrived.
    hub.made(5, "stored", 6, 502)
    hub.made(6, "pr-opened", 5, 502, event="pull_request", action="opened")
    hub.made(7, "check-update", 5, 502, event="check_run", action="completed")
    hub.made(8, "rerun", 5, 502, event="check_suite", action="rerequested")
    hub.made(9, "ping", 4, 502, event="ping")
    hub.made(10, "installed", 4, 502, event="installation")
    hub.made(11, "just-now", 0.5, 502)  # May still be on its way.
    sql.execute(
        "insert into webhook_deliveries (delivery_id, event, signature, body) values ('stored', 'push', '', '{}')"
    )

    assert sweep(worker, sql) == 3
    assert hub.sent_again == [2, 6, 8]
    swept = sql.execute("select webhooks_swept_at from instance").fetchone()["webhooks_swept_at"]
    assert swept == NOW


def test_only_the_newest_missed_push_to_each_branch_is_sent_again(worker, sql, hub):
    hub.made(1, "merge-283", 9, 502)
    hub.made(2, "feature", 8, 502, ref="refs/heads/feature")
    hub.made(3, "merge-284", 7, 0)
    hub.made(4, "tag", 7, 502, ref="refs/tags/v1.2.0")
    hub.made(5, "staging", 6, 502, ref="refs/heads/staging")
    # A later push to staging arrived, and its run builds what the missed one moved too.
    sql.execute(
        "insert into webhook_deliveries (delivery_id, event, signature, body, received_at)"
        " values ('staging-later', 'push', '', %s, %s)",
        (
            f'{{"ref": "refs/heads/staging", "repository": {{"full_name": "{REPO}"}}}}'.encode(),
            NOW - timedelta(minutes=5),
        ),
    )
    assert sweep(worker, sql) == 3
    assert hub.sent_again == [2, 3, 4]


def test_a_delivery_is_tried_four_times_at_most(worker, sql, hub):
    hub.made(1, "push", 9, 502)
    hub.made(2, "push", 8, 502)
    hub.made(3, "push", 7, 502)
    assert sweep(worker, sql) == 1
    assert hub.sent_again == [1]
    hub.made(4, "push", 6, 502)
    hub.sent_again.clear()
    assert sweep(worker, sql) == 0
    assert hub.sent_again == []


def test_another_instance_receiving_the_apps_webhook_sends_nothing_again(worker, sql, hub):
    hub.hook_url = "https://dev.example.com/webhooks/github"
    hub.made(1, "push", 5, 502)
    assert sweep(worker, sql) == 0
    assert hub.sent_again == []
    assert not [c for c in hub.calls if "/app/hook/deliveries" in c[1]]


def test_the_worker_looks_every_few_minutes(worker, sql, hub):
    hub.made(1, "push", 5, 502)
    hub.deliveries[0]["delivered_at"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    sql.execute("update instance set webhooks_swept_at = now() - interval '5 minutes'")
    assert worker.redeliver_webhooks() == 0  # Not in the worker's first minute.
    worker.redeliver_at = 0
    assert worker.redeliver_webhooks() == 1
    assert worker.redeliver_webhooks() == 0  # Not again until the next look.
