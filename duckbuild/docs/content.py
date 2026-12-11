"""Hand-written content: Markdown and HTML from the repository, made safe to show to a signed-in admin.

Anyone who can push a branch writes this content, and a pull request's preview shows it in the browser of
whoever opens it. So every page and every description goes through one sanitizer, which keeps the markup
people write and drops anything that runs: scripts, event handlers, `javascript:` URLs, forms, frames and
embedded objects. The docs' content security policy is the second line.
"""

import posixpath
import re
from collections.abc import Callable
from html import escape, unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import nh3
import yaml
from markdown_it import MarkdownIt
from markdown_it.rules_core import StateCore
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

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
RESOURCE_KINDS = ("model", "seed", "snapshot", "source", "metric", "macro")
# A wikilink that doesn't name its kind (`[[orders]]`) is a `wiki:` link: the first kind above with that name.
RESOURCE_SCHEMES = {*RESOURCE_KINDS, "wiki"}
URL_SCHEMES = {"http", "https", "mailto", "tel", *RESOURCE_SCHEMES}
FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)

# GitHub's alerts: a blockquote opening with `[!NOTE]` and the like is a callout, titled by its kind.
ALERTS = {"note": "Note", "tip": "Tip", "important": "Important", "warning": "Warning", "caution": "Caution"}
ALERT = re.compile(r"\A\[!(" + "|".join(ALERTS) + r")\][ \t]*(?:\n|\Z)", re.I)


def _alerts(state: StateCore) -> None:
    tokens = state.tokens
    i = 0
    while i < len(tokens) - 2:
        quote, opening, inline = tokens[i], tokens[i + 1], tokens[i + 2]
        match = (
            quote.type == "blockquote_open"
            and opening.type == "paragraph_open"
            and ALERT.match(inline.content)
        )
        if match:
            kind = match.group(1).lower()
            quote.attrSet("class", f"callout {kind}")
            inline.content = inline.content[match.end() :]
            title = Token("html_block", "", 0, content=f'<p class="callout-title">{ALERTS[kind]}</p>\n')
            if inline.content.strip():
                tokens.insert(i + 1, title)
            else:
                tokens[i + 1 : i + 4] = [title]  # The marker was the paragraph's only line.
        i += 1


def _figures(state: StateCore) -> None:
    """An image alone in its paragraph is a figure, captioned by its title if it has one."""
    tokens = state.tokens
    for i, token in enumerate(tokens):
        if token.type != "paragraph_open" or token.hidden:
            continue
        children = tokens[i + 1].children or []
        images = [c for c in children if c.type == "image"]
        if len(images) != 1 or any(c.type not in ("image", "link_open", "link_close") for c in children):
            continue
        token.tag = tokens[i + 2].tag = "figure"
        title = images[0].attrGet("title")
        if title:
            caption = Token("html_inline", "", 0, content=f"<figcaption>{escape(str(title))}</figcaption>")
            children.append(caption)


WIKILINK = re.compile(
    r"\[\[(?:(?P<kind>"
    + "|".join(RESOURCE_KINDS)
    + r"):)?(?P<name>[^\W\d][\w.]*)(?:\|(?P<text>[^\[\]\n]+))?\]\]"
)


def _wikilinks(state: StateInline, silent: bool) -> bool:
    """`[[orders]]`, `[[metric:revenue]]` or `[[orders|the orders model]]`: a link to a generated page."""
    match = WIKILINK.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        kind, name, text = match.group("kind", "name", "text")
        state.push("link_open", "a", 1).attrSet("href", state.md.normalizeLink(f"{kind or 'wiki'}:{name}"))
        state.push("text", "", 0).content = (text or name).strip()
        state.push("link_close", "a", -1)
    state.pos = match.end()
    return True


_markdown = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": False}).enable(
    ["table", "strikethrough"]
)
_markdown.core.ruler.after("block", "alerts", _alerts)
_markdown.core.ruler.after("inline", "figures", _figures)
# After ordinary links, so `[[1]](#note)` stays one.
_markdown.inline.ruler.after("link", "wikilinks", _wikilinks)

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


GUIDE = Path(__file__).with_name("pages_guide.md")


def pages_guide() -> str:
    """How to write pages, as Markdown: for people at /writing-pages, and for agents through the API."""
    return GUIDE.read_text()


HEADINGS = re.compile(r"<h([1-6])((?:\s[^>]*)?)>(.*?)</h\1>", re.S | re.I)
ID = re.compile(r"""\sid=["']([^"']*)["']""")
# The app's own element ids, which a heading's mustn't take.
RESERVED_IDS = {"sidebar", "palette", "palette-results", "main", "content", "docs-contents-title"}


def slug(text: str) -> str:
    """A heading's anchor, as GitHub makes it, so a link to `#a-heading` works there and here."""
    text = unescape(TAG.sub("", text)).strip().lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def anchor_headings(html: str) -> tuple[str, list[dict[str, str]]]:
    """The page with an id on every heading that has none, and its second-level headings, for its contents."""
    used = RESERVED_IDS | set(ID.findall(html))
    contents: list[dict[str, str]] = []

    def anchor(match: re.Match[str]) -> str:
        level, attrs, inner = match.groups()
        found = ID.search(attrs)
        if found:
            anchor_id = found.group(1)
        else:
            base = slug(inner)
            if not base:
                return match.group(0)
            anchor_id, n = base, 0
            while anchor_id in used:
                n += 1
                anchor_id = f"{base}-{n}"
            used.add(anchor_id)
            attrs = f'{attrs} id="{anchor_id}"'
        if level == "2":
            contents.append({"id": anchor_id, "title": unescape(TAG.sub("", inner)).strip()})
        return f"<h{level}{attrs}>{inner}</h{level}>"

    return HEADINGS.sub(anchor, html), contents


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
    """A link from a page's directory (e.g. "models/orders/") to a path in the site (e.g. "sources/raw.x/").

    Both are relative to the site's root, so the rendered site works wherever it's served from.
    """
    trailing = to_path.endswith("/") or to_path == ""
    rel = posixpath.relpath(to_path or ".", from_dir.rstrip("/") or ".")
    if rel == ".":
        return "./"
    return rel + ("/" if trailing and not rel.endswith("/") else "")
