"""How Settings' and a docs site's column comes and goes as a person moves between pages (section-nav.css).

The column is out on those pages and not on the others, so arriving at one from a page without it, or leaving one for
such a page, animates. Which page someone came from is the Referer, which a browser sends within the same site. A
reload sends the Referer of the first visit again, so nav.js also keeps the page last shown in a cookie: a page that
was already the last one shown is a reload (or a back and forth), and nothing moves.

A column that's folded away has no width (the html element's section-folded class), so only the rest moves.
"""

from urllib.parse import unquote, urlsplit

from starlette.requests import Request

PAGE_COOKIE = "duckbuild_page"


def _has_column(path: str, user: dict | None) -> bool:
    return path.startswith("/docs/") or (path.startswith("/admin") and bool(user) and user["role"] == "admin")


def section_motion(request: Request, section_nav: str | None, user: dict | None) -> str | None:
    """The class that animates the column on this page: section-opening (from the rail), section-from-expanded (from
    the expanded sidebar), section-closing (leaving it), or None."""
    if user is None or request.headers.get("hx-request"):
        return None
    came = urlsplit(request.headers.get("referer", ""))
    if came.netloc != request.headers.get("host"):
        return None
    if unquote(request.cookies.get(PAGE_COOKIE, "")) == request.url.path:
        return None
    came_from_column = _has_column(unquote(came.path), user)
    if section_nav and not came_from_column:
        return "section-opening" if request.cookies.get("duckbuild_rail") == "1" else "section-from-expanded"
    if not section_nav and came_from_column:
        return "section-closing"
    return None
