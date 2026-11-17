"""Terminal colors in run logs, as HTML.

dbt colors its output when asked (the worker sets FORCE_COLOR), so log lines
keep their SGR escape codes. This turns those codes into spans with classes
and escapes everything else, so a log line can never inject markup. Codes it
doesn't know are dropped rather than shown.
"""

import re

from markupsafe import Markup, escape

SGR = re.compile(r"\x1b\[([0-9;]*)m")
# Any other escape sequence (cursor movement and the like) is removed.
OTHER_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-ln-z]|\x1b[()][0-9A-Za-z]|\r")

# dbt's per-node result lines: a right-aligned status, then the node type, then its name.
RESULT = re.compile(
    r"^\s*(Succeeded|Passed|Warned|Failed|Skipped|Errored|Error|Started|Running)\s+"
    r"(model|test|seed|snapshot|source|unit_test|function|operation|analysis)\b"
)

COLORS = ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white")


def _classes(state: dict[str, str | bool]) -> str:
    names = []
    if state.get("fg"):
        names.append(f"ansi-{state['fg']}")
    if state.get("bold"):
        names.append("ansi-bold")
    if state.get("dim"):
        names.append("ansi-dim")
    if state.get("underline"):
        names.append("ansi-underline")
    return " ".join(names)


def _apply(state: dict[str, str | bool], params: str) -> None:
    codes = [int(c) for c in params.split(";") if c.isdigit()] or [0]
    i = 0
    while i < len(codes):
        code = codes[i]
        if code == 0:
            state.clear()
        elif code == 1:
            state["bold"] = True
        elif code == 2:
            state["dim"] = True
        elif code == 4:
            state["underline"] = True
        elif code == 22:
            state.pop("bold", None)
            state.pop("dim", None)
        elif code == 24:
            state.pop("underline", None)
        elif 30 <= code <= 37:
            state["fg"] = COLORS[code - 30]
        elif 90 <= code <= 97:
            state["fg"] = f"bright-{COLORS[code - 90]}"
        elif code == 39:
            state.pop("fg", None)
        elif code in (38, 48):
            # Extended colors (256 or truecolor): skip their arguments; we keep the theme's palette.
            i += 2 if codes[i + 1 : i + 2] == [5] else 4
        i += 1


def to_html(line: str) -> Markup:
    """One log line with its colors as spans. Everything that isn't an escape code is escaped."""
    line = OTHER_ESCAPES.sub("", line)
    out: list[str] = []
    state: dict[str, str | bool] = {}
    pos = 0
    for match in SGR.finditer(line):
        _emit(out, line[pos : match.start()], state)
        _apply(state, match.group(1))
        pos = match.end()
    _emit(out, line[pos:], state)
    return Markup("".join(out))


def _emit(out: list[str], text: str, state: dict[str, str | bool]) -> None:
    if not text:
        return
    classes = _classes(state)
    out.append(f'<span class="{classes}">{escape(text)}</span>' if classes else str(escape(text)))


def strip(line: str) -> str:
    """The line without any escape codes, for plain-text uses such as searching or email."""
    return OTHER_ESCAPES.sub("", SGR.sub("", line))


def log_line(line: str) -> Markup:
    """A run log line for the page: dbt's own colors, plus styling for the lines Duck Wrangler writes."""
    plain = strip(line)
    if plain.startswith("$ dbt "):
        return Markup('<span class="log-command">') + to_html(line) + Markup("</span>")
    if re.match(r"Step \d+ of \d+", plain):
        return Markup('<span class="log-step">') + to_html(line) + Markup("</span>")
    if RESULT.match(plain):
        return Markup('<span class="log-result">') + to_html(line) + Markup("</span>")
    if plain.startswith("Run stopped"):
        return Markup('<span class="log-stopped">') + to_html(line) + Markup("</span>")
    return to_html(line)
