"""Guides in a repository, and how they compare with what's published in MotherDuck.

A Publish Guides step publishes every Markdown file under the project's guides directory as a MotherDuck guide: the Markdown
documents agents read to answer an organization's data questions correctly. A file's folder is its topic
(revenue/nrr.md is in revenue), and optional front matter sets its title, description, access and references.
A folder holding guide.md and guide.metadata.json, the layout the `motherduck guide` CLI reads, is one guide
instead, with the metadata saying all but its text. The repository decides what it states. A field it leaves out
keeps whatever MotherDuck has, so it can still be changed there; a new guide is shared with the organization
unless it says otherwise.

Before publishing, HTML comments come out of a guide's text (MotherDuck's viewer shows them as text), and each
[[Guide title]] mention becomes the title in bold, with that guide added to the references, since the viewer makes
no link in a guide clickable but opens its references.

Every guide is checked before any is published, so a mistake in one file publishes nothing.
"""

import hashlib
import json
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
KNOWN = {"id", "title", "description", "access", "references"}
# The `motherduck guide` CLI's layout: a folder holding both is one guide, named by the folder.
CLI_CONTENT = "guide.md"
CLI_METADATA = "guide.metadata.json"
CLI_KNOWN = KNOWN | {"topic"}
FENCE = re.compile(r"^(```|~~~)[^\n]*\n.*?^\1[^\n]*$", re.S | re.M)
COMMENT = re.compile(r"<!--[\s\S]*?-->\n?")
MENTION = re.compile(r"\[\[([^\]\n]+)\]\]")
# MD_GET_GUIDE names the object a guide, dive or flight reference points to by these, where it took a uuid.
RETURNED_IDS = ("guide_id", "dive_id", "flight_id")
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
    # The MotherDuck guide it is, when the repository says: that guide is updated, whoever made it.
    guide_id: str | None = None
    # The guides its text mentions with [[title]], by path, in order of first mention.
    mentions: list[str] = field(default_factory=list)
    # The titles as written, until they're matched to guides.
    mentioned: list[str] = field(default_factory=list, repr=False)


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
    for file in sorted(_files(root, root)):
        path = file.relative_to(root).as_posix()
        if path in SKIPPED:
            continue
        try:
            found.append(read_cli(file, path) if file.is_dir() else read(file, path))
        except ValueError as e:
            problems.append(f"{path}: {e}")
    problems += _link(found)
    return found, problems


def _is_cli(directory: Path) -> bool:
    return all(
        (directory / name).is_file() and not (directory / name).is_symlink()
        for name in (CLI_CONTENT, CLI_METADATA)
    )


def _files(directory: Path, root: Path):
    """Each guide's file, or its folder when it's in the CLI's layout. A folder can hold both kinds."""
    cli = directory != root and _is_cli(directory)
    if cli:
        yield directory
    for entry in directory.iterdir():
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        if entry.is_dir():
            yield from _files(entry, root)
        elif entry.is_file() and entry.name.endswith(SUFFIX) and not (cli and entry.name == CLI_CONTENT):
            yield entry


def _link(found: list[Guide]) -> list[str]:
    """Match each guide's [[title]] mentions to the guides they name, and make sure no two guides claim the same
    MotherDuck guide. A problem for each that can't be."""
    problems: list[str] = []
    by_title: dict[str, list[Guide]] = {}
    for guide in found:
        by_title.setdefault(guide.title, []).append(guide)
    for guide in found:
        for title in guide.mentioned:
            named = by_title.get(title.strip(), [])
            if not named:
                problems.append(f"{guide.path}: It mentions [[{title}]], but no guide here has that title.")
            elif len(named) > 1:
                paths = " and ".join(g.path for g in named)
                problems.append(f"{guide.path}: It mentions [[{title}]], which is the title of both {paths}.")
            elif named[0] is not guide and named[0].path not in guide.mentions:
                guide.mentions.append(named[0].path)
    claimed: dict[str, str] = {}
    for guide in found:
        if guide.guide_id is None:
            continue
        if guide.guide_id in claimed:
            problems.append(
                f"{guide.path}: Its id is also {claimed[guide.guide_id]}'s; each guide needs its own."
            )
        else:
            claimed[guide.guide_id] = guide.path
    return problems


def topic_of(path: str) -> str | None:
    folder = path.rpartition("/")[0]
    return folder or None


def _text_of(file: Path) -> str:
    data = file.read_bytes()
    if len(data) > MAX_CONTENT:
        raise ValueError(f"It's {len(data) // 1024} KB; a guide can be up to {MAX_CONTENT // 1024} KB.")
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise ValueError("It isn't UTF-8 text.") from None


def _check_topic(topic: str | None, why: str) -> None:
    if topic is not None:
        bad = [p for p in topic.split("/") if not TOPIC_PART.match(p)]
        if bad:
            raise ValueError(
                f"{why}, so {bad[0]} must be lowercase letters, digits and -, such as revenue-billing."
            )


def read(file: Path, path: str) -> Guide:
    meta, body = front_matter(_text_of(file))
    content, mentioned = publishable(body)
    if not content.strip():
        raise ValueError("It has nothing in it besides its front matter.")
    topic = topic_of(path)
    _check_topic(topic, "Its folder is its topic")
    return _fields(meta, path, Path(path).stem, topic, content, mentioned, "its front matter")


def read_cli(directory: Path, path: str) -> Guide:
    """A guide in the `motherduck guide` CLI's layout: its text in guide.md, the rest in guide.metadata.json. The
    metadata's topic wins over the folder it's in, and an empty one is the top level."""
    content, mentioned = publishable(_text_of(directory / CLI_CONTENT))
    if not content.strip():
        raise ValueError(f"Its {CLI_CONTENT} has nothing in it.")
    try:
        meta = json.loads(_text_of(directory / CLI_METADATA))
    except json.JSONDecodeError as e:
        raise ValueError(f"Its {CLI_METADATA} isn't valid JSON ({e.msg} on line {e.lineno}).") from None
    if not isinstance(meta, dict):
        raise ValueError(
            f'Its {CLI_METADATA} must be an object, such as {{"title": "Net revenue retention"}}.'
        )
    if "topic" in meta:
        if not isinstance(meta["topic"], str | None):
            raise ValueError("topic must be text.")
        topic = (meta["topic"] or "").strip("/") or None
        _check_topic(topic, "topic is a MotherDuck topic")
    else:
        topic = topic_of(path)
        _check_topic(topic, "Its folder is its topic")
    meta = {k: v for k, v in meta.items() if k != "topic"}
    return _fields(meta, path, directory.name, topic, content, mentioned, CLI_METADATA, CLI_KNOWN)


def _fields(
    meta: dict[str, Any],
    path: str,
    name: str,
    topic: str | None,
    content: str,
    mentioned: list[str],
    where: str,
    known: set[str] = KNOWN,
) -> Guide:
    title = meta.get("title")
    if title is None:
        heading = HEADING.search(content)
        title = heading.group(1) if heading else name.replace("-", " ").replace("_", " ").capitalize()
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be text.")
    guide = Guide(path=path, title=title.strip()[:200], topic=topic, content=content, mentioned=mentioned)
    if meta.get("id") is not None:
        if not isinstance(meta["id"], str) or not UUID.match(meta["id"].strip()):
            raise ValueError("id must be the uuid of a MotherDuck guide.")
        guide.guide_id = meta["id"].strip().lower()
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
    unknown = sorted(str(k) for k in meta.keys() - known)
    if unknown:
        guide.notes.append(f"Ignored {', '.join(unknown)} in {where}.")
    return guide


def publishable(text: str) -> tuple[str, list[str]]:
    """A guide's text as MotherDuck gets it, and the titles it mentions with [[title]].

    HTML comments go, since MotherDuck's viewer shows them as text, and blank lines left behind collapse to one.
    Each [[title]] becomes the title in bold: the viewer makes no link clickable, but shows the mentioned guide
    in the references. Code blocks are left as they are.
    """
    mentioned: list[str] = []

    def prose(part: str) -> str:
        part = COMMENT.sub("", part)
        mentioned.extend(t for t in MENTION.findall(part) if t not in mentioned)
        part = MENTION.sub(lambda m: f"**{m.group(1)}**", part)
        return re.sub(r"\n{3,}", "\n\n", part)

    out, at = [], 0
    for block in FENCE.finditer(text):
        out += [prose(text[at : block.start()]), block.group(0)]
        at = block.end()
    out.append(prose(text[at:]))
    content = "".join(out).strip("\n")
    return (content + "\n" if content.strip() else ""), mentioned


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
    """MotherDuck's references as the repository writes them: no empty fields, and the guide, dive or flight a
    reference names as its uuid, in lowercase. MD_GET_GUIDE returns that as guide_id, dive_id or flight_id."""
    out = []
    for ref in found or []:
        ref = dict(ref)
        for key in RETURNED_IDS:
            if ref.get(key) not in (None, "") and ref.get("uuid") in (None, ""):
                ref["uuid"] = ref[key]
        normal = {k: str(ref[k]) for k in REFERENCE_FIELDS if ref.get(k) not in (None, "")}
        if "uuid" in normal:
            normal["uuid"] = normal["uuid"].lower()
        out.append(normal)
    return out


def with_mentions(
    guide: Guide, ids: dict[str, str], current: list[dict[str, str]] | None = None
) -> list[dict[str, str]] | None:
    """The references to publish: the repository's, or when it states none, MotherDuck's (`current`), plus the
    guides it mentions whose ids are known by path in `ids`. None when it states none and mentions none."""
    if not guide.mentions:
        return guide.references
    out = list(guide.references if guide.references is not None else current or [])
    have = {r.get("uuid", "").lower() for r in out if r.get("type") == "guide"}
    for path in guide.mentions:
        guide_id = ids.get(path)
        if guide_id and guide_id.lower() not in have:
            out.append({"type": "guide", "uuid": guide_id})
            have.add(guide_id.lower())
    return out


def changes(
    guide: Guide, current: dict[str, Any], references: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    """What to send MotherDuck so a published guide matches the repository. Empty when it already does.

    `references` are the ones to publish, when they're more than the guide states (see with_mentions). The keys
    say which call sends each: content and references append a version, title, description and topic change its
    metadata, and access is set on its own.
    """
    out: dict[str, Any] = {}
    if references is None:
        references = guide.references
    if _text(guide.content) != _text(current.get("content")):
        out["content"] = guide.content
    if references is not None and reference_keys(references) != reference_keys(
        normal_references(current.get("references"))
    ):
        out["references"] = references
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


def reference_keys(refs: list[dict[str, str]]) -> list[tuple]:
    """References as a set, so order alone is never a change. A uuid is the same in any case."""
    return sorted(tuple(sorted((k, v.lower() if k == "uuid" else v) for k, v in r.items())) for r in refs)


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
        "references": (
            None
            if guide.references is None and not guide.mentions
            else _hash(
                repr(reference_keys(guide.references or []))
                + (repr(guide.mentions) if guide.mentions else "")
            )
        ),
    }


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# The order a change's fields are named in, as in the publish log.
STATED_FIELDS = ("content", "references", "title", "topic", "description", "access")


def unrecorded(found: list[Guide], published: list[dict[str, Any]]) -> list[Guide]:
    """The guides a check has to ask MotherDuck about: ones the environment hasn't published from their file yet,
    and ones whose id now names a different guide from the one it published."""
    rows = {r["path"]: r for r in published}
    out = []
    for guide in found:
        row = rows.get(guide.path)
        moved = (
            guide.guide_id is not None and str((row or {}).get("guide_id") or "").lower() != guide.guide_id
        )
        if row is None or not row.get("stated") or moved:
            out.append(guide)
    return out


def restated_references(found: list[Guide], published: list[dict[str, Any]]) -> set[str]:
    """The guides with a record whose stated references differ from what was stated at their last publish. A check
    asks MotherDuck about these too, since references the file now states can be the ones the guide already has."""
    rows = {r["path"]: r for r in published}
    unasked = {g.path for g in unrecorded(found, published)}
    out = set()
    for guide in found:
        row = rows.get(guide.path)
        if row is None or guide.path in unasked:
            continue
        after = stated(guide)["references"]
        if after is not None and after != row["stated"].get("references"):
            out.add(guide.path)
    return out


def compare(
    found: list[Guide],
    published: list[dict[str, Any]],
    looked_up: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """What publishing these guides would change, against what the repository stated when each was last published.

    `published` is the environment's guides rows. A guide with no record there (see unrecorded) is compared with
    MotherDuck instead: `looked_up` has what publishing would do to each, by path (None when nothing), or is None
    when MotherDuck couldn't be reached. Each change is {path, title, change, fields}: new (would be created),
    adopt (would take over a guide already in MotherDuck, with its title and version), changed (with the fields that
    differ), back (a file that had left the repository), gone (no longer in the repository; it stays in MotherDuck
    until a person deletes it), unknown (no record, and MotherDuck couldn't be asked) or error (couldn't be
    published, with why). A field the file leaves out keeps MotherDuck's, so it's never a change. Edits made in
    MotherDuck by hand aren't seen for a guide that has a record, except that changed references (see
    restated_references) are checked against MotherDuck's when `looked_up` has the guide, and aren't a change when
    they match.
    """
    rows = {r["path"]: r for r in published}
    ask = {g.path for g in unrecorded(found, published)}
    changes: list[dict[str, Any]] = []
    unchanged = 0
    for guide in found:
        row = rows.get(guide.path)
        if guide.path in ask:
            if looked_up is None:
                changes.append({"path": guide.path, "title": guide.title, "change": "unknown", "fields": []})
            elif looked_up.get(guide.path) is None:
                unchanged += 1
            else:
                changes.append(
                    {"path": guide.path, "title": guide.title, "fields": [], **looked_up[guide.path]}
                )
            continue
        assert row is not None
        before, after = row["stated"], stated(guide)
        fields = [k for k in STATED_FIELDS if after[k] is not None or k in ("title", "topic")]
        fields = [k for k in fields if after[k] != before.get(k)]
        if "references" in fields and looked_up is not None and guide.path in looked_up:
            live = looked_up[guide.path]
            if live is None or (live.get("change") == "changed" and "references" not in live["fields"]):
                fields.remove("references")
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
    order = {"error": 0, "unknown": 1, "new": 2, "adopt": 3, "changed": 4, "back": 5, "gone": 6}
    changes.sort(key=lambda c: (order[c["change"]], c["path"]))
    return {"changes": changes, "unchanged": unchanged}


def change_words(change: dict[str, Any]) -> str:
    """A change as the check run, comment and log say it."""
    fields = ", ".join(change["fields"])
    if change["change"] == "new":
        return "New"
    if change["change"] == "unknown":
        return "No record yet, and MotherDuck couldn't be reached to compare"
    if change["change"] == "error":
        return f"Can't be published: {change['error']}"
    if change["change"] == "adopt":
        adopts = f"Adopts {change['adopts']} (version {change['version']})"
        return adopts + (f", changes {fields}" if fields else ", no changes")
    if change["change"] == "back":
        return "Back in the repository" + (f": {fields}" if fields else "")
    if change["change"] == "gone":
        return "Leaves the repository; stays in MotherDuck until someone deletes it"
    return f"Changes {fields}"


def describe(changed: dict[str, Any]) -> str:
    return ", ".join(changed)


def change_comment(app_name: str, sha: str, tag: str | None = None) -> str:
    """A version's change comment, under the instance's name. Its external id is the commit; the comment names the
    release or tag too, when the environment follows one, so a version can be traced to it."""
    return (
        f"Published by {app_name} from {tag} ({sha[:12]})"
        if tag
        else f"Published by {app_name} from {sha[:12]}"
    )
