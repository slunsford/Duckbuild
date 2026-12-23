"""The JSON API, under /api/v1, for apps and scripts: resources at paths, e.g. GET /api/v1/projects/analytics/runs.

Each route runs one of the tools the MCP server offers, so the two can't drift apart; only how a call is named
differs. Reads are GET, with their filters in the query string; changes are POST, PATCH or DELETE, with a JSON
body. What a path names (a project, a job, a run) comes from the path, never the body. GET /api/v1 lists the routes
this token may call, with their input and output schemas.

Every call takes an API token as `Authorization: Bearer <token>`, never a session cookie, so a page on another site
can't make a signed-in browser call it. Errors are {"error": {"kind", "message"}} with a fitting status.
"""

import re
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from duckbuild import branding, tokens
from duckbuild.api import registry
from duckbuild.api import tools as _tools  # noqa: F401  (registers the tools)

router = APIRouter(prefix="/api/v1")

VERSION = "v1"
PREFIX = "/api/v1"
PARAM = re.compile(r"\{(\w+)\}")


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    tool: str

    @property
    def params(self) -> list[str]:
        """The arguments the path names, e.g. project and run in /projects/{project}/runs/{run}."""
        return PARAM.findall(self.path)

    @property
    def pattern(self) -> re.Pattern[str]:
        return re.compile("^" + PARAM.sub(r"(?P<\1>[^/]+)", self.path) + "$")

    @property
    def in_query(self) -> bool:
        return self.method == "GET"


ROUTES = (
    Route("GET", "/projects", "list_projects"),
    Route("GET", "/guides/pages", "get_pages_guide"),
    Route("GET", "/guides/flights", "get_flights_guide"),
    Route("GET", "/guides/guides", "get_guides_guide"),
    Route("GET", "/guides/dives", "get_dives_guide"),
    Route("GET", "/projects/{project}/environments", "list_environments"),
    Route("GET", "/projects/{project}/environments/{environment}", "get_environment"),
    Route("GET", "/projects/{project}/development-guide", "get_development_guide"),
    Route("GET", "/projects/{project}/local-development", "get_local_development"),
    Route("GET", "/projects/{project}/local-development/profile", "get_local_profile"),
    Route("GET", "/connections", "list_connections"),
    Route("GET", "/projects/{project}/jobs", "list_jobs"),
    Route("GET", "/jobs/{job_id}", "get_job"),
    Route("GET", "/projects/{project}/docs", "list_docs"),
    Route("GET", "/projects/{project}/docs/page", "get_docs_page"),
    Route("GET", "/projects/{project}/runs", "list_runs"),
    Route("GET", "/projects/{project}/runs/{run}", "get_run"),
    Route("GET", "/projects/{project}/runs/{run}/log", "get_run_log"),
    Route("GET", "/projects/{project}/runs/{run}/results", "get_run_results"),
    Route("GET", "/projects/{project}/runs/{run}/artifacts", "get_run_artifacts"),
    Route("GET", "/projects/{project}/runs/{run}/diff", "get_data_diff"),
    Route("GET", "/projects/{project}/runs/{run}/diff/rows", "query_data_diff"),
    Route("GET", "/projects/{project}/pull-requests/{pull_request}/ci", "get_ci_report"),
    Route("POST", "/jobs/{job_id}/runs", "run_job"),
    Route("POST", "/projects/{project}/environments/{environment}/runs", "run_command"),
    Route("POST", "/projects/{project}/runs/{run}/cancel", "cancel_run"),
    Route("POST", "/projects/{project}/runs/{run}/rerun", "rerun_run"),
    Route("POST", "/projects/{project}/runs/{run}/diff/save", "save_data_diff"),
    Route("POST", "/jobs/{job_id}/pause", "pause_job"),
    Route("POST", "/jobs/{job_id}/resume", "resume_job"),
    Route("POST", "/jobs/{job_id}/schedules/pause", "pause_schedules"),
    Route("POST", "/jobs/{job_id}/schedules/resume", "resume_schedules"),
    Route("POST", "/schedules/{schedule_id}/pause", "pause_schedule"),
    Route("POST", "/schedules/{schedule_id}/resume", "resume_schedule"),
    Route("POST", "/projects/{project}/environments/{environment}/jobs", "create_job"),
    Route("PATCH", "/jobs/{job_id}", "update_job"),
    Route("DELETE", "/jobs/{job_id}", "delete_job"),
    Route("PATCH", "/projects/{project}/environments/{environment}", "update_environment"),
    Route("PATCH", "/projects/{project}/local-development", "update_local_development"),
    Route("POST", "/projects", "import_project"),
    Route("DELETE", "/projects/{project}", "delete_project"),
    Route("POST", "/projects/{project}/environments/{environment}/moves", "move_to_environment"),
    Route("DELETE", "/projects/{project}/environments/{environment}", "delete_environment"),
    Route("DELETE", "/connections/{connection}", "delete_connection"),
    Route("GET", "/version", "get_version"),
    Route("GET", "/updates", "get_updates"),
    Route("POST", "/updates/install", "install_update"),
    Route("GET", "/projects/{project}/environments/{environment}/flights", "list_flights"),
    Route("GET", "/projects/{project}/environments/{environment}/flights/{flight}/runs", "list_flight_runs"),
    Route("GET", "/flight-runs/{flight_run_id}", "get_flight_run"),
    Route("POST", "/projects/{project}/environments/{environment}/deploys", "deploy_flights"),
    Route("POST", "/projects/{project}/environments/{environment}/deploy-previews", "preview_flights_deploy"),
    Route("POST", "/projects/{project}/environments/{environment}/flights/{flight}/runs", "run_flight"),
    Route("POST", "/flight-runs/{flight_run_id}/cancel", "cancel_flight_run"),
    Route(
        "PUT",
        "/projects/{project}/environments/{environment}/flights/{flight}/schedule",
        "set_flight_schedule",
    ),
    Route(
        "PUT",
        "/projects/{project}/environments/{environment}/flights/{flight}/cadence",
        "set_flight_cadence",
    ),
    Route(
        "POST",
        "/projects/{project}/environments/{environment}/flights/{flight}/schedule/pause",
        "pause_flight_schedule",
    ),
    Route(
        "POST",
        "/projects/{project}/environments/{environment}/flights/{flight}/schedule/resume",
        "resume_flight_schedule",
    ),
    Route(
        "DELETE",
        "/projects/{project}/environments/{environment}/flights/{flight}/schedule",
        "delete_flight_schedule",
    ),
    Route("GET", "/projects/{project}/environments/{environment}/guides", "list_guides"),
    Route("POST", "/projects/{project}/environments/{environment}/publishes", "publish_guides"),
    Route("GET", "/projects/{project}/environments/{environment}/dives", "list_dives"),
    Route("POST", "/projects/{project}/environments/{environment}/dive-publishes", "publish_dives"),
    Route("POST", "/projects/{project}/environments/{environment}/docs-refreshes", "refresh_docs"),
    Route("GET", "/projects/{project}/metrics", "list_metrics"),
    Route("POST", "/projects/{project}/metrics/dimensions", "get_dimensions"),
    Route("POST", "/projects/{project}/metrics/entities", "get_entities"),
    Route("POST", "/projects/{project}/metrics/query", "query_metrics"),
    Route("POST", "/projects/{project}/metrics/sql", "get_metrics_compiled_sql"),
    Route("GET", "/projects/{project}/dimensions/{dimension}/values", "get_dimension_values"),
    Route("GET", "/projects/{project}/saved-queries", "list_saved_queries"),
    Route("POST", "/projects/{project}/saved-queries/{name}/query", "query_saved_query"),
)
BY_TOOL = {r.tool: r for r in ROUTES}
assert set(BY_TOOL) == set(registry.REGISTRY), "every tool has a route, and every route a tool"
# Reads are safe to repeat and to send as GET; everything else changes something. The exception is a read that
# takes lists or objects, such as a metric query, which goes in a POST body since a query string can't hold one.
POSTED_READS = frozenset(
    {"get_dimensions", "get_entities", "query_metrics", "get_metrics_compiled_sql", "query_saved_query"}
)
assert all(
    (r.method == "GET") == registry.REGISTRY[r.tool].read_only or r.tool in POSTED_READS for r in ROUTES
)


def error(status: int, kind: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"kind": kind, "message": message}}, status_code=status, headers=headers)


def unauthorized(message: str, challenge: str = "") -> JSONResponse:
    """A 401 with its Bearer challenge, to which the MCP server adds where to find how to sign in by OAuth."""
    return error(401, "unauthorized", message, {"WWW-Authenticate": f'Bearer realm="duckbuild"{challenge}'})


def identify(request: Request) -> tokens.Identity:
    with request.app.state.pool.connection() as conn:
        return tokens.authenticate(conn, request.headers.get("authorization"))


def app_name(request: Request) -> str:
    with request.app.state.pool.connection() as conn:
        return branding.instance_name(conn)


def typed(tool: registry.Tool, name: str, raw: str) -> Any:
    """A path or query value as the type the tool's argument takes. Raises ToolError if it isn't one."""
    kind = (tool.properties.get(name) or {}).get("type")
    kinds = kind if isinstance(kind, list) else [kind]
    if "integer" in kinds:
        if not re.fullmatch(r"-?\d+", raw):
            raise registry.ToolError("invalid", f"{name} should be a whole number.")
        return int(raw)
    if "boolean" in kinds:
        if raw not in ("true", "false"):
            raise registry.ToolError("invalid", f"{name} should be true or false.")
        return raw == "true"
    if "array" in kinds and (tool.properties[name].get("items") or {}).get("type") == "string":
        # A list of names, such as fields=name,label.
        return [v.strip() for v in raw.split(",") if v.strip()]
    if "array" in kinds or "object" in kinds:
        raise registry.ToolError("invalid", f"{name} goes in a JSON body, not the query string.")
    return raw


def match(method: str, path: str) -> tuple[Route | None, dict[str, str], list[str]]:
    """The route for a method and path, its path values, and the methods the path allows if not this one."""
    allowed = []
    for route in ROUTES:
        found = route.pattern.match(path)
        if found is None:
            continue
        if route.method == method:
            return route, found.groupdict(), []
        allowed.append(route.method)
    return None, {}, allowed


def describe(route: Route) -> dict[str, Any]:
    t = registry.REGISTRY[route.tool]
    return {"method": route.method, "path": PREFIX + route.path, **t.describe()}


@router.get("")
async def list_routes(request: Request) -> JSONResponse:
    try:
        identity = await run_in_threadpool(identify, request)
    except tokens.TokenError as e:
        return unauthorized(str(e))
    allowed = {t.name for t in registry.available(identity)}
    name = await run_in_threadpool(app_name, request)
    return JSONResponse(
        {
            "version": VERSION,
            "token": {
                "label": identity.label,
                "owner": identity.user["email"] or identity.user["display_name"],
                "scopes": identity.scopes,
            },
            "routes": [branding.named(describe(r), name) for r in ROUTES if r.tool in allowed],
        }
    )


@router.api_route("/{path:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE"])
async def dispatch(path: str, request: Request) -> JSONResponse:
    route, values, allowed = match(request.method, "/" + path.rstrip("/"))
    if route is None:
        if allowed:
            return error(
                405,
                "method",
                f"Use {' or '.join(sorted(set(allowed)))} here.",
                {"Allow": ", ".join(sorted(set(allowed)))},
            )
        return error(404, "not_found", f"There's no {PREFIX}/{path}. GET {PREFIX} lists the routes.")
    try:
        identity = await run_in_threadpool(identify, request)
    except tokens.TokenError as e:
        return unauthorized(str(e))
    t = registry.REGISTRY[route.tool]
    try:
        args: dict[str, Any] = {name: typed(t, name, value) for name, value in values.items()}
        if route.in_query:
            for name in request.query_params:
                if name in args:
                    raise registry.ToolError("invalid", f"{name} is already in the path.")
                given = request.query_params.getlist(name)
                found = [typed(t, name, value) for value in given]
                # A list can be given as name=a,b or as name=a&name=b.
                args[name] = [v for part in found for v in part] if isinstance(found[0], list) else found[-1]
        else:
            body = await request.body()
            try:
                given: Any = await request.json() if body.strip() else {}
            except ValueError:
                return error(400, "invalid", "The body should be a JSON object.")
            if not isinstance(given, dict):
                return error(400, "invalid", "The body should be a JSON object.")
            clash = sorted(set(given) & set(args))
            if clash:
                raise registry.ToolError("invalid", f"{', '.join(clash)} come from the path, not the body.")
            args |= given
        result = await run_in_threadpool(
            registry.run, request.app.state.pool, request.app.state.settings, identity, route.tool, args
        )
    except registry.ToolError as e:
        headers = {"Retry-After": str(e.retry_after)} if e.retry_after else None
        return error(e.status, e.kind, e.message, headers)
    return JSONResponse(result)
