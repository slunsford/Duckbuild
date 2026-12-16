import io

from PIL import Image


def jpeg(width: int, height: int, color: tuple[int, int, int] = (200, 80, 40)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, "JPEG")
    return out.getvalue()


def upload(browser, data: bytes, name: str = "me.jpg"):
    return browser.post("/account/photo", files={"file": (name, data, "image/jpeg")}, follow_redirects=False)


def test_a_photo_is_cropped_square_and_shown(app, admin, sql):
    browser, _ = admin
    assert "avatar-large" in browser.get("/account").text

    assert upload(browser, jpeg(800, 500)).status_code == 303
    user = sql.execute("select id, photo_version from users").fetchone()
    assert user["photo_version"]
    stored = sql.execute("select content_type, data from user_photos").fetchone()
    assert stored["content_type"] == "image/webp"
    with Image.open(io.BytesIO(bytes(stored["data"]))) as image:
        assert image.size == (256, 256)

    url = f"/avatars/{user['id']}?v={user['photo_version']}"
    page = browser.get("/account").text
    assert f'<img src="{url}"' in page and "Change Photo" in page and "Remove Photo" in page
    assert "topbar-account" in page
    assert url in browser.get("/admin/users").text

    served = browser.get(url)
    assert served.status_code == 200 and served.headers["content-type"] == "image/webp"
    assert "private" in served.headers["cache-control"]
    # Only signed-in people can load it.
    assert app.browser().get(url, follow_redirects=False).status_code in (303, 401, 403)


def test_a_new_photo_gets_a_new_url_and_removing_it_goes_back_to_the_letter(app, admin, sql):
    browser, _ = admin
    upload(browser, jpeg(300, 300))
    first = sql.execute("select photo_version from users").fetchone()["photo_version"]
    out = io.BytesIO()
    Image.new("RGB", (300, 300), (10, 120, 200)).save(out, "PNG")
    browser.post("/account/photo", files={"file": ("me.png", out.getvalue(), "image/png")})
    assert sql.execute("select photo_version from users").fetchone()["photo_version"] not in (None, first)

    assert browser.post("/account/photo/remove", follow_redirects=False).status_code == 303
    assert sql.execute("select photo_version from users").fetchone()["photo_version"] is None
    assert sql.execute("select count(*) as n from user_photos").fetchone()["n"] == 0
    assert "/avatars/" not in browser.get("/account").text


def test_a_bad_file_is_refused(app, admin, sql):
    browser, _ = admin
    response = upload(browser, b"not an image", "notes.txt")
    assert response.status_code == 422
    assert "isn&#39;t an image" in response.text or "isn't an image" in response.text
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    assert upload(browser, svg, "me.svg").status_code == 422
    assert sql.execute("select photo_version from users").fetchone()["photo_version"] is None
