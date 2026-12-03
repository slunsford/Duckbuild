"""Validate and convert uploaded branding images.

Uploads are decoded and re-encoded, so what's stored and served is a clean image: no metadata, no trailing bytes,
and a bounded size.
"""

import io
from dataclasses import dataclass, field
from functools import lru_cache

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_SIDE = 4096
RASTER_FORMATS = {"PNG": "PNG", "JPEG": "JPEG", "WEBP": "WebP", "GIF": "GIF", "ICO": "ICO"}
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
    if abs(image.width / image.height / (width / height) - 1) > 0.03:
        result.warnings.append(f"The image isn't {width}×{height} or the same shape, so sites may crop it.")
    if image.width < width or image.height < height:
        result.warnings.append(f"The image is smaller than {width}×{height} and may look soft.")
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
    if image.width != image.height:
        result.warnings.append("The image isn't square, so it is centered on a transparent square.")
    if edge < ICON_IDEAL:
        result.warnings.append(
            f"The image is smaller than {ICON_IDEAL}×{ICON_IDEAL}, so larger icons may look soft."
        )
    image.thumbnail((ICON_MAX, ICON_MAX), Image.Resampling.LANCZOS)
    result.renditions.append(Rendition("icon", "image/png", _png(image), image.width, image.height))
    return result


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
