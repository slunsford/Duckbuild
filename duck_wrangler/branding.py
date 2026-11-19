"""Validate and convert uploaded branding images.

Raster uploads are decoded and re-encoded, so what's stored and served is a clean PNG: no metadata, no
trailing bytes, and a bounded size. A logo may also be an SVG, checked for anything that could run.
"""

import io
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_SVG_BYTES = 256 * 1024
MAX_SIDE = 4096
RASTER_FORMATS = {"PNG": "PNG", "JPEG": "JPEG", "WEBP": "WebP", "GIF": "GIF", "ICO": "ICO"}
LOGO_MAX = (640, 256)  # Shown at 1.75rem tall; this leaves room for 4x screens.
FAVICON_MIN = 32
TOUCH_SIZE = 180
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
    """The result of validating an upload: errors reject it, warnings are shown for the admin to weigh."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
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
    result.facts.append(f"{RASTER_FORMATS[fmt]}, {image.width}×{image.height}px, {len(data) / 1024:.0f} KB")
    return image, fmt


def check_svg(data: bytes, result: Checked) -> bool:
    if len(data) > MAX_SVG_BYTES:
        result.errors.append(f"The SVG is {len(data) / 1024:.0f} KB; the limit is 256 KB.")
        return False
    if re.search(rb"<!(DOCTYPE|ENTITY)", data, re.I):
        result.errors.append("The SVG has a DOCTYPE or entity declaration, which isn't allowed.")
        return False
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        result.errors.append("That isn't a readable SVG.")
        return False
    if root.tag.split("}")[-1] != "svg":
        result.errors.append("That isn't an SVG.")
        return False
    for el in root.iter():
        name = el.tag.split("}")[-1].lower()
        if name in {"script", "foreignobject", "iframe", "embed", "object"}:
            result.errors.append(f"The SVG contains a <{name}> element, which isn't allowed.")
            return False
        for attr, value in el.attrib.items():
            attr = attr.split("}")[-1].lower()
            if attr.startswith("on"):
                result.errors.append("The SVG has event handler attributes, which aren't allowed.")
                return False
            if attr == "href" and not value.startswith("#") and not value.startswith("data:image/"):
                result.errors.append("The SVG links to something outside itself, which isn't allowed.")
                return False
    result.facts.append(f"SVG, {len(data) / 1024:.0f} KB")
    return True


def check_logo(data: bytes) -> Checked:
    result = Checked()
    if data.lstrip()[:1] == b"<":
        if check_svg(data, result):
            result.renditions.append(Rendition("logo", "image/svg+xml", data, 0, 0))
        return result
    opened = _open(data, result)
    if opened is None:
        return result
    image, _ = opened
    if image.height < 48:
        result.warnings.append("The logo is under 48px tall and may look soft on high-density screens.")
    if image.width / image.height > 6:
        result.warnings.append("The logo is very wide; the header shows it 1.75rem tall.")
    image.thumbnail(LOGO_MAX, Image.Resampling.LANCZOS)
    result.renditions.append(Rendition("logo", "image/png", _png(image), image.width, image.height))
    return result


def check_favicon(data: bytes) -> Checked:
    """Validate the source image and make the sizes browsers ask for from it."""
    result = Checked()
    opened = _open(data, result)
    if opened is None:
        return result
    image, _ = opened
    side = min(image.size)
    if side < FAVICON_MIN:
        result.errors.append(
            f"The image is {image.width}×{image.height}; use one at least {FAVICON_MIN}px on each side."
        )
        return result
    if image.width != image.height:
        result.warnings.append("The image isn't square, so it is centered on a transparent square.")
    if side < TOUCH_SIZE:
        result.warnings.append(
            f"The image is under {TOUCH_SIZE}px, so the touch icon is scaled up and may look soft."
        )
    elif side < 512:
        result.warnings.append("Use at least 512×512 to keep the icons sharp on every device.")

    edge = max(image.size)
    square = Image.new("RGBA", (edge, edge), (0, 0, 0, 0))
    square.paste(image, ((edge - image.width) // 2, (edge - image.height) // 2))

    def scaled(size: int) -> Image.Image:
        return square.resize((size, size), Image.Resampling.LANCZOS)

    png32 = scaled(32)
    result.renditions.append(Rendition("favicon_png", "image/png", _png(png32), 32, 32))

    ico = io.BytesIO()
    scaled(256).save(ico, "ICO", sizes=ICO_SIZES)
    result.renditions.append(Rendition("favicon_ico", "image/x-icon", ico.getvalue(), 48, 48))

    # iOS draws a transparent touch icon on black, so this one is flattened onto white.
    touch = Image.new("RGBA", (TOUCH_SIZE, TOUCH_SIZE), (255, 255, 255, 255))
    touch.alpha_composite(scaled(TOUCH_SIZE))
    result.renditions.append(
        Rendition("touch_icon", "image/png", _png(touch.convert("RGB")), TOUCH_SIZE, TOUCH_SIZE)
    )
    # The source itself, kept at a bounded size so the review page and a later re-derive have it.
    source = square if edge <= 1024 else square.resize((1024, 1024), Image.Resampling.LANCZOS)
    result.renditions.append(Rendition("favicon", "image/png", _png(source), source.width, source.height))
    result.facts.append("Makes a 32px favicon, a multi-size .ico (16, 32, 48px) and a 180px touch icon.")
    return result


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
