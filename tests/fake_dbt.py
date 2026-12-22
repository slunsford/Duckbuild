"""Stands in for the dbt binary in tests.

Behaviour comes from fake_dbt.json in the project directory: exit code and
how long to sleep. It writes artifacts the way dbt does and echoes what it
was given, so tests can check the profile, environment and arguments.
"""

import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]

# The worker asks which DuckDB this binary bundles; a duckdb_version file beside it decides.
if args[:2] == ["show", "--inline"]:
    bundled = Path(sys.argv[0]).with_name("duckdb_version")
    print(json.dumps([{"v": "v" + (bundled.read_text().strip() if bundled.exists() else "1.5.6")}]))
    sys.exit(0)
project_dir = Path(args[args.index("--project-dir") + 1])
profiles_dir = Path(args[args.index("--profiles-dir") + 1])
behaviour = (
    json.loads((project_dir / "fake_dbt.json").read_text())
    if (project_dir / "fake_dbt.json").exists()
    else {}
)

print("fake dbt", " ".join(args), flush=True)
print("token:", os.environ.get("MOTHERDUCK_TOKEN", "<none>"), flush=True)
print("env keys:", ",".join(sorted(os.environ)), flush=True)
print("profile:", json.dumps((profiles_dir / "profiles.yml").read_text()), flush=True)

# It goes by the last command's results, and has nothing to go on without them.
if args[0] == "retry" and not (project_dir / "target" / "run_results.json").exists():
    sys.exit("no previous run")

exit_code = behaviour.get("exit", 0)
if behaviour.get("fail_on") == args[0]:
    exit_code = 1
status = "error" if exit_code else "success"

# The model finishes before anything else happens, as dbt logs it to its JSON log file.
if log_path := os.environ.get("DBT_LOG_PATH"):
    Path(log_path).mkdir(parents=True, exist_ok=True)
    with (Path(log_path) / "dbt.log").open("a") as log_file:
        for name in ("NodeStart", "LogStartLine", "NodeFinished"):
            event = {
                "data": {
                    "node_info": {
                        "unique_id": "model.analytics.orders",
                        "resource_type": "model",
                        "node_started_at": "2026-12-16T08:26:02.250000Z",
                        "node_finished_at": "2026-12-16T08:26:03.500000Z" if name == "NodeFinished" else "",
                    },
                    "run_result": {"status": status, "execution_time": 1.25},
                    "total": 2,
                },
                "info": {"name": name},
            }
            log_file.write(json.dumps(event) + "\n")

for _ in range(int(behaviour.get("sleep", 0) * 10)):
    time.sleep(0.1)

if behaviour.get("killed"):
    # As the kernel's out-of-memory killer would: no summary, no run_results.json.
    os.kill(os.getpid(), 9)

target = project_dir / "target"
(target / "metadata").mkdir(parents=True, exist_ok=True)
(target / "manifest.json").write_text(json.dumps(behaviour.get("manifest", {"nodes": {}})))
(target / "metadata" / "nodes.parquet").write_bytes(b"PAR1")
(target / "run_results.json").write_text(
    json.dumps(
        {
            "results": [
                {
                    "unique_id": "model.analytics.orders",
                    "status": status,
                    "execution_time": 1.5,
                    "message": "OK",
                    "relation_name": '"analytics_prod"."main"."orders"',
                    "adapter_response": {"rows_affected": 0},
                },
                {
                    "unique_id": "test.analytics.not_null_orders_id",
                    "status": "pass",
                    "execution_time": 0.2,
                    "timing": [
                        {
                            "name": "execute",
                            "started_at": "2026-12-16T08:26:03.600000Z",
                            "completed_at": "2026-12-16T08:26:03.800000Z",
                        }
                    ],
                },
            ]
        }
    )
)
sys.exit(exit_code)
