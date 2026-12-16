"""Export a project's settings as a file, and import one as a new project. See `portable`."""

import json

from fastapi import APIRouter, UploadFile
from fastapi.responses import Response
from psycopg import errors

from duckbuild import audit, checks
from duckbuild.web import portable
from duckbuild.web.context import Admin, NotFound
from duckbuild.web.routes_projects import github_instance

# Included before the projects router, so /admin/projects/import isn't taken for a project's slug.
router = APIRouter()


@router.get("/admin/projects/import")
def import_page(ctx: Admin) -> Response:
    return ctx.render("admin/project_import.html", values={}, problems=[])


@router.post("/admin/projects/import")
async def import_project(ctx: Admin, file: UploadFile | None = None) -> Response:
    form = await ctx.request.form()
    values = {k: str(form.get(k) or "").strip() for k in ("slug", "name")}
    try:
        if file is None or not file.filename:
            raise portable.NotImportable(["Choose an exported project file."])
        doc = portable.parse(await file.read(portable.MAX_BYTES + 1))
        plan = portable.plan_import(ctx.conn, doc, values["slug"], values["name"])
        assert ctx.user is not None
        result = portable.apply_import(ctx.conn, ctx.settings, ctx.user["id"], plan)
    except portable.NotImportable as e:
        return ctx.render("admin/project_import.html", values=values, problems=e.problems, status_code=422)
    except errors.UniqueViolation:
        problems = ["Another project took this slug while the file was being imported. Try again."]
        return ctx.render("admin/project_import.html", values=values, problems=problems, status_code=422)
    project = result["project"]
    return ctx.render(
        "admin/project_imported.html",
        project=project,
        plan=plan,
        environment_count=len(plan["environments"]),
        job_count=sum(len(e["jobs"]) for e in plan["environments"]),
        added=result["added"],
        warnings=result["warnings"],
        install=checks.repo_install(github_instance(ctx.conn), project["repo_url"]),
    )


@router.get("/admin/projects/{slug}/export")
def export_project(slug: str, ctx: Admin) -> Response:
    project = ctx.conn.execute("select id from projects where slug = %s", (slug,)).fetchone()
    if project is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "project.export", "project", slug)
    return Response(
        json.dumps(portable.export(ctx.conn, project["id"]), indent=2) + "\n",
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{slug}.duckbuild.json"'},
    )
