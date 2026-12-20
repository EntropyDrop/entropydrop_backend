import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pathlib import Path
from runpy import run_path

import auth
from auth import get_current_user
from main import app
from models import ForumComment, ForumPost, GenerationLog, User
from routers import generate


@pytest.fixture
def signed_in(db):
    viewer = User(id="viewer", email="viewer@example.test", username="Viewer", terms_agreed=True)
    owner = User(
        id="owner", email="private@example.test", username="Collection Owner",
        picture="https://cdn.example.test/avatar.png", skin_url="https://cdn.example.test/skin.png",
        google_id="private-google-id", google_name="Private Google Name", credits=123, terms_agreed=True,
    )
    db.add_all([viewer, owner])
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: viewer
    yield owner
    app.dependency_overrides.pop(get_current_user, None)


def test_profile_returns_only_public_identity(client, signed_in):
    response = client.get("/api/users/owner/profile")
    assert response.status_code == 200
    assert response.json() == {
        "id": "owner", "username": "Collection Owner",
        "picture": None,
        "skin_url": "https://cdn.example.test/skin.png",
    }


def test_profile_supports_users_without_creations_or_avatar(client, db, signed_in):
    signed_in.username = None
    signed_in.picture = None
    signed_in.skin_url = None
    db.commit()
    response = client.get("/api/users/owner/profile")
    assert response.status_code == 200
    assert response.json() == {"id": "owner", "username": None, "picture": None, "skin_url": None}


def test_unknown_profile_returns_not_found(client, signed_in):
    assert client.get("/api/users/missing/profile").status_code == 404


def test_profile_requires_login(client):
    assert client.get("/api/users/owner/profile").status_code == 401


def test_google_signup_keeps_unconfirmed_data_private(client, db, monkeypatch):
    google_picture = "https://cdn.example.test/google.png"
    monkeypatch.setattr(auth, "verify_google_token", lambda token: {
        "email": "new@example.test", "sub": "google-account", "email_verified": True,
        "name": "Google Name", "picture": google_picture,
    })
    response = client.post("/api/auth/google", json={"token": "test"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    account = response.json()["user"]
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert account["profile_setup_completed"] is False
    assert account["username"] is None
    assert account["avatar_source"] == "default"
    assert account["google_name"] == "Google Name"
    assert account["picture"] == google_picture

    public_path = f"/api/users/{account['id']}/profile"
    profile_path = "/api/users/me/profile"
    assert client.get(public_path, headers=headers).json() == {
        "id": account["id"], "username": None, "picture": None, "skin_url": None,
    }
    assert client.post(profile_path, headers=headers, json={"username": "  ", "avatar_source": "google"}).status_code == 422
    assert client.post(profile_path, headers=headers, json={"username": "Pixel", "avatar_source": "custom"}).status_code == 422
    missing_confirmation = client.post(profile_path, headers=headers, json={"username": "Pixel", "avatar_source": "google"})
    assert missing_confirmation.json()["detail"]["code"] == "GOOGLE_AVATAR_CONFIRMATION_REQUIRED"
    saved = client.post(profile_path, headers=headers, json={
        "username": "  Pixel  ", "avatar_source": "google", "google_picture": google_picture,
    })
    assert saved.status_code == 200
    assert saved.headers["cache-control"] == "private, no-store"
    assert saved.json()["profile_setup_completed"] is True
    assert client.get(public_path, headers=headers).json()["picture"] == google_picture

    log = GenerationLog(user_id=account["id"], mode="edit", result="generations/public.png", is_public=True)
    db.add(log)
    db.commit()
    skin_path = "/api/users/me/minecraft_skin"
    assert client.post(skin_path, headers=headers, json={"skin_url": log.result}).status_code == 200
    public = client.get(public_path, headers=headers).json()
    from s3_utils import get_cdn_url
    assert public["skin_url"] == get_cdn_url(log.result)
    assert public["picture"] is None
    assert client.post(skin_path, headers=headers, json={"skin_url": None}).json()["avatar_source"] == "google"
    assert client.get(public_path, headers=headers).json()["picture"] == google_picture

    assert client.post(profile_path, headers=headers, json={"username": "Pixel", "avatar_source": "default"}).status_code == 200
    assert client.get(public_path, headers=headers).json()["picture"] is None
    returning = client.post("/api/auth/google", json={"token": "test"}).json()["user"]
    assert returning["username"] == "Pixel"
    assert returning["profile_setup_completed"] is True
    assert returning["avatar_source"] == "default"


def test_discovery_never_uses_cached_account_photo(client, db, signed_in, monkeypatch):
    monkeypatch.setattr(generate, "get_discovery_cache_items", lambda: [
        {"id": "cached-skin", "creator": {"id": signed_in.id, "avatar_url": signed_in.picture}},
    ])
    signed_in.skin_url = None
    db.commit()
    assert client.get("/api/discovery").json()[0]["creator"]["avatar_url"] is None
    signed_in.avatar_source = "google"
    signed_in.confirmed_google_picture = signed_in.picture
    db.commit()
    assert client.get("/api/discovery").json()[0]["creator"]["avatar_url"] == signed_in.picture
    signed_in.skin_url = "generations/public.png"
    db.commit()
    assert client.get("/api/discovery").json()[0]["creator"]["avatar_url"] is None


@pytest.mark.parametrize("prefix", ["", "/skin"])
def test_own_profile_is_private_and_not_cacheable(client, db, prefix):
    owner = User(id="owner", email="owner@example.test", username="Old Google name", picture="https://example.test/photo.png",
                 google_name="Old Google name", google_id="owner-google-id", profile_setup_completed=False)
    viewer = User(id="viewer", email="viewer@example.test", username="Viewer")
    db.add_all([owner, viewer])
    db.commit()
    headers = {"Authorization": f"Bearer {auth.create_access_token({'sub': owner.id})}"}
    viewer_headers = {"Authorization": f"Bearer {auth.create_access_token({'sub': viewer.id})}"}
    me = client.get(prefix + "/api/users/me", headers=headers)
    assert me.status_code == 200
    assert me.headers["cache-control"] == "private, no-store"
    assert me.json()["google_name"] == owner.google_name
    assert me.json()["picture"] == owner.picture
    assert client.get(prefix + "/api/users/me").status_code == 401
    public = client.get(prefix + "/api/users/owner/profile", headers=viewer_headers)
    assert public.json() == {"id": "owner", "username": None, "picture": None, "skin_url": None}


def test_legacy_name_is_hidden_across_public_surfaces_until_confirmation(client, db, monkeypatch):
    name = "Inherited Google name"
    owner = User(id="owner", email="owner@example.test", username=name, google_id="owner-google-id",
                 profile_setup_completed=False)
    db.add(owner)
    db.flush()
    post = ForumPost(id="legacy-post", user_id=owner.id, title="Public post", content="Post", category="discussions")
    db.add_all([
        post, ForumComment(post_id=post.id, user_id=owner.id, content="Comment"),
        GenerationLog(id="legacy-skin", user_id=owner.id, mode="edit", is_public=True, result="generations/public.png", status="success"),
    ])
    db.commit()
    monkeypatch.setattr(generate, "get_discovery_cache_items", lambda: [
        {"id": "legacy-skin", "creator": {"id": owner.id, "username": name}},
    ])
    paths = ["/api/discovery", "/api/discovery/search", "/api/logs/legacy-skin", "/api/forum/posts",
             "/api/forum/posts/legacy-post", "/api/forum/posts/legacy-post/comments"]
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert name not in response.text
    headers = {"Authorization": f"Bearer {auth.create_access_token({'sub': owner.id})}"}
    response = client.post("/api/users/me/profile", headers=headers, json={"username": "Public alias", "avatar_source": "default"})
    assert response.status_code == 200
    for path in paths:
        assert "Public alias" in client.get(path).text


def test_private_google_photo_updates_without_replacing_confirmed_public_photo(client, db, monkeypatch):
    original = "https://example.test/approved.png"
    replacement = "https://example.test/current.png"
    owner = User(id="owner", email="owner@example.test", google_id="owner-google-id", username="Public",
                 picture=original, avatar_source="google", confirmed_google_picture=original)
    db.add(owner)
    db.commit()
    monkeypatch.setattr(auth, "verify_google_token", lambda token: {
        "email": owner.email, "sub": owner.google_id, "email_verified": True, "name": "Google name", "picture": replacement,
    })
    login = client.post("/api/auth/google", json={"token": "test"})
    assert login.status_code == 200
    assert login.json()["user"]["picture"] == replacement
    public, update = "/api/users/owner/profile", "/api/users/me/profile"
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    data = {"username": "Edited nickname", "avatar_source": "google"}
    assert client.get(public, headers=headers).json()["picture"] == original
    assert client.post(update, headers=headers, json=data).status_code == 200
    assert client.get(public, headers=headers).json()["picture"] == original
    stale = client.post(update, headers=headers, json={**data, "google_picture": original})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "GOOGLE_AVATAR_CHANGED"
    assert client.post(update, headers=headers, json={**data, "google_picture": replacement}).status_code == 200
    assert client.get(public, headers=headers).json()["picture"] == replacement


def test_migration_keeps_existing_nicknames_and_requires_google_reconfirmation():
    migrate = run_path(str(Path(__file__).resolve().parents[1] / "alembic/versions/f27a14d3e086_confirm_public_profile_details.py"))
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE users (username TEXT, picture TEXT, google_id TEXT, avatar_source TEXT, profile_setup_completed BOOLEAN)")
        connection.exec_driver_sql("INSERT INTO users VALUES ('Old name', 'old.png', 'google', 'google', TRUE), ('Regular', NULL, NULL, 'default', TRUE)")
        with Operations.context(MigrationContext.configure(connection)):
            migrate["upgrade"]()
        assert connection.exec_driver_sql("SELECT username, avatar_source, profile_setup_completed, confirmed_google_picture FROM users ORDER BY username").all() == [
            ("Old name", "default", 0, None), ("Regular", "default", 1, None),
        ]
    engine.dispose()
