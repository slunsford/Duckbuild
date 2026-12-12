"""Dives in a repository, and how they compare with what's published in MotherDuck.

A Publish Dives step publishes every dive under the project's dives directory: MotherDuck's React data apps. A dive is a folder
in the layout `motherduck dive init` writes, holding index.tsx (a default-exported React component) and
dive.metadata.json (its title, description and id). The folder's path is its identity. The metadata can also set
its status and who can open it. A field the metadata leaves out keeps whatever MotherDuck has; a new dive is shared
with the organization unless it says otherwise.

The databases and shares a dive reads come from the REQUIRED_DATABASES its source exports, read the way
`motherduck dive push` reads them: from the parsed source, never by running it, and only when written as an array
of object literals whose type, path and alias are plain strings. A query that names a table in full has to name it
through one of those aliases.

Every dive is checked before any is published, so a mistake in one folder publishes nothing.
"""

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlglot
import tree_sitter_typescript
from sqlglot import exp
from tree_sitter import Language, Node, Parser

from duckbuild.guides import UUID

SOURCE = "index.tsx"
METADATA = "dive.metadata.json"
# Far more than a dive should hold: one that's longer is better split.
MAX_CONTENT = 1024 * 1024
STATUSES = ("draft", "ready", "endorsed", "archived")
# A new dive starts as a draft in MotherDuck.
NEW_STATUS = "draft"
ACCESS = ("organization", "owner")
DEFAULT_ACCESS = "organization"
# The CLI writes version when it pushes or pulls; it says nothing a publish uses.
KNOWN = {"id", "title", "description", "status", "access", "version"}
RESOURCE_TYPES = ("database", "share")
SHARE_PREFIX = "md:_share/"
# What a template literal's ${…} becomes, so the rest of its SQL can still be read.
PLACEHOLDER = "__dive_value__"
QUERY_HOOK = "useSQLQuery"

_PARSER = Parser(Language(tree_sitter_typescript.language_tsx()))


@dataclass
class Dive:
    """One dive as the repository describes it. None means the repository doesn't say."""

    path: str
    title: str
    content: str
    # The databases and shares it reads, as {type, url, alias}, in the order the source lists them.
    resources: list[dict[str, str]] = field(default_factory=list)
    description: str | None = None
    status: str | None = None
    access: str | None = None
    # The MotherDuck dive it is, when the metadata says: that dive is updated, whoever made it.
    dive_id: str | None = None
    notes: list[str] = field(default_factory=list)


def scan(checkout: Path, dives_dir: str) -> tuple[list[Dive], list[str]]:
    """The dives under `dives_dir`, and a problem for each folder that couldn't be read as one.

    Paths are relative to the dives directory. Hidden files and folders, and symbolic links, are skipped, so a
    repository can't publish a file from outside it.
    """
    base = checkout.resolve()
    root = (checkout / dives_dir).resolve()
    if not root.is_relative_to(base):
        return [], [f"The dives directory {dives_dir} must be inside the repository."]
    if not root.is_dir():
        return [], []
    found: list[Dive] = []
    problems: list[str] = []
    for folder, problem in _folders(root, root):
        path = folder.relative_to(root).as_posix()
        if problem:
            problems.append(f"{path}: {problem}")
            continue
        try:
            found.append(read(folder, path))
        except ValueError as e:
            problems.append(f"{path}: {e}")
    claimed: dict[str, str] = {}
    for dive in found:
        if dive.dive_id is None:
            continue
        if dive.dive_id in claimed:
            problems.append(
                f"{dive.path}: Its id is also {claimed[dive.dive_id]}'s; each dive needs its own."
            )
        else:
            claimed[dive.dive_id] = dive.path
    return found, problems


def _file(directory: Path, name: str) -> bool:
    entry = directory / name
    return entry.is_file() and not entry.is_symlink()


def _folders(directory: Path, root: Path):
    """Each dive's folder, with None, or a folder holding only one of a dive's two files, with why it isn't one.
    A dive's folder isn't searched for more dives."""
    if directory != root:
        has = [name for name in (SOURCE, METADATA) if _file(directory, name)]
        if len(has) == 2:
            yield directory, None
            return
        if has:
            missing = METADATA if has == [SOURCE] else SOURCE
            yield directory, f"It has {has[0]} but no {missing}; a dive's folder needs both."
    for entry in sorted(directory.iterdir()):
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        yield from _folders(entry, root)


def _text_of(file: Path) -> str:
    data = file.read_bytes()
    if len(data) > MAX_CONTENT:
        raise ValueError(
            f"Its {file.name} is {len(data) // 1024} KB; a dive can be up to {MAX_CONTENT // 1024} KB."
        )
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise ValueError(f"Its {file.name} isn't UTF-8 text.") from None


def read(directory: Path, path: str) -> Dive:
    content = _text_of(directory / SOURCE)
    try:
        meta = json.loads(_text_of(directory / METADATA))
    except json.JSONDecodeError as e:
        raise ValueError(f"Its {METADATA} isn't valid JSON ({e.msg} on line {e.lineno}).") from None
    if not isinstance(meta, dict):
        raise ValueError(f'Its {METADATA} must be an object, such as {{"title": "Pipeline"}}.')
    title = meta.get("title")
    if title is None:
        title = directory.name.replace("-", " ").replace("_", " ").capitalize()
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be text.")
    source = analyze(content)
    dive = Dive(path=path, title=title.strip()[:200], content=content, resources=source.resources)
    if meta.get("id") is not None:
        if not isinstance(meta["id"], str) or not UUID.match(meta["id"].strip()):
            raise ValueError("id must be the uuid of a MotherDuck dive.")
        dive.dive_id = meta["id"].strip().lower()
    if "description" in meta:
        description = meta["description"]
        if description is not None and not isinstance(description, str):
            raise ValueError("description must be text.")
        dive.description = (description or "").strip()
    if "status" in meta:
        if meta["status"] not in STATUSES:
            raise ValueError("status must be draft, ready, endorsed or archived.")
        dive.status = meta["status"]
    if "access" in meta:
        if meta["access"] not in ACCESS:
            raise ValueError("access must be organization or owner.")
        dive.access = meta["access"]
    unknown = sorted(str(k) for k in meta.keys() - KNOWN)
    if unknown:
        dive.notes.append(f"Ignored {', '.join(unknown)} in {METADATA}.")
    dive.notes += [
        f"It reads {r['url']} as a database, which only the account publishing it can query. People who open"
        " it need a share of it instead."
        for r in unshared(dive)
    ]
    return dive


def unshared(dive: Dive) -> list[dict[str, str]]:
    """The databases a dive shared beyond its owner reads directly, each as {url, database, alias}: only the account
    that publishes it can query them, so they want a share."""
    if dive.access == "owner":
        return []
    return [
        {"url": r["url"], "database": r["url"].removeprefix("md:"), "alias": r["alias"]}
        for r in dive.resources
        if r["type"] == "database"
    ]


def resource_line(share_url: str, alias: str) -> str:
    """The REQUIRED_DATABASES entry that reads a share in place of a database, kept under the same alias so the
    dive's SQL needn't change."""
    return f"{{ type: 'share', path: '{share_url}', alias: '{alias}' }}"


# Reading the source without running it


@dataclass
class Source:
    resources: list[dict[str, str]]
    # Each useSQLQuery statement the source writes out, with its line.
    queries: list[tuple[int, str]]


def analyze(content: str) -> Source:
    """What a dive's source declares and queries. Raises ValueError, naming the line where it can, when it can't be
    parsed, has no default export, or declares its databases in a way `motherduck dive push` wouldn't read."""
    tree = _PARSER.parse(content.encode())
    root = tree.root_node
    if root.has_error:
        bad = _first_error(root)
        where = f" on line {bad.start_point.row + 1}" if bad else ""
        raise ValueError(f"Its {SOURCE} can't be parsed{where}.")
    exports = [n for n in root.named_children if n.type == "export_statement"]
    if not any(_is_default(n) for n in exports):
        raise ValueError(f"Its {SOURCE} has no default export: a dive is `export default function …`.")
    array = _required_databases(exports)
    if array is None:
        raise ValueError(
            f"Its {SOURCE} doesn't export REQUIRED_DATABASES, the databases and shares it reads, such as"
            " `export const REQUIRED_DATABASES = [{ type: 'share', path: 'md:_share/…', alias: 'analytics' }]`."
        )
    resources = _resources(array)
    source = Source(resources=resources, queries=_queries(root))
    aliases = {r["alias"].lower() for r in resources}
    for line, sql in source.queries:
        for name in _qualified_tables(sql):
            if name[0].lower() not in aliases:
                raise ValueError(
                    f"Line {line} queries {'.'.join(name)}, but REQUIRED_DATABASES has no alias {name[0]}."
                )
    return source


def _first_error(node: Node) -> Node | None:
    if node.is_error or node.is_missing:
        return node
    for child in node.children:
        if child.has_error or child.is_missing:
            found = _first_error(child)
            if found:
                return found
    return None


def _is_default(export: Node) -> bool:
    if any(c.type == "default" for c in export.children):
        return True
    clause = next((c for c in export.named_children if c.type == "export_clause"), None)
    if clause is None:
        return False
    for specifier in clause.named_children:
        if specifier.type == "export_specifier":
            exported = specifier.child_by_field_name("alias") or specifier.child_by_field_name("name")
            if exported is not None and exported.text == b"default":
                return True
    return False


def _required_databases(exports: list[Node]) -> Node | None:
    """The value REQUIRED_DATABASES is exported as, when the source exports it as a const. Like the CLI, it has to
    be an array literal as written, with nothing around it, not even `as const`."""
    for export in exports:
        declaration = export.child_by_field_name("declaration")
        if declaration is None or declaration.type != "lexical_declaration":
            continue
        if not any(c.type == "const" for c in declaration.children):
            continue
        for declarator in declaration.named_children:
            if declarator.type != "variable_declarator":
                continue
            name = declarator.child_by_field_name("name")
            if name is None or name.text != b"REQUIRED_DATABASES":
                continue
            value = declarator.child_by_field_name("value")
            if value is None or value.type != "array":
                raise ValueError(
                    "REQUIRED_DATABASES must be an array literal, as `motherduck dive push` reads it."
                )
            return value
    return None


def _resources(array: Node) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    aliases: set[str] = set()
    elements = [n for n in array.named_children if n.type != "comment"]
    for n, element in enumerate(elements):
        where = f"REQUIRED_DATABASES[{n}]"
        if element.type != "object":
            raise ValueError(f"{where} must be an object literal.")
        kind, path, alias = (_property(element, k) for k in ("type", "path", "alias"))
        if not (kind and path and alias):
            raise ValueError(f"{where} needs type, path and alias, each written as a quoted string.")
        if kind not in RESOURCE_TYPES:
            raise ValueError(f"{where} has type {kind}, not share or database.")
        if not path.startswith("md:"):
            raise ValueError(f"{where}'s path {path} must be a database or share URL starting with md:.")
        if path == "md:":
            raise ValueError(f"{where}'s path is missing the database or share name.")
        if kind == "share" and not path.startswith(SHARE_PREFIX):
            raise ValueError(f"{where}'s share path {path} must look like md:_share/<share_name>/<share_id>.")
        if kind == "database" and path.startswith(SHARE_PREFIX):
            raise ValueError(f"{where}'s database path {path} must be md:<database>, not a share URL.")
        if alias in aliases:
            raise ValueError(f"REQUIRED_DATABASES uses the alias {alias} twice.")
        aliases.add(alias)
        out.append({"type": kind, "url": path, "alias": alias})
    return out


def _property(obj: Node, key: str) -> str | None:
    """The first property named `key`, when its value is a plain string, as the CLI reads one."""
    for pair in obj.named_children:
        if pair.type != "pair":
            continue
        name = pair.child_by_field_name("key")
        if name is None:
            continue
        if name.type == "property_identifier":
            named = (name.text or b"").decode()
        elif name.type == "string":
            named = _string(name)
        else:
            continue
        if named != key:
            continue
        value = pair.child_by_field_name("value")
        return _string(value) if value is not None and value.type == "string" else None
    return None


ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def _unescape(escape: str) -> str:
    body = escape[1:]
    if body.startswith("u{"):
        return chr(int(body[2:-1], 16))
    if body[:1] in ("u", "x") and len(body) > 1:
        return chr(int(body[1:], 16))
    if body.startswith(("\n", "\r")):
        return ""
    return ESCAPES.get(body, body)


def _string(node: Node) -> str:
    """A string or template literal's value. A template's ${…} becomes PLACEHOLDER."""
    out = []
    for child in node.children:
        text = (child.text or b"").decode()
        if child.type == "string_fragment":
            out.append(text)
        elif child.type == "escape_sequence":
            out.append(_unescape(text))
        elif child.type == "template_substitution":
            out.append(PLACEHOLDER)
    return "".join(out)


def _queries(root: Node) -> list[tuple[int, str]]:
    """The SQL each useSQLQuery call is given, written out or as a const holding a string or template."""
    constants: dict[str, Node | None] = {}
    calls: list[Node] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "variable_declarator":
            name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            if name is not None and name.type == "identifier" and value is not None:
                key = (name.text or b"").decode()
                # The same name declared twice is ambiguous here, so neither is used.
                constants[key] = None if key in constants else value
        if node.type == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and function.text == QUERY_HOOK.encode():
                calls.append(node)
        stack.extend(reversed(node.named_children))
    out = []
    for call in calls:
        arguments = call.child_by_field_name("arguments")
        first = next(
            (a for a in (arguments.named_children if arguments else []) if a.type != "comment"), None
        )
        if first is not None and first.type == "identifier":
            first = constants.get((first.text or b"").decode())
        if first is not None and first.type in ("string", "template_string"):
            out.append((call.start_point.row + 1, _string(first)))
    return out


def _qualified_tables(sql: str) -> list[tuple[str, str, str]]:
    """The tables a query names in full, as database, schema and table. A query that can't be read, for example
    because a ${…} stands for more than a value, names none."""
    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return []
    out: list[tuple[str, str, str]] = []
    for statement in statements:
        for table in statement.find_all(exp.Table) if statement else []:
            if table.catalog and table.db and (table.catalog, table.db, table.name) not in out:
                out.append((table.catalog, table.db, table.name))
    return out


# Comparing with MotherDuck


def resource_keys(resources: list[dict[str, Any]] | None) -> list[tuple[str, str]]:
    """Resources as MotherDuck takes them, a url and an alias each, as a set: order alone is never a change."""
    return sorted({(str(r["url"]), str(r["alias"])) for r in resources or []})


def changes(dive: Dive, current: dict[str, Any]) -> dict[str, Any]:
    """What to send MotherDuck so a published dive matches the repository. Empty when it already does.

    `current` is MotherDuck's dive: its content, required_resources, title, description, status and access. Source
    and resources append a version; title and description change its metadata; access and status are set on their
    own, a status pinned to the version just published.
    """
    out: dict[str, Any] = {}
    if _text(dive.content) != _text(current.get("content")):
        out["content"] = dive.content
    if resource_keys(dive.resources) != resource_keys(current.get("required_resources")):
        out["resources"] = dive.resources
    if dive.title != (current.get("title") or ""):
        out["title"] = dive.title
    if dive.description is not None and dive.description != (current.get("description") or ""):
        out["description"] = dive.description
    if dive.access is not None and dive.access != current.get("access"):
        out["access"] = dive.access
    if dive.status is not None and dive.status != current.get("status"):
        out["status"] = dive.status
    return out


def _text(value: str | None) -> str:
    return (value or "").replace("\r\n", "\n").strip("\n")


# What a pull request would change


def stated(dive: Dive) -> dict[str, Any]:
    """What the repository states about a dive, kept with it at each publish. The source and resources are hashed:
    only whether they changed matters, and a dive's source can be long."""
    return {
        "title": dive.title,
        "description": dive.description,
        "access": dive.access,
        "status": dive.status,
        "content": _hash(_text(dive.content)),
        "resources": _hash(repr(resource_keys(dive.resources))),
    }


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# The order a change's fields are named in, as in the publish log.
STATED_FIELDS = ("content", "resources", "title", "description", "access", "status")


def unrecorded(found: list[Dive], published: list[dict[str, Any]]) -> list[Dive]:
    """The dives a check has to ask MotherDuck about: ones the environment hasn't published from their folder yet,
    and ones whose id now names a different dive from the one it published."""
    rows = {r["path"]: r for r in published}
    out = []
    for dive in found:
        row = rows.get(dive.path)
        moved = dive.dive_id is not None and str((row or {}).get("dive_id") or "").lower() != dive.dive_id
        if row is None or not row.get("stated") or moved:
            out.append(dive)
    return out


def compare(
    found: list[Dive],
    published: list[dict[str, Any]],
    looked_up: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """What publishing these dives would change, against what the repository stated when each was last published.

    As guides.compare: `published` is the environment's dives rows, and a dive with no record there is compared
    with MotherDuck through `looked_up` (None when MotherDuck couldn't be reached). Each change is {path, title,
    change, fields}, with change one of new, adopt, changed, back, gone, unknown or error.
    """
    rows = {r["path"]: r for r in published}
    ask = {d.path for d in unrecorded(found, published)}
    out: list[dict[str, Any]] = []
    unchanged = 0
    for dive in found:
        row = rows.get(dive.path)
        if dive.path in ask:
            asked = None if looked_up is None else looked_up.get(dive.path)
            if looked_up is None:
                out.append({"path": dive.path, "title": dive.title, "change": "unknown", "fields": []})
            elif asked is None:
                unchanged += 1
            else:
                out.append({"path": dive.path, "title": dive.title, "fields": [], **asked})
            continue
        assert row is not None
        before, after = row["stated"], stated(dive)
        fields = [
            k for k in STATED_FIELDS if (after[k] is not None or k == "title") and after[k] != before.get(k)
        ]
        if row.get("missing_since"):
            out.append({"path": dive.path, "title": dive.title, "change": "back", "fields": fields})
        elif fields:
            out.append({"path": dive.path, "title": dive.title, "change": "changed", "fields": fields})
        else:
            unchanged += 1
    paths = {d.path for d in found}
    for row in sorted(published, key=lambda r: r["path"]):
        if row["path"] not in paths and not row.get("missing_since"):
            out.append({"path": row["path"], "title": row["title"], "change": "gone", "fields": []})
    order = {"error": 0, "unknown": 1, "new": 2, "adopt": 3, "changed": 4, "back": 5, "gone": 6}
    out.sort(key=lambda c: (order[c["change"]], c["path"]))
    return {"changes": out, "unchanged": unchanged}


def describe(changed: dict[str, Any]) -> str:
    return ", ".join(changed)
