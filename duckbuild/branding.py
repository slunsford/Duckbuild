"""Validate and convert uploaded branding images.

Uploads are decoded and re-encoded, so what's stored and served is a clean image: no metadata, no trailing bytes,
and a bounded size.
"""

import hashlib
import io
import math
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_SIDE = 4096
RASTER_FORMATS = {"PNG", "JPEG", "WEBP", "GIF", "ICO"}
OG_SIZE = (1200, 630)  # What link previews are drawn at, 1.91:1.
OG_MIN = (600, 315)  # Under this, sites show a small thumbnail or nothing.
ICON_MIN = 32
ICON_IDEAL = 512  # The largest size a platform asks for.
ICON_MAX = 1024
ICO_SIZES = [(16, 16), (32, 32), (48, 48)]
PHOTO_SIDE = 256  # Shown at up to 4rem; this covers 4x screens at the sidebar's size and 2x at the largest.

Image.MAX_IMAGE_PIXELS = MAX_SIDE * MAX_SIDE


@dataclass
class Rendition:
    kind: str
    content_type: str
    data: bytes
    width: int
    height: int


@dataclass
class Checked:
    """The result of validating an upload: any errors reject it."""

    errors: list[str] = field(default_factory=list)
    renditions: list[Rendition] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def _open(data: bytes, result: Checked) -> tuple[Image.Image, str] | None:
    if not data:
        result.errors.append("The file is empty.")
        return None
    if len(data) > MAX_UPLOAD_BYTES:
        result.errors.append(f"The file is {len(data) / 1024 / 1024:.1f} MB; the limit is 5 MB.")
        return None
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = probe.format or ""
            probe.verify()
        image = Image.open(io.BytesIO(data))
        image.load()
    except UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError:
        result.errors.append("That isn't an image this page can read. Use PNG, JPEG, WebP, GIF or ICO.")
        return None
    if fmt not in RASTER_FORMATS:
        result.errors.append(
            f"{fmt.title() or 'That'} images aren't supported. Use PNG, JPEG, WebP, GIF or ICO."
        )
        return None
    if image.width > MAX_SIDE or image.height > MAX_SIDE:
        result.errors.append(f"The image is {image.width}×{image.height}; the limit is {MAX_SIDE}px a side.")
        return None
    image = ImageOps.exif_transpose(image).convert("RGBA")
    return image, fmt


def check_og_image(data: bytes) -> Checked:
    """The image sites show when the app is linked to. Stored as a JPEG, which every one of them reads."""
    result = Checked()
    opened = _open(data, result)
    if opened is None:
        return result
    image, _ = opened
    width, height = OG_SIZE
    if image.width < OG_MIN[0] or image.height < OG_MIN[1]:
        result.errors.append(
            f"The image is {image.width}×{image.height}; use {width}×{height}, or at least {OG_MIN[0]}×{OG_MIN[1]}."
        )
        return result
    scale = max(width / image.width, height / image.height)
    if scale < 1:
        size = (round(image.width * scale), round(image.height * scale))
        image = image.resize(size, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    _on_white(image).save(out, "JPEG", quality=90, subsampling=0, optimize=True)
    result.renditions.append(Rendition("og_image", "image/jpeg", out.getvalue(), image.width, image.height))
    return result


def check_icon(data: bytes) -> Checked:
    """Validate the icon and keep it at a bounded size. `icon_file` makes each platform's version from it."""
    result = Checked()
    opened = _open(data, result)
    if opened is None:
        return result
    image, _ = opened
    edge = max(image.size)
    if edge < ICON_MIN:
        result.errors.append(f"The image is {image.width}×{image.height}; use {ICON_IDEAL}×{ICON_IDEAL}.")
        return result
    image.thumbnail((ICON_MAX, ICON_MAX), Image.Resampling.LANCZOS)
    result.renditions.append(Rendition("icon", "image/png", _png(image), image.width, image.height))
    return result


def image_warnings(kind: str, width: int, height: int) -> list[str]:
    """What's less than ideal about a live image, shown beside it. Images are stored in the shape they came in."""
    warnings = []
    if kind == "icon":
        if width != height:
            warnings.append("The image isn't square, so it is centered on a transparent square.")
        if max(width, height) < ICON_IDEAL:
            warnings.append(
                f"The image is smaller than {ICON_IDEAL}×{ICON_IDEAL}, so larger icons may look soft."
            )
        return warnings
    ideal_width, ideal_height = OG_SIZE
    if abs(width / height / (ideal_width / ideal_height) - 1) > 0.03:
        warnings.append(
            f"The image isn't the same shape as {ideal_width}×{ideal_height}, so sites may crop it."
        )
    if width < ideal_width or height < ideal_height:
        warnings.append(f"The image is smaller than {ideal_width}×{ideal_height} and may look soft.")
    return warnings


@dataclass(frozen=True)
class BuiltInIcon:
    name: str
    label: str
    data: bytes
    version: str
    accent: str | None  # The accent color picking it sets, if it has one of its own.


def _built_in(name: str, label: str, accent: str | None = None) -> BuiltInIcon:
    # Each PNG is exported from the SVG beside it, which the picker shows.
    data = resources.files("duckbuild").joinpath("static", "img", f"duck-{name}.png").read_bytes()
    return BuiltInIcon(name, label, data, image_version(data), accent)


def image_version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:10]


# The icons to pick from instead of uploading one. The first is the default.
BUILT_IN_ICONS = [
    _built_in("yellow", "Yellow Duck"),
    _built_in("mallard", "Mallard", accent="#0c5234"),  # Darker than its head, which stands out on it.
    _built_in("white", "White Duck"),
    _built_in("black", "Black Duck"),
]
DEFAULT_ICON = BUILT_IN_ICONS[0]
DEFAULT_ACCENT = "#0b6a94"


def accent_after_picking(picked: BuiltInIcon, current: str) -> str:
    """The accent color once a duck is picked. A duck's own color is its default accent, in place of the app's: an
    accent that is still a default follows the duck, and one set by hand is kept."""
    defaults = {DEFAULT_ACCENT} | {i.accent for i in BUILT_IN_ICONS if i.accent}
    if current not in defaults:
        return current
    return picked.accent or DEFAULT_ACCENT


def built_in_icon(instance: dict[str, Any]) -> BuiltInIcon | None:
    """The built-in icon in use, or None when one was uploaded. A picked one is kept by name, so it follows the app's
    own picture of it."""
    if instance["icon_version"]:
        return None
    return next((i for i in BUILT_IN_ICONS if i.name == instance["built_in_icon"]), DEFAULT_ICON)


def icon_url(instance: dict[str, Any] | None, name: str) -> str:
    """Where a page finds one of ICON_FILES. An error page doesn't know the instance, so its icons aren't cached."""
    if instance is None:
        return f"/brand/{name}"
    built_in = built_in_icon(instance)
    return f"/brand/{name}?v={built_in.version if built_in else instance['icon_version']}"


def _on_white(image: Image.Image) -> Image.Image:
    flat = Image.new("RGBA", image.size, (255, 255, 255, 255))
    flat.alpha_composite(image)
    return flat.convert("RGB")


# What each platform asks for, by file name: its side in pixels, or None for the icon's own.
ICON_FILES = {
    "icon.png": None,  # The app's own pages, beside the name.
    "favicon.ico": 48,  # Holds 16, 32 and 48px, for browsers and Windows shortcuts.
    "icon-32.png": 32,  # Browser tabs.
    "apple-touch-icon.png": 180,  # iPhone and iPad home screens, and the Mac's Dock.
    "icon-192.png": 192,  # The manifest's, for Android and for installing on a desktop.
    "icon-512.png": 512,
    "icon-maskable-512.png": 512,  # Android crops this one to the launcher's shape.
}


@lru_cache(maxsize=32)
def icon_file(source: bytes, name: str) -> tuple[str, bytes]:
    """One of ICON_FILES made from the stored icon, as (content type, data)."""
    image = Image.open(io.BytesIO(source)).convert("RGBA")
    edge = max(image.size)
    square = Image.new("RGBA", (edge, edge), (0, 0, 0, 0))
    square.paste(image, ((edge - image.width) // 2, (edge - image.height) // 2))
    size = ICON_FILES[name] or edge

    if name == "favicon.ico":
        out = io.BytesIO()
        square.resize((256, 256), Image.Resampling.LANCZOS).save(out, "ICO", sizes=ICO_SIZES)
        return "image/x-icon", out.getvalue()
    if name == "icon-maskable-512.png" and square.getextrema()[3][0] < 255:
        # Only the middle is sure to be seen, so an icon with a transparent edge is drawn smaller. One that fills its
        # square is left to be cropped, as its background is.
        inner = round(size * 0.7)
        canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        canvas.paste(square.resize((inner, inner), Image.Resampling.LANCZOS), ((size - inner) // 2,) * 2)
        return "image/png", _png(_on_white(canvas))
    scaled = square.resize((size, size), Image.Resampling.LANCZOS)
    if name in {"apple-touch-icon.png", "icon-maskable-512.png"}:
        # iOS draws a transparent icon on black, so this one is on white.
        return "image/png", _png(_on_white(scaled))
    return "image/png", _png(scaled)


def og_image_url(instance: dict[str, Any]) -> str:
    """The OpenGraph Image: the uploaded one, or the one made from what it shows, so its URL changes when they do."""
    made_from = f"squares {icon_url(instance, 'icon.png')} {instance['accent_color']} {instance['name']}"
    return f"/brand/og-image.jpg?v={instance['og_image_version'] or image_version(made_from.encode())}"


@lru_cache(maxsize=4)
def default_og_image(icon: bytes, name: str, accent: str) -> bytes:
    """The icon and name on the accent color, with squares behind them, as a JPEG."""
    width, height = OG_SIZE
    side, gap, text_width = 240, 56, 720
    red, green, blue = (int(accent[i : i + 2], 16) for i in (1, 3, 5))
    image = Image.new("RGB", OG_SIZE, (red, green, blue))
    draw = ImageDraw.Draw(image)

    lines, font = _wordmark(name, text_width)
    text = "\n".join(lines)
    left, top, right, bottom = draw.multiline_textbbox((0, 0), text, font=font) if lines else (0, 0, 0, 0)
    x = round((width - side - (gap + right - left if lines else 0)) / 2)
    y = (height - side) // 2

    # White, unless the accent is too light for it.
    channels = [c / 3294.6 if c <= 10 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in (red, green, blue)]
    luminance = 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]
    color = "white" if 1.05 / (luminance + 0.05) >= 3 else "#18181b"
    _draw_squares(image, color)

    square = Image.open(io.BytesIO(icon_file(icon, "icon.png")[1])).convert("RGBA")
    square = square.resize((side, side), Image.Resampling.LANCZOS)
    if square.getextrema()[3][0] == 255:  # One with its own background has its corners rounded.
        mask = Image.new("L", (side * 4, side * 4))
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, side * 4 - 1, side * 4 - 1), side, fill=255)
        square.putalpha(mask.resize((side, side), Image.Resampling.LANCZOS))
    image.paste(square, (x, y), square)

    if lines:
        if len(lines) == 1:  # By its capitals, so a letter hanging below the line doesn't lift the rest.
            _, top, _, bottom = font.getbbox("H")
        draw.multiline_text((x + side + gap - left, (height - top - bottom) / 2), text, font=font, fill=color)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=92, subsampling=0, optimize=True)
    return out.getvalue()


def _draw_squares(image: Image.Image, color: str) -> None:
    """The app's pattern of squares (squares.css), packed into the bottom right corner and thinning out from there."""
    tile = resources.files("duckbuild").joinpath("static", "img", "squares-sparse.svg").read_text()
    columns, rows = 48, 30  # The tile's size, in squares.
    cell = image.width // columns
    strengths: dict[tuple[int, int], float] = {}
    for opacity, path in re.findall(r"<path opacity='([\d.]+)' d='([^']+)'", tile):
        for column, row in re.findall(r"M(\d+) (\d+)", path):
            for layer in range(3):  # The tile again, shifted, each time closer to the corner.
                at = (int(column) + 17 * layer) % columns, (int(row) + 11 * layer) % rows
                away = math.hypot(1 - at[0] * cell / image.width, 1 - at[1] * cell / image.height)
                strength = float(opacity) * min(1.4 * max(1 - away * (1.1 + 0.5 * layer), 0), 1)
                strengths[at] = max(strengths.get(at, 0), strength)
    mask = Image.new("L", image.size)
    draw = ImageDraw.Draw(mask)
    for (column, row), strength in strengths.items():
        x, y = column * cell, row * cell
        draw.rectangle((x, y, x + cell - 5, y + cell - 5), fill=round(255 * 0.4 * strength))
    image.paste(color, (0, 0), mask)


def _wordmark(name: str, width: int) -> tuple[list[str], ImageFont.FreeTypeFont]:
    """The name in the largest type that fits, over up to three lines. No lines if it can't be written."""
    file = (
        resources.files("duckbuild")
        .joinpath("static", "vendor", "inter", "InterDisplay-Bold.ttf")
        .read_bytes()
    )
    font = ImageFont.truetype(io.BytesIO(file), 128)
    missing = bytes(font.getmask("\U0010ffff"))
    unwritable = {c for c in name if bytes(font.getmask(c)) == missing}
    if any(c.isalnum() for c in unwritable):
        return [], font
    words = "".join(c for c in name if c not in unwritable).split()  # Emoji are left out.
    for size in range(128, 16, -4):
        font = font.font_variant(size=size)
        lines: list[str] = []
        for word in words:
            if lines and font.getlength(f"{lines[-1]} {word}") <= width:
                lines[-1] += f" {word}"
            else:
                lines.append(word)
        # One line down to 88px, and then more lines rather than smaller type.
        if len(lines) <= (1 if size > 88 else 3) and all(font.getlength(line) <= width for line in lines):
            return lines, font
    return [], font


def check_photo(data: bytes) -> Checked:
    """A profile photo: any raster image, cropped to a centered square and stored as a small WebP."""
    result = Checked()
    if data.lstrip()[:1] == b"<":
        result.errors.append("SVG isn't supported for photos. Use PNG, JPEG, WebP, GIF or ICO.")
        return result
    opened = _open(data, result)
    if opened is None:
        return result
    image, _ = opened
    square = ImageOps.fit(image, (PHOTO_SIDE, PHOTO_SIDE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    square.save(out, "WEBP", quality=85, method=6)
    result.renditions.append(Rendition("photo", "image/webp", out.getvalue(), PHOTO_SIDE, PHOTO_SIDE))
    return result


# The instance's name where agents read about it. Text written for them says {{app}} where it means this instance, and
# Duckbuild only where it means the product (a new version of Duckbuild), so an instance named Acme Data is Acme Data
# throughout its MCP server, tools and guides.

APP = "{{app}}"


def instance_name(conn: Any) -> str:
    row = conn.execute("select name from instance").fetchone()
    return row["name"] if row else "Duckbuild"


def named(value: Any, name: str) -> Any:
    """`value` with {{app}} replaced by the instance's name, in every string of a dict or list."""
    if isinstance(value, str):
        return value.replace(APP, name)
    if isinstance(value, dict):
        return {k: named(v, name) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [named(v, name) for v in value]
    return value


def server_slug(name: str) -> str:
    """The instance's name as a name for its MCP server in a client's config, such as `claude mcp add acme-data`:
    lowercase ASCII letters and digits, with hyphens between words."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-") or "duckbuild"
