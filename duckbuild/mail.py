"""Email (alerts and invites): one message, rendered as plain text and as HTML.

Both come from the same Message, so they never say different things. The HTML
uses tables and inline styles, which is what email clients reliably support,
with a dark palette in a prefers-color-scheme block for the clients that read
one (Apple Mail, Outlook for Mac and Outlook.com). Everything from a run (node
names, dbt's error messages) is escaped.
"""

from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATES = Path(__file__).parent / "templates" / "email"

# Status colors with a text label beside them, never color alone. The dark_
# pair is for clients that honor prefers-color-scheme in email.
TONES = {
    "failure": {
        "label": "Failed",
        "fg": "#9f1f1f",
        "bg": "#fdecec",
        "dark_fg": "#ffb4b4",
        "dark_bg": "#3d1a1a",
    },
    "recovery": {
        "label": "Recovered",
        "fg": "#0f5f2f",
        "bg": "#e6f4ea",
        "dark_fg": "#9fdcb2",
        "dark_bg": "#16331f",
    },
    "update": {
        "label": "Update",
        "fg": "#1f4f9f",
        "bg": "#e8effc",
        "dark_fg": "#adc6ff",
        "dark_bg": "#1b2b4a",
    },
    "invite": {
        "label": "Invite",
        "fg": "#1f4f9f",
        "bg": "#e8effc",
        "dark_fg": "#adc6ff",
        "dark_bg": "#1b2b4a",
    },
    "passkey": {
        "label": "Passkey",
        "fg": "#1f4f9f",
        "bg": "#e8effc",
        "dark_fg": "#adc6ff",
        "dark_bg": "#1b2b4a",
    },
    "reminder": {
        "label": "Reminder",
        "fg": "#7a4b00",
        "bg": "#fdf3e1",
        "dark_fg": "#f5c97a",
        "dark_bg": "#3a2a10",
    },
    "test": {"label": "Test", "fg": "#1f4f9f", "bg": "#e8effc", "dark_fg": "#adc6ff", "dark_bg": "#1b2b4a"},
}


@dataclass(frozen=True)
class Fact:
    label: str
    value: str
    href: str | None = None
    code: bool = False


@dataclass(frozen=True)
class Node:
    unique_id: str
    status: str
    message: str | None


@dataclass(frozen=True)
class Message:
    kind: str  # failure, recovery, reminder, test, update, invite, passkey
    instance_name: str
    accent: str
    subject: str
    headline: str
    intro: str
    link: str
    link_label: str
    facts: list[Fact] = field(default_factory=list)
    error: str | None = None
    nodes: list[Node] = field(default_factory=list)
    more_nodes: bool = False
    note: str | None = None
    # A failure's prompt for a coding agent, to select and copy (prompts.py).
    prompt: str | None = None


@cache
def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(["html"]),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )


def on_color(hex_color: str) -> str:
    """White or near-black text, whichever reads better on the given background."""
    r, g, b = (int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    luminance = 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
    # Contrast against white vs against #1d1d1b: pick the larger.
    return "#ffffff" if (1.05 / (luminance + 0.05)) >= ((luminance + 0.05) / 0.0627) else "#1d1d1b"


def render(message: Message) -> tuple[str, str]:
    """(plain text, HTML)."""
    context = {"m": message, "tone": TONES[message.kind], "on_accent": on_color(message.accent)}
    return _env().get_template("alert.txt").render(context), _env().get_template("alert.html").render(context)
