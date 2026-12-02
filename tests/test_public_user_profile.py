import pytest

import auth
from auth import get_current_user
from main import app
from models import GenerationLog, User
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
    saved = client.post(profile_path, headers=headers, json={"username": "  Pixel  ", "avatar_source": "google"})
    assert saved.status_code == 200
    assert saved.json()["profile_setup_completed"] is True
    assert client.get(public_path, headers=headers).json()["picture"] == google_picture

    log = GenerationLog(user_id=account["id"], mode="edit", result="generations/public.png", is_public=True)
    db.add(log)
    db.commit()
    skin_path = "/api/users/me/minecraft_skin"
    assert client.post(skin_path, headers=headers, json={"skin_url": log.result}).status_code == 200
    public = client.get(public_path, headers=headers).json()
    assert public["skin_url"] == log.result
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
    db.commit()
    assert client.get("/api/discovery").json()[0]["creator"]["avatar_url"] == signed_in.picture
    signed_in.skin_url = "generations/public.png"
    db.commit()
    assert client.get("/api/discovery").json()[0]["creator"]["avatar_url"] is None
