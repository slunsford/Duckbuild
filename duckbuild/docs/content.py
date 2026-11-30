"""Hand-written content: Markdown and HTML from the repository, made safe to show to a signed-in admin.

Anyone who can push a branch writes this content, and a pull request's preview shows it in the browser of
whoever opens it. So every page and every description goes through one sanitizer, which keeps the markup
people write and drops anything that runs: scripts, event handlers, `javascript:` URLs, forms, frames and
embedded objects. The docs' content security policy is the second line.
"""

import posixpath
import re
from collections.abc import Callable
from html import unescape
from typing import Any
from urllib.parse import urlsplit

import nh3
import yaml
from markdown_it import MarkdownIt

# Everything nh3 allows by default, plus the structure long pages use.
TAGS = nh3.ALLOWED_TAGS | {
    "main",
    "section",
    "picture",
    "source",
    "tfoot",
    "dfn",
}
ATTRIBUTES: dict[str, set[str]] = {
    **{tag: set(attrs) for tag, attrs in nh3.ALLOWED_ATTRIBUTES.items()},
    "*": {"class", "id", "title", "lang", "dir", "style"},
    "a": {"href", "hreflang"},
    "img": {"src", "alt", "width", "height", "loading"},
    "source": {"srcset", "media", "type"},
    "details": {"open"},
    "time": {"datetime"},
    "ol": {"start", "reversed"},
    "th": {"colspan", "rowspan", "scope", "align"},
    "td": {"colspan", "rowspan", "align"},
}
# Layout and color properties; nothing that can position over the site's own controls.
STYLE_PROPERTIES = {
    "color",
    "background-color",
    "text-align",
    "vertical-align",
    "font-weight",
    "font-style",
    "text-decoration",
    "white-space",
    "width",
    "max-width",
    "min-width",
    "height",
    "margin",
    "margin-top",
    "margin-bottom",
    "margin-left",
    "margin-right",
    "padding",
    "padding-top",
    "padding-bottom",
    "padding-left",
    "padding-right",
    "border",
    "border-top",
    "border-bottom",
    "border-left",
    "border-right",
    "border-radius",
    "display",
    "gap",
    "grid-template-columns",
    "flex",
    "flex-wrap",
    "flex-direction",
    "align-items",
    "justify-content",
}
# Resource links (`model:orders`) resolve within the environment the page is read in.
RESOURCE_SCHEMES = {"model", "source", "seed", "snapshot", "metric", "macro"}
URL_SCHEMES = {"http", "https", "mailto", "tel", *RESOURCE_SCHEMES}
FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)

_markdown = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": False}).enable(
    ["table", "strikethrough"]
)

# Rewrites one href or src; returns the new value, or None to drop the attribute.
LinkRewriter = Callable[[str, str], str | None]


def sanitize(html: str, rewrite: LinkRewriter | None = None) -> str:
    def attribute_filter(tag: str, attr: str, value: str) -> str | None:
        if rewrite and attr in ("href", "src"):
            return rewrite(attr, value)
        return value

    return nh3.clean(
        html,
        tags=TAGS,
        clean_content_tags={"script", "style", "template", "noscript"},
        attributes=ATTRIBUTES,
        attribute_filter=attribute_filter,
        url_schemes=URL_SCHEMES,
        filter_style_properties=STYLE_PROPERTIES,
        link_rel=None,
    )


def markdown(text: str, rewrite: LinkRewriter | None = None) -> str:
    """Markdown, as in descriptions and .md pages, rendered and sanitized."""
    return sanitize(_markdown.render(text or ""), rewrite)


def front_matter(text: str) -> tuple[dict[str, Any], str]:
    """A page's leading `---` YAML block, and the rest. A block that isn't a mapping is kept as content."""
    match = FRONT_MATTER.match(text)
    if not match:
        return {}, text
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}, text
    if not isinstance(data, dict):
        return {}, text
    return data, text[match.end() :]


HEADING = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
TAG = re.compile(r"<[^>]+>")


def first_heading(html: str) -> str | None:
    match = HEADING.search(html)
    if not match:
        return None
    return unescape(TAG.sub("", match.group(1))).strip() or None


LEADING_H1 = re.compile(r"^\s*<h1[^>]*>.*?</h1>\s*", re.S | re.I)


def without_title(html: str, title: str) -> str:
    """The page without its opening <h1> when that's its title, which the page's header already shows."""
    match = LEADING_H1.match(html)
    if match and unescape(TAG.sub("", match.group(0))).strip() == title.strip():
        return html[match.end() :]
    return html


def plain(html_or_md: str, limit: int = 160) -> str:
    """A short plain-text summary, for search."""
    text = unescape(TAG.sub(" ", _markdown.render(html_or_md or "")))
    text = re.sub(r"\s+", " ", text).strip()
    # Tags become spaces so blocks don't run together, which leaves one before punctuation after a link or code.
    text = re.sub(r" ([.,;:!?)])", r"\1", text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def is_external(url: str) -> bool:
    parts = urlsplit(url)
    return bool(parts.scheme or parts.netloc) and parts.scheme not in RESOURCE_SCHEMES


def relative(from_dir: str, to_path: str) -> str:
    """A link from a page's directory (e.g. "model/orders/") to a path in the site (e.g. "source/raw.x/").

    Both are relative to the site's root, so the rendered site works wherever it's served from.
    """
    trailing = to_path.endswith("/") or to_path == ""
    rel = posixpath.relpath(to_path or ".", from_dir.rstrip("/") or ".")
    if rel == ".":
        return "./"
    return rel + ("/" if trailing and not rel.endswith("/") else "")
