"""Guides in a repository, and how they compare with what's published in MotherDuck.

A guides environment publishes every Markdown file under its guides directory as a MotherDuck guide: the Markdown
documents agents read to answer an organization's data questions correctly. A file's folder is its topic
(revenue/nrr.md is in revenue), and optional front matter sets its title, description, access and references.
The repository decides what it states. A field the front matter leaves out keeps whatever MotherDuck has, so it
can still be changed there; a new guide is shared with the organization unless it says otherwise.

Every guide is checked before any is published, so a mistake in one file publishes nothing.
"""

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SUFFIX = ".md"
# Far more than a guide should hold: one that's longer is better split.
MAX_CONTENT = 256 * 1024
ACCESS = ("organization", "user")
DEFAULT_ACCESS = "organization"
# A topic is the file's folder: lowercase kebab-case names, nested with /.
TOPIC_PART = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
HEADING = re.compile(r"^#[ \t]+(.+?)[ \t#]*$", re.M)
KNOWN = {"title", "description", "access", "references"}
# What a reference can name, as MotherDuck's guide functions take it.
REFERENCE_TYPES = ("catalog", "dive", "flight", "guide")
REFERENCE_FIELDS = ("type", "url", "schema", "table", "column", "view", "macro", "uuid", "description")
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# A README at the top of the directory says what the directory is for; it isn't a guide.
SKIPPED = ("README.md",)


@dataclass
class Guide:
    """One guide as the repository describes it. None means the repository doesn't say."""

    path: str
    title: str
    topic: str | None
    content: str
    description: str | None = None
    access: str | None = None
    references: list[dict[str, str]] | None = None
    notes: list[str] = field(default_factory=list)


def scan(checkout: Path, guides_dir: str) -> tuple[list[Guide], list[str]]:
    """The guides under `guides_dir`, and a problem for each file that couldn't be read as one.

    Paths are relative to the guides directory. Hidden files and folders, and symbolic links, are skipped, so a
    repository can't publish a file from outside it.
    """
    base = checkout.resolve()
    root = (checkout / guides_dir).resolve()
    if not root.is_relative_to(base):
        return [], [f"The guides directory {guides_dir} must be inside the repository."]
    if not root.is_dir():
        return [], []
    found: list[Guide] = []
    problems: list[str] = []
    for file in sorted(_files(root)):
        path = file.relative_to(root).as_posix()
        if path in SKIPPED:
            continue
        try:
            found.append(read(file, path))
        except ValueError as e:
            problems.append(f"{path}: {e}")
    return found, problems


def _files(directory: Path):
    for entry in directory.iterdir():
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        if entry.is_dir():
            yield from _files(entry)
        elif entry.is_file() and entry.name.endswith(SUFFIX):
            yield entry


def topic_of(path: str) -> str | None:
    folder = path.rpartition("/")[0]
    return folder or None


def read(file: Path, path: str) -> Guide:
    data = file.read_bytes()
    if len(data) > MAX_CONTENT:
        raise ValueError(f"It's {len(data) // 1024} KB; a guide can be up to {MAX_CONTENT // 1024} KB.")
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise ValueError("It isn't UTF-8 text.") from None
    meta, body = front_matter(text)
    content = body.strip("\n")
    if not content.strip():
        raise ValueError("It has nothing in it besides its front matter.")
    topic = topic_of(path)
    if topic is not None:
        bad = [p for p in topic.split("/") if not TOPIC_PART.match(p)]
        if bad:
            raise ValueError(
                f"Its folder is its topic, so {bad[0]} must be lowercase letters, digits and -, such as revenue-billing."
            )
    title = meta.get("title")
    if title is None:
        heading = HEADING.search(content)
        title = (
            heading.group(1) if heading else Path(path).stem.replace("-", " ").replace("_", " ").capitalize()
        )
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be text.")
    guide = Guide(path=path, title=title.strip()[:200], topic=topic, content=content + "\n")
    if "description" in meta:
        description = meta["description"]
        if description is not None and not isinstance(description, str):
            raise ValueError("description must be one line of text.")
        guide.description = " ".join((description or "").split())
    if "access" in meta:
        if meta["access"] not in ACCESS:
            raise ValueError("access must be organization or user.")
        guide.access = meta["access"]
    if "references" in meta:
        guide.references = references(meta["references"])
    unknown = sorted(str(k) for k in meta.keys() - KNOWN)
    if unknown:
        guide.notes.append(f"Ignored {', '.join(unknown)} in its front matter.")
    return guide


def front_matter(text: str) -> tuple[dict[str, Any], str]:
    """The leading `---` YAML block and the rest. Unlike a docs page's, a block that can't be read is an error:
    publishing it as the guide's text would hand agents a broken guide."""
    match = FRONT_MATTER.match(text)
    if not match:
        return {}, text
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError as e:
        raise ValueError(f"Its front matter isn't valid YAML ({str(e).splitlines()[0]}).") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Its front matter must be a mapping, such as title: Net revenue retention.")
    return data, text[match.end() :]


def references(value: Any) -> list[dict[str, str]]:
    """The objects a guide is about, checked against what MotherDuck takes. Each is a mapping with a type:
    catalog (a url such as md:analytics_prod, with an optional schema, table or view, column or macro), or a
    dive, flight or guide by its uuid."""
    if not isinstance(value, list):
        raise ValueError("references must be a list.")
    out: list[dict[str, str]] = []
    for n, ref in enumerate(value, start=1):
        where = f"Reference {n}"
        if not isinstance(ref, dict):
            raise ValueError(f"{where} must be a mapping with a type, such as type: catalog.")
        unknown = sorted(str(k) for k in ref.keys() - set(REFERENCE_FIELDS))
        if unknown:
            raise ValueError(f"{where} has {', '.join(unknown)}, which a reference can't have.")
        if not all(isinstance(v, str) and v.strip() for v in ref.values()):
            raise ValueError(f"{where}'s values must be text.")
        ref = {k: ref[k].strip() for k in REFERENCE_FIELDS if k in ref}
        kind = ref.get("type")
        if kind not in REFERENCE_TYPES:
            raise ValueError(f"{where}'s type must be catalog, dive, flight or guide.")
        if kind == "catalog":
            if not ref.get("url", "").startswith("md:"):
                raise ValueError(
                    f"{where} needs a url such as md:analytics_prod or a share's md:_share/… url."
                )
            if "uuid" in ref:
                raise ValueError(f"{where} is in the catalog, so it's named by its url, not a uuid.")
            if sum(k in ref for k in ("table", "view", "macro")) > 1:
                raise ValueError(f"{where} can name one of a table, a view or a macro.")
            if any(k in ref for k in ("table", "view", "macro")) and "schema" not in ref:
                raise ValueError(f"{where} needs the schema its table, view or macro is in.")
            if "column" in ref and "table" not in ref:
                raise ValueError(f"{where} needs the table its column is in.")
        else:
            if not UUID.match(ref.get("uuid", "")):
                raise ValueError(f"{where} needs the uuid of the {kind} it names.")
            extra = sorted(k for k in ref if k not in ("type", "uuid", "description"))
            if extra:
                raise ValueError(f"{where} names a {kind} by its uuid, so it can't have {', '.join(extra)}.")
        out.append(ref)
    return out


def normal_references(found: Any) -> list[dict[str, str]]:
    """MotherDuck's references as the repository writes them: no empty fields, uuids as text."""
    out = []
    for ref in found or []:
        out.append({k: str(ref[k]) for k in REFERENCE_FIELDS if ref.get(k) not in (None, "")})
    return out


def changes(guide: Guide, current: dict[str, Any]) -> dict[str, Any]:
    """What to send MotherDuck so a published guide matches the repository. Empty when it already does.

    The keys say which call sends each: content and references append a version, title, description and topic
    change its metadata, and access is set on its own.
    """
    out: dict[str, Any] = {}
    if _text(guide.content) != _text(current.get("content")):
        out["content"] = guide.content
    if guide.references is not None and _refs(guide.references) != _refs(
        normal_references(current.get("references"))
    ):
        out["references"] = guide.references
    if guide.title != (current.get("title") or ""):
        out["title"] = guide.title
    if (guide.topic or "") != (current.get("topic") or ""):
        out["topic"] = guide.topic or ""
    if guide.description is not None and guide.description != (current.get("description") or ""):
        out["description"] = guide.description
    if guide.access is not None and guide.access != current.get("access"):
        out["access"] = guide.access
    return out


def _text(value: str | None) -> str:
    return (value or "").replace("\r\n", "\n").strip("\n")


def _refs(refs: list[dict[str, str]]) -> list[tuple]:
    return sorted(tuple(sorted(r.items())) for r in refs)


# What a pull request would change


def stated(guide: Guide) -> dict[str, Any]:
    """What the repository states about a guide, kept with it at each publish. The text and references are
    hashed: only whether they changed matters, and a guide's text can be long."""
    return {
        "title": guide.title,
        "topic": guide.topic,
        "description": guide.description,
        "access": guide.access,
        "content": _hash(_text(guide.content)),
        "references": None if guide.references is None else _hash(repr(_refs(guide.references))),
    }


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# The order a change's fields are named in, as in the publish log.
STATED_FIELDS = ("content", "references", "title", "topic", "description", "access")


def compare(found: list[Guide], published: list[dict[str, Any]]) -> dict[str, Any]:
    """What publishing these guides would change, against what the repository stated when each was last published.

    `published` is the environment's guides rows. Each change is {path, title, change, fields}: new (not published
    from this file), changed (with the fields that differ), back (a file that had left the repository) or gone
    (no longer in the repository; it stays in MotherDuck until a person deletes it). A field the file leaves out
    keeps MotherDuck's, so it's never a change. Edits made in MotherDuck by hand aren't seen here.
    """
    rows = {r["path"]: r for r in published}
    changes: list[dict[str, Any]] = []
    unchanged = 0
    for guide in found:
        row = rows.get(guide.path)
        if row is None or not row.get("stated"):
            changes.append({"path": guide.path, "title": guide.title, "change": "new", "fields": []})
            continue
        before, after = row["stated"], stated(guide)
        fields = [k for k in STATED_FIELDS if after[k] is not None or k in ("title", "topic")]
        fields = [k for k in fields if after[k] != before.get(k)]
        if row.get("missing_since"):
            changes.append({"path": guide.path, "title": guide.title, "change": "back", "fields": fields})
        elif fields:
            changes.append({"path": guide.path, "title": guide.title, "change": "changed", "fields": fields})
        else:
            unchanged += 1
    paths = {g.path for g in found}
    for row in sorted(published, key=lambda r: r["path"]):
        if row["path"] not in paths and not row.get("missing_since"):
            changes.append({"path": row["path"], "title": row["title"], "change": "gone", "fields": []})
    order = {"new": 0, "changed": 1, "back": 2, "gone": 3}
    changes.sort(key=lambda c: (order[c["change"]], c["path"]))
    return {"changes": changes, "unchanged": unchanged}


def change_words(change: dict[str, Any]) -> str:
    """A change as the check run, comment and log say it."""
    fields = ", ".join(change["fields"])
    if change["change"] == "new":
        return "New"
    if change["change"] == "back":
        return "Back in the repository" + (f": {fields}" if fields else "")
    if change["change"] == "gone":
        return "Leaves the repository; stays in MotherDuck until someone deletes it"
    return f"Changes {fields}"


def describe(changed: dict[str, Any]) -> str:
    return ", ".join(changed)


def change_comment(sha: str) -> str:
    return f"Published by Duck Wrangler from {sha[:12]}"
