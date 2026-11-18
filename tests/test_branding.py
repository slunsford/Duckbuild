import io

from PIL import Image

from duck_wrangler import branding


def png(size=(600, 600), color=(200, 30, 30, 255)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


def test_favicon_makes_the_sizes_browsers_ask_for():
    result = branding.check_favicon(png((600, 400)))
    assert result.ok
    kinds = {r.kind: r for r in result.renditions}
    assert (kinds["favicon_png"].width, kinds["touch_icon"].width) == (32, 180)
    ico = Image.open(io.BytesIO(kinds["favicon_ico"].data))
    assert ico.format == "ICO" and {(16, 16), (32, 32), (48, 48)} <= set(ico.info["sizes"])
    touch = Image.open(io.BytesIO(kinds["touch_icon"].data))
    assert touch.mode == "RGB" and touch.size == (180, 180)
    assert any("isn't square" in w for w in result.warnings)


def test_favicon_rejects_what_is_not_usable():
    assert not branding.check_favicon(b"").ok
    assert not branding.check_favicon(b"not an image").ok
    assert not branding.check_favicon(png((16, 16))).ok
    assert any("under 180px" in w for w in branding.check_favicon(png((64, 64))).warnings)


def test_logo_is_reencoded_and_svg_is_checked():
    big = branding.check_logo(png((2000, 800)))
    assert big.ok and big.renditions[0].width <= 640 and big.renditions[0].height <= 256
    ok = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><rect width="1" height="1"/></svg>'
    assert branding.check_logo(ok).ok
    bad = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    assert not branding.check_logo(bad).ok
    assert not branding.check_logo(b'<svg xmlns="http://www.w3.org/2000/svg" onload="x()"/>').ok


def test_upload_is_held_until_applied(admin):
    browser, _ = admin
    bad = browser.post("/admin/branding/favicon/upload", files={"file": ("x.png", b"nope", "image/png")})
    assert bad.status_code == 422 and "read" in bad.text

    files = {"file": ("icon.png", png(), "image/png")}
    assert (
        browser.post("/admin/branding/favicon/upload", files=files, follow_redirects=False).status_code == 303
    )
    page = browser.get("/admin/branding").text
    assert "Review the new favicon" in page and "Use this favicon" in page
    assert browser.get("/brand/favicon.png").status_code == 404  # Not live yet.
    assert (
        browser.get("/admin/branding/favicon/pending?size=touch_icon").headers["content-type"] == "image/png"
    )

    browser.post("/admin/branding/favicon/apply")
    assert browser.get("/brand/favicon.ico").headers["content-type"] == "image/x-icon"
    assert browser.get("/apple-touch-icon.png").status_code == 200
    head = browser.get("/environments").text
    assert 'rel="apple-touch-icon"' in head and "/brand/favicon.png?v=" in head

    browser.post("/admin/branding/favicon/remove")
    assert browser.get("/favicon.ico").status_code == 404


def test_logo_upload_can_be_discarded_or_applied(admin):
    browser, _ = admin
    files = {"file": ("l.png", png((300, 100)), "image/png")}
    browser.post("/admin/branding/logo/upload", files=files)
    browser.post("/admin/branding/logo/discard")
    assert "Review the new logo" not in browser.get("/admin/branding").text
    browser.post("/admin/branding/logo/upload", files=files)
    browser.post("/admin/branding/logo/apply")
    assert browser.get("/brand/logo").headers["content-type"] == "image/png"
    assert 'class="brand-logo" src="/brand/logo?v=' in browser.get("/environments").text
