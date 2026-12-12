"""Writing the dbt profile for a run.

The profile names the target database and the attachments under their aliases.
It never contains the token: dbt receives that as an environment variable.
"""

from pathlib import Path
from typing import Any

import yaml

from duckbuild.worker.errors import RunError


def profile_name(project_dir: Path) -> str:
    path = project_dir / "dbt_project.yml"
    if not path.is_file():
        raise RunError(f"No dbt_project.yml in {project_dir.name or 'the repository root'}.")
    try:
        project = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise RunError(f"dbt_project.yml isn't valid YAML: {e}") from e
    name = project.get("profile")
    if not isinstance(name, str) or not name:
        raise RunError("dbt_project.yml doesn't name a profile.")
    return name


# How many models a run builds at once.
THREADS = 4


def output(path: str, schema: str | None, threads: int, attachments: list[dict[str, Any]]) -> dict[str, Any]:
    """One of a profile's outputs: where dbt builds, and what it attaches under which alias."""
    out: dict[str, Any] = {"type": "duckdb", "path": path, "threads": threads}
    if schema:
        out["schema"] = schema
    if attachments:
        out["attach"] = [
            {
                "path": a["source"],
                "alias": a["alias"],
                # A share can't be written to; one attached for reading raw data is a share too.
                **({"read_only": True} if a.get("read_only") or "_share/" in a["source"] else {}),
            }
            for a in attachments
        ]
    return out


def render(profile: str, env: dict[str, Any], attachments: list[dict[str, Any]]) -> str:
    built = output(f"md:{env['target_database']}", env.get("dbt_schema"), THREADS, attachments)
    return yaml.safe_dump(
        {profile: {"target": env["dbt_target"], "outputs": {env["dbt_target"]: built}}}, sort_keys=False
    )
