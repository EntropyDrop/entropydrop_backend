from copy import deepcopy
from datetime import datetime, timezone

import pytest
import auth
from config import settings
from main import app
from models import User, Pet, PetLike

CAT = dict(preset="orange-tabby", ears="pointed", body="sleek", tail="high", muzzle="regular",
           coat="#de8139", accent="#fefefe", pattern="tabby", eyes="odd", accessory="bell",
           accessoryColor="#de2c17", legScale=100, bodyScale=105)
DOG = dict(CAT, preset="corgi", ears="upright", body="long", tail="stub", head="standard",
           fur="smooth", trim="#fbfbfb", pattern="bicolor", eyes="#161212", nose="#101010",
           eyeMode="same", leftEye="#204971", accessory="none", marks={"paint1": "#e1961b"},
           markingMap={"face": ["..1..."] * 5, "snout": ["A.C"] * 3})


def payload(name="蜜柑", species="cat"):
    return {"name": name, "species": species, "config": deepcopy(CAT if species == "cat" else DOG), "schema_version": 1}


@pytest.fixture
def login(db, monkeypatch):
    monkeypatch.setattr(settings, "PET_LIMIT", 30)
    monkeypatch.setattr(settings, "PET_PUBLIC_LIMIT", 10)
    for key, name in [("A", "Alice"), ("B", "Bobby")]:
        db.add(User(id=key, email=key + "@example.invalid", username=name, google_name="secret", terms_agreed=True))
    db.commit()

    def switch(key):
        for dependency in (auth.get_current_user, auth.get_current_user_optional):
            if key:
                app.dependency_overrides[dependency] = lambda: db.get(User, key)
            else:
                app.dependency_overrides.pop(dependency, None)
    switch("A")
    yield switch
    switch(None)


def test_guest_access(client, db):
    assert client.get("/api/pets").json()["items"] == []
    assert client.get("/api/pets?scope=mine").status_code == 401
    assert client.get("/api/pets?scope=liked").status_code == 401
    assert client.post("/api/pets", json=payload()).status_code == 401


def test_private_public_like_and_deletion(client, db, login):
    create = client.post("/api/pets", json=payload("  蜜柑  "))
    assert create.status_code == 201, create.text
    item = create.json()
    path = "/api/pets/" + item["id"]
    assert item["name"] == "蜜柑" and not item["is_public"] and item["config"] == CAT
    assert client.get("/api/pets").json()["total"] == 0
    mine = client.get("/api/pets?scope=mine")
    assert "no-store" in mine.headers["cache-control"]
    assert mine.json()["usage"] == {"limit": 30, "public_limit": 10, "total": 1, "public": 0}
    for user in [None, "B"]:
        login(user)
        assert client.get(path).status_code == 404
    assert client.patch(path, json={"name": "stolen", "revision": 1}).status_code == 404
    assert client.delete(path + "?revision=1").status_code == 404
    assert client.put(path + "/like", json={"liked": True}).status_code == 404
    assert client.get("/api/pets?scope=mine").json()["total"] == 0
    login("A")
    published = client.patch(path, json={"revision": 1, "is_public": True}).json()
    assert published["revision"] == 2
    assert client.put(path + "/like", json={"liked": True}).status_code == 403
    login(None)
    data = client.get("/skin/api/pets?species=cat&q=alice")
    assert data.json()["items"][0]["creator"] == "Alice" and "secret" not in data.text and "@" not in data.text
    assert not data.json()["items"][0]["is_mine"] and not data.json()["usage"]
    assert client.get("/api/pets?species=dog").json()["total"] == 0
    assert client.get("/api/pets?q=%25").json()["total"] == 0
    login("B")
    for value in [True, True, False, False, True]:
        assert client.put(path + "/like", json={"liked": value}).json() == {"liked": value, "likes": int(value)}
    assert client.get("/api/pets?scope=liked").json()["items"][0]["liked"]
    login("A")
    assert client.patch(path, json={"revision": 1, "name": "outdated"}).status_code == 409
    assert client.delete(path + "?revision=1").status_code == 409
    second = client.post("/api/pets", json=payload("Dot", "dog")).json()
    client.patch("/api/pets/" + second["id"], json={"revision": 1, "is_public": True})
    assert client.get("/api/pets?page_size=1").json()["items"][0]["name"] == "Dot"
    assert client.get("/api/pets?page_size=1&order=popular").json()["items"][0]["likes"] == 1
    edited = client.patch(path, json={"revision": 2, "config": dict(CAT, bodyScale=115),
                                      "name": "Renamed", "schema_version": 1}).json()
    assert edited["name"] == "Renamed" and edited["config"]["bodyScale"] == 115
    assert client.patch(path, json={"revision": 3, "is_public": False}).status_code == 200
    login("B")
    assert client.get(path).status_code == 404
    assert client.get("/api/pets?scope=liked").json()["total"] == 0
    login("A")
    assert client.patch(path, json={"revision": 4, "is_public": True}).status_code == 200
    assert client.get("/api/pets").json()["items"][0]["name"] == "Dot"
    assert client.delete(path + "?revision=5").status_code == 204
    assert db.query(PetLike).count() == 0
    assert db.query(Pet).count() == 1


def test_quotas_and_identity(client, db, login, monkeypatch):
    monkeypatch.setattr(settings, "PET_LIMIT", 2)
    monkeypatch.setattr(settings, "PET_PUBLIC_LIMIT", 1)
    first, second = ["/api/pets/" + client.post("/api/pets", json=payload(s, s)).json()["id"] for s in ["dog", "cat"]]
    assert client.get(first).json()["config"] == DOG
    assert client.post("/api/pets", json=payload()).json()["detail"] == "pet_limit"
    assert client.patch(first, json={"revision": 1, "is_public": True}).status_code == 200
    assert client.patch(second, json={"revision": 1, "is_public": True}).json()["detail"] == "pet_public_limit"
    assert client.patch(first, json={"revision": 2, "is_public": False}).status_code == 200
    assert client.patch(second, json={"revision": 1, "is_public": True}).status_code == 200
    assert client.delete(first + "?revision=3").status_code == 204
    assert client.post("/api/pets", json=payload()).status_code == 201
    owner = db.get(User, "A")
    owner.profile_setup_completed = False
    db.commit()
    login("B")
    assert client.get("/api/pets?q=Alice").json()["total"] == 0
    assert client.get(second).json()["creator"] is None
    owner.deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    assert client.get(second).status_code == 404 and client.get("/api/pets").json()["total"] == 0


def test_rejects_non_design_content(client, db, login):
    for bad in [{"name": "   "}, {"name": "x" * 33}, {"name": "x\u202ey"}, {"schema_version": 2},
                {"user_id": "B"}, {"is_public": True}, {"config": DOG}, {"config": {"preset": "siamese"}},
                {"config": dict(CAT, rawPhoto="https://example.com")}, {"config": dict(CAT, coat="red")},
                {"config": dict(CAT, bodyScale=500)}, {"config": dict(CAT, preset="constructor")}]:
        assert client.post("/api/pets", json={**payload(), **bad}).status_code == 422, bad
    for changes in [{"markingMap": {"face": ["abcdef"] * 5}}, {"marks": {"url": "#aabbcc"}}, {"legScale": 137}]:
        assert client.post("/api/pets", json={**payload("Dot", "dog"), "config": dict(DOG, **changes)}).status_code == 422
    assert db.query(Pet).count() == 0


def test_private_space_companion(client, login):
    endpoint = "/api/pets/primary"
    login(None)
    assert client.get(endpoint).status_code == 401
    login("A")
    assert client.get(endpoint).json() == {"pet": None, "owner_id": "A"}
    cat, dog = [client.post("/api/pets", json=payload(s, s)).json() for s in ("cat", "dog")]
    path = "/api/pets/" + cat["id"]
    def select(pet, value=True, rev=1):
        return client.put("/api/pets/" + pet["id"] + "/primary", json={"primary": value, "revision": rev})

    assert select(cat).json()["is_primary"]
    assert select(cat).json()["is_primary"]
    response = client.get(endpoint)
    assert "no-store" in response.headers["cache-control"]
    assert response.json()["pet"]["config"] == CAT
    assert client.get("/api/pets").json()["total"] == 0
    assert client.get("/api/pets?scope=mine&species=dog").json()["primary"]["id"] == cat["id"]
    assert client.get(path).json()["revision"] == 1
    assert client.patch(path, json={"is_public": True, "revision": 1}).json()["is_primary"]
    login("B")
    assert select(cat, rev=2).status_code == 404
    assert client.get(endpoint).json()["pet"] is None
    assert not client.get(path).json()["is_primary"]
    assert not client.get("/api/pets").json()["items"][0]["is_primary"]
    login("A")
    assert select(cat, False).status_code == 409
    assert select(dog).json()["is_primary"]
    assert not select(cat, False, 2).json()["is_primary"]
    assert client.get(endpoint).json()["pet"]["id"] == dog["id"]
    assert not select(dog, False).json()["is_primary"]
    assert client.get(endpoint).json()["pet"] is None
    assert select(cat, rev=2).json()["is_primary"]
    assert client.patch(path, json={"name": "Moon", "is_public": False, "revision": 2}).json()["is_primary"]
    assert client.get(endpoint).json()["pet"]["name"] == "Moon"
    assert client.delete(path + "?revision=3").status_code == 204
    assert client.get(endpoint).json()["pet"] is None
