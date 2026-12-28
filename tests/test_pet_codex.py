"""V2 and V3 sprite transfers are short-lived capabilities, separate from saved designs."""
from datetime import datetime, timezone
from io import BytesIO
import re
from unittest.mock import Mock

from PIL import Image, PngImagePlugin
import pytest
from redis.exceptions import RedisError

from models import Pet, User
from routers import pet_codex
from test_pets import login, payload, set_plan

PNG = {"Content-Type": "image/png"}


def sheet(version=2):
    # Construct all 74 V2 or 77 V3 cells independently of the server's layout.
    counts = {
        2: (6, 8, 8, 4, 5, 8, 6, 6, 6, 8, 8),
        3: (4, 4, 4, 4, 4, 4, 4, 4, 4, 8, 8, 4, 4, 4, 4, 4, 4),
    }[version]
    image = Image.new("RGBA", (1536, 208 * len(counts)), (15, 29, 70, 0))
    for y, count in enumerate(counts):
        for x in range(count):
            image.paste((170, x, y, 191), (x * 192 + 8, y * 208 + 8, x * 192 + 24, y * 208 + 24))
    image.paste((30, 90, 200, 255), (1160, 8, 1176, 24))
    return image


def png(image):
    result = BytesIO()
    meta = PngImagePlugin.PngInfo()
    meta.add_text("title", "excluded metadata")
    image.save(result, format="PNG", pnginfo=meta)
    return result.getvalue()


@pytest.fixture(scope="module", params=[2, 3], ids=["v2", "v3"])
def atlas(request):
    return png(sheet(request.param))


@pytest.fixture
def cache(monkeypatch):
    blobs = {}

    def store(script, keys, index, key, capacity, ttl, webp):
        assert script == pet_codex.STORE_TRANSFER and keys == 2
        assert index == "{pet-codex}:active" and ttl == 600
        if len(blobs) >= capacity or key in blobs:
            return 0
        blobs[key] = webp
        return 1

    connection = Mock()
    connection.eval.side_effect = store
    connection.get.side_effect = blobs.get
    monkeypatch.setattr(pet_codex, "redis_conn", connection)
    return blobs


def issue(client, path, atlas):
    resp = client.post(path + "?revision=1", content=atlas, headers=PNG)
    assert resp.status_code == 201, resp.text
    assert "no-store" in resp.headers["Cache-Control"]
    result = resp.json()
    assert set(result) == {"expires_in", "token"} and result["expires_in"] == 600
    assert re.fullmatch("[a-f0-9]{32}", result["token"])
    return path + "/" + result["token"] + ".webp"


def create(client, **fields):
    record = client.post("/api/pets", json={**payload(), **fields})
    assert record.status_code == 201, record.text
    return "/api/pets/" + record.json()["id"] + "/codex"


def test_public_preview_and_install(client, login, atlas, cache):
    path = create(client, is_public=True)
    other = create(client, is_public=True)
    login(None)
    url = issue(client, path, atlas)
    distinct = issue(client, path, atlas)
    assert url != distinct and len(cache) == 2
    assert client.get(url.replace(path, other)).status_code == 404
    assert client.get(path + "/invalid.webp").status_code == 404
    preview = client.get(url)
    assert preview.status_code == 200 and preview.headers["Content-Type"] == "image/webp"
    assert preview.headers["X-Content-Type-Options"] == "nosniff"
    assert "no-store" in preview.headers["Cache-Control"]
    assert preview.content[12:16] == b"VP8L" and b"excluded metadata" not in preview.content
    assert client.get("/skin" + url).content == preview.content
    with Image.open(BytesIO(atlas)) as original, Image.open(BytesIO(preview.content)) as result:
        assert result.size == original.size and result.n_frames == 1
        assert result.getpixel((0, 0)) == (0, 0, 0, 0)
        assert result.getpixel((8, 8)) == (170, 0, 0, 191)
        assert result.getpixel((1160, 8)) == (30, 90, 200, 255)
        if original.height == 3536:
            for row in range(11, 17):
                assert result.getpixel((3 * 192 + 8, row * 208 + 8)) == (170, 3, row, 191)
                assert result.getpixel((4 * 192 + 8, row * 208 + 8)) == (0, 0, 0, 0)
    cache.clear()  # Redis expired the keys.
    assert client.get(url).status_code == 404


def test_owner_only_private_and_unlicensed(client, login, db, cache, atlas):
    set_plan(db, db.get(User, "A"), "active")
    private = create(client, is_public=False)
    legacy = create(client)
    url = issue(client, private, atlas)
    issue(client, legacy, atlas)
    for user in ["B", None]:
        login(user)
        for path, status in ((private, 404), (legacy, 403)):
            assert client.post(path + "?revision=1", headers=PNG, content=atlas).status_code == status
        assert client.get(url).status_code == 200
        assert client.get(private.removesuffix("/codex")).status_code == 404
    assert len(cache) == 2


@pytest.mark.parametrize("change", ["edit", "hide", "revoke", "freeze", "delete"])
def test_revocation(client, login, db, cache, change, atlas):
    path = create(client, is_public=True)
    login(None)
    url = issue(client, path, atlas)
    pet = db.query(Pet).one()
    if change == "edit":
        pet.revision += 1
    elif change == "hide":
        pet.is_public = False
    elif change == "revoke":
        pet.public_license = None
    elif change == "freeze":
        db.get(User, "A").deletion_frozen_at = datetime.now(timezone.utc)
    else:
        db.delete(pet)
    db.commit()
    assert cache and client.get(url).status_code == 404
    response = client.post(path + "?revision=1", content=atlas, headers=PNG)
    assert response.status_code == {"edit": 409, "revoke": 403}.get(change, 404)


def test_invalid_atlas(client, login, cache):
    path = create(client, is_public=True) + "?revision=1"
    atlas = png(sheet())
    assert client.post(path, content=atlas).status_code == 415
    missing = sheet()
    missing.paste((0, 0, 0, 0), (1160, 8, 1176, 24))
    residue = sheet()
    residue.putpixel((7 * 192, 10), (12, 1, 1, 1))
    opaque = sheet()
    opaque.paste((0, 5, 9, 255), (0, 0, 192, 208))
    animated = BytesIO()
    sheet().save(animated, format="PNG", save_all=True, append_images=[missing])
    for invalid in (b"not an image", atlas[:-10], png(missing), png(residue), png(opaque),
                    png(sheet().crop((0, 0, 1536, 1872))), png(sheet().convert("RGB")), animated.getvalue()):
        response = client.post(path, headers=PNG, content=invalid)
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == "invalid_codex_atlas"
    assert not cache


@pytest.mark.parametrize("row,column,used", [
    (0, 6, True), (0, 4, False), (1, 7, False), (9, 7, True), (10, 7, True),
    (11, 0, True), (16, 3, True), (16, 4, False),
])
def test_invalid_v3_cells(client, login, cache, row, column, used):
    path = create(client, is_public=True) + "?revision=1"
    image = sheet(3)
    x, y = column * 192, row * 208
    if used:
        image.paste((0, 0, 0, 0), (x, y, x + 192, y + 208))
    else:
        image.putpixel((x, y), (0, 0, 0, 1))
    response = client.post(path, headers=PNG, content=png(image))
    assert response.status_code == 422 and response.json()["detail"] == "invalid_codex_atlas"
    assert not cache


def test_transfers_preserve_both_layouts_for_one_revision(client, login, cache):
    path = create(client, is_public=True)
    v2 = issue(client, path, png(sheet(2)))
    v3 = issue(client, path, png(sheet(3)))
    assert v2 != v3 and len(cache) == 2
    for url, height in ((v2, 2288), (v3, 3536)):
        with Image.open(BytesIO(client.get(url).content)) as result:
            assert result.size == (1536, height)


def test_upload_limit_is_scoped(client, login, cache):
    path = create(client, is_public=True)
    large = b"x" * (2 * 1024 * 1024)
    for prefix in ["", "/skin"]:
        target = prefix + path + "?revision=1"
        assert client.post(target, content=large, headers=PNG).status_code == 422
        assert client.post(target, content=large + b"x", headers=PNG).status_code == 413
        assert client.post(target, content=iter([large, b"y"]), headers=PNG).status_code == 413
        assert client.put(target, content=large, headers=PNG).status_code == 413
        assert client.post(prefix + path + "-other", content=large, headers=PNG).status_code == 413


def test_capacity_and_backend_errors(client, login, cache, atlas, monkeypatch):
    path = create(client, is_public=True)
    monkeypatch.setattr(pet_codex, "MAX_TRANSFERS", 1)
    url = issue(client, path, atlas)
    assert client.post(path + "?revision=1", content=atlas, headers=PNG).status_code == 429
    assert client.get(url).status_code == 200
    pet_codex.redis_conn.eval.side_effect = RedisError()
    pet_codex.redis_conn.get.side_effect = RedisError()
    assert client.post(path + "?revision=1", content=atlas, headers=PNG).status_code == 503
    assert client.get(url).status_code == 503


def test_access_logs_hide_download_capabilities():
    import logging
    from http_middleware import log_path, redact_codex_access_log
    token = "a2" * 16
    path = f"/skin/api/pets/abcdefgh12345678/codex/{token}.webp"
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("local", "GET", path, "1.1", 200), None)
    assert redact_codex_access_log(record)
    assert token not in record.getMessage() and token not in log_path(path)
    assert log_path("/api/pets/abcdefgh12345678") == "/api/pets/abcdefgh12345678"


def test_shared_middleware_limit():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from http_middleware import limit_upload_size
    app = FastAPI()
    app.middleware("http")(limit_upload_size)
    path = "/api/pets/abcdefgh12345678/codex"
    with TestClient(app) as client:
        body = b"x" * (2 * 1024 * 1024)
        # No route here, so accepted bodies reach the 404 handler.
        assert client.post(path, content=body).status_code == 404
        assert client.post(path, content=body + b"x").status_code == 413
        assert client.post(path + "-other", content=body).status_code == 413
