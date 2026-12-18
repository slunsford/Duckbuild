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
    assert result.ok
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


def test_an_og_image_is_checked_and_scaled_to_what_previews_use():
    large = branding.check_og_image(png((2400, 1260)))
    image = large.renditions[0]
    assert (image.content_type, image.width, image.height) == ("image/jpeg", 1200, 630)
    assert not branding.check_og_image(png((400, 210))).ok
    assert not branding.check_og_image(b"<svg/>").ok


def test_images_that_are_not_ideal_have_warnings():
    assert not branding.image_warnings("icon", 512, 512) and not branding.image_warnings(
        "og_image", 1200, 630
    )
    assert "isn't square" in branding.image_warnings("icon", 600, 400)[0]
    assert "smaller than 512×512" in branding.image_warnings("icon", 64, 64)[0]
    assert "crop" in branding.image_warnings("og_image", 1200, 1200)[0]
    assert "soft" in branding.image_warnings("og_image", 800, 420)[0]


def linked_icons(browser) -> list[str]:
    head = browser.get("/environments").text.split("</head>")[0]
    linked = re.findall(r'<link rel="(?:icon|apple-touch-icon)" href="([^"]+)"', head)
    icons = browser.get("/manifest.webmanifest").json()["icons"]
    assert len(linked) == 4 and [i["purpose"] for i in icons] == ["any", "any", "maskable"]
    return sorted({*linked, *(i["src"] for i in icons)})


def test_an_uploaded_icon_replaces_the_default_everywhere(admin):
    browser, _ = admin
    default = {url: browser.get(url) for url in linked_icons(browser)}
    assert all(r.status_code == 200 for r in default.values())
    assert "Remove Icon" not in browser.get("/admin/branding").text

    bad = browser.post("/admin/branding/icon/upload", files={"file": ("x.png", b"nope", "image/png")})
    assert bad.status_code == 422 and "read" in bad.text

    browser.post("/admin/branding/icon/upload", files={"file": ("icon.png", png((600, 400)), "image/png")})
    page = browser.get("/admin/branding").text
    assert "Remove Icon" in page and "isn&#39;t square" in page
    uploaded = linked_icons(browser)
    assert not set(uploaded) & set(default)
    for url, before in zip(uploaded, default.values(), strict=True):
        assert browser.get(url).content != before.content
    assert browser.get("/favicon.ico").headers["content-type"] == "image/x-icon"
    assert browser.get("/apple-touch-icon.png").status_code == 200

    browser.post("/admin/branding/icon/remove")
    assert linked_icons(browser) == list(default)


def test_a_built_in_icon_can_be_picked(admin, sql):
    browser, _ = admin

    def picked() -> list[str]:
        page = browser.get("/admin/branding").text
        assert "Remove Icon" not in page  # Only an uploaded one is removed; these are swapped for each other.
        return re.findall(r'value="(\w+)" title="[^"]+" aria-label="[^"]+" aria-pressed="true"', page)

    assert picked() == ["yellow"]
    default = browser.get("/brand/icon.png").content
    browser.post("/admin/branding/icon/pick", data={"icon": "mallard"})
    assert picked() == ["mallard"] and browser.get("/brand/icon.png").content != default
    # It's kept by name, not copied, so a redrawn duck shows up without picking it again.
    assert sql.execute("select built_in_icon from instance").fetchone() == {"built_in_icon": "mallard"}
    assert not sql.execute("select 1 from brand_images where kind = 'icon'").fetchall()
    # The mallard brings a deep green as the accent color, and the page is drawn again in it.
    assert sql.execute("select accent_color from instance").fetchone() == {"accent_color": "#0c5234"}
    sql.execute("update instance set accent_color = '#0b6a94'")
    picking = browser.post(
        "/admin/branding/icon/pick", data={"icon": "mallard"}, headers={"HX-Request": "true"}
    )
    assert picking.headers["HX-Refresh"] == "true"
    assert 'data-default="#0c5234" hidden' in browser.get("/admin/branding").text  # Reset goes to the green.
    browser.post("/admin/branding/icon/pick", data={"icon": "yellow"})
    assert picked() == ["yellow"] and browser.get("/brand/icon.png").content == default
    # Another duck takes the mallard's green back to the default.
    assert sql.execute("select accent_color from instance").fetchone() == {"accent_color": "#0b6a94"}
    # An accent set by hand is kept, whichever duck is picked.
    sql.execute("update instance set accent_color = '#ff6600'")
    for icon in ("mallard", "white"):
        browser.post("/admin/branding/icon/pick", data={"icon": icon})
        assert sql.execute("select accent_color from instance").fetchone() == {"accent_color": "#ff6600"}
    assert browser.post("/admin/branding/icon/pick", data={"icon": "goose"}).status_code == 404


def test_a_shared_link_previews_with_the_og_image(app, admin):
    browser, _ = admin

    def preview() -> dict[str, str]:
        page = app.browser().get("/runs?status=failed").text  # Signed out, as the site reading it is.
        return dict(re.findall(r'<meta (?:property|name)="((?:og|twitter):[^"]+)" content="([^"]*)"', page))

    plain = preview()
    made = app.browser().get(plain["og:image"])
    assert Image.open(io.BytesIO(made.content)).size == (1200, 630)
    assert plain["og:title"] == plain["og:site_name"] == "Duckbuild" and plain["og:description"]
    assert plain["og:url"] == "http://testserver/runs?status=failed"

    # It's made from the icon, name and accent color, so changing one changes it, and its URL with it.
    changes = [
        ("/admin/branding", {"name": "Acme"}),
        ("/admin/branding/accent", {"accent_color": "#ff6600"}),
        ("/admin/branding/icon/pick", {"icon": "mallard"}),
    ]
    seen = {plain["og:image"]: made.content}
    for url, data in changes:
        browser.post(url, data=data)
        image_url = preview()["og:image"]
        seen[image_url] = app.browser().get(image_url).content
    assert len(seen) == len(set(seen.values())) == 4

    files = {"file": ("og.png", png((1200, 630)), "image/png")}
    browser.post("/admin/branding/og_image/upload", files=files)

    tags = preview()
    assert (tags["og:image:width"], tags["og:image:height"]) == ("1200", "630")
    assert tags["twitter:card"] == "summary_large_image"
    image = app.browser().get(tags["og:image"])
    assert image.headers["content-type"] == tags["og:image:type"] == "image/jpeg"


def test_the_default_og_image_fits_any_name():
    _, short = branding._wordmark("Acme", 720)
    lines, font = branding._wordmark("The Extremely Long Company Name Analytics Platform", 720)
    assert short.size == 128 and 1 < len(lines) <= 3 and all(font.getlength(line) <= 720 for line in lines)
    assert branding._wordmark("W" * 60, 720)[0] == []
    assert branding._wordmark("Acme 🦆", 720)[0] == ["Acme"]
    assert branding._wordmark("株式会社", 720)[0] == []  # Not in the font, so it's the icon alone.
    assert branding.default_og_image(branding.DEFAULT_ICON.data, "株式会社", "#ffffff")


def test_what_others_see_is_named_for_the_instance():
    from duckbuild import ci, guides

    assert ci.check_name("Acme Data", "PR build") == "Acme Data: PR build"
    assert guides.change_comment("Acme Data", "a" * 40) == f"Published by Acme Data from {'a' * 12}"
    assert (
        guides.change_comment("Acme Data", "a" * 40, "v1.2")
        == f"Published by Acme Data from v1.2 ({'a' * 12})"
    )
    assert branding.server_slug("Acme Data") == "acme-data"
    assert branding.server_slug("Café Ops 2") == "cafe-ops-2"
    assert branding.server_slug("!!!") == "duckbuild"
