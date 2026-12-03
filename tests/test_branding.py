import io
import re

from PIL import Image

from duckbuild import branding


def png(size=(600, 600), color=(200, 30, 30, 255)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


def opened(source: bytes, name: str) -> Image.Image:
    return Image.open(io.BytesIO(branding.icon_file(source, name)[1]))


def test_an_icon_makes_the_sizes_each_platform_asks_for():
    result = branding.check_icon(png((600, 400)))
    assert result.ok and any("isn't square" in w for w in result.warnings)
    source = result.renditions[0].data
    for name, side in branding.ICON_FILES.items():
        if name != "favicon.ico":
            assert opened(source, name).size == ((side or 600),) * 2
    ico = opened(source, "favicon.ico")
    assert ico.format == "ICO" and {(16, 16), (32, 32), (48, 48)} <= set(ico.info["sizes"])
    assert opened(source, "apple-touch-icon.png").mode == "RGB"


def test_the_maskable_icon_keeps_the_whole_icon_in_view():
    # One that fills its square is used as it is. One with a transparent edge is drawn smaller, on white.
    assert opened(png(), "icon-maskable-512.png").getpixel((2, 2)) == (200, 30, 30)
    padded = opened(png((600, 400)), "icon-maskable-512.png")
    assert padded.getpixel((2, 256)) == (255, 255, 255) and padded.getpixel((256, 256)) == (200, 30, 30)


def test_an_icon_that_is_not_usable_is_rejected():
    assert not branding.check_icon(b"").ok
    assert not branding.check_icon(b"not an image").ok
    assert not branding.check_icon(png((16, 16))).ok
    assert any("smaller than 512×512" in w for w in branding.check_icon(png((64, 64))).warnings)


def test_an_og_image_is_checked_and_scaled_to_what_previews_use():
    ideal = branding.check_og_image(png((1200, 630)))
    assert ideal.ok and not ideal.warnings
    large = branding.check_og_image(png((2400, 1260)))
    assert not large.warnings
    image = large.renditions[0]
    assert (image.content_type, image.width, image.height) == ("image/jpeg", 1200, 630)
    assert not branding.check_og_image(png((400, 210))).ok
    assert not branding.check_og_image(b"<svg/>").ok
    assert any("crop" in w for w in branding.check_og_image(png((1200, 1200))).warnings)
    assert any("soft" in w for w in branding.check_og_image(png((800, 420))).warnings)


def test_upload_is_held_until_applied(admin):
    browser, _ = admin
    bad = browser.post("/admin/branding/icon/upload", files={"file": ("x.png", b"nope", "image/png")})
    assert bad.status_code == 422 and "read" in bad.text

    files = {"file": ("icon.png", png(), "image/png")}
    assert browser.post("/admin/branding/icon/upload", files=files, follow_redirects=False).status_code == 303
    page = browser.get("/admin/branding").text
    assert "Review the new icon" in page and "Use this icon" in page
    assert browser.get("/brand/icon.png").status_code == 404  # Not live yet.
    assert browser.get("/manifest.webmanifest").json().get("icons") is None
    pending = browser.get("/admin/branding/icon/pending?name=apple-touch-icon.png")
    assert pending.headers["content-type"] == "image/png"

    browser.post("/admin/branding/icon/apply")
    assert browser.get("/favicon.ico").headers["content-type"] == "image/x-icon"
    assert browser.get("/apple-touch-icon.png").status_code == 200
    head = browser.get("/environments").text.split("</head>")[0]
    linked = re.findall(r'<link rel="(?:icon|apple-touch-icon)" href="([^"]+)"', head)
    icons = browser.get("/manifest.webmanifest").json()["icons"]
    assert len(linked) == 4 and [i["purpose"] for i in icons] == ["any", "any", "maskable"]
    for url in linked + [i["src"] for i in icons]:
        assert browser.get(url).status_code == 200, url

    browser.post("/admin/branding/icon/remove")
    assert browser.get("/favicon.ico").status_code == 404


def test_a_shared_link_previews_with_the_og_image(app, admin):
    browser, _ = admin

    def preview() -> dict[str, str]:
        page = app.browser().get("/runs?status=failed").text  # Signed out, as the site reading it is.
        return dict(re.findall(r'<meta (?:property|name)="((?:og|twitter):[^"]+)" content="([^"]*)"', page))

    plain = preview()
    assert "og:image" not in plain and plain["twitter:card"] == "summary"
    assert plain["og:title"] == plain["og:site_name"] == "Duckbuild" and plain["og:description"]
    assert plain["og:url"] == "http://testserver/runs?status=failed"

    files = {"file": ("og.png", png((1200, 630)), "image/png")}
    browser.post("/admin/branding/og_image/upload", files=files)
    browser.post("/admin/branding/og_image/discard")
    assert "Review the new OpenGraph Image" not in browser.get("/admin/branding").text
    browser.post("/admin/branding/og_image/upload", files=files)
    browser.post("/admin/branding/og_image/apply")

    tags = preview()
    assert (tags["og:image:width"], tags["og:image:height"]) == ("1200", "630")
    assert tags["twitter:card"] == "summary_large_image"
    image = app.browser().get(tags["og:image"])
    assert image.headers["content-type"] == tags["og:image:type"] == "image/jpeg"
