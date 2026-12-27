from copy import deepcopy
from datetime import datetime, timezone

import pytest
import auth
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
def login(db):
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


def test_public_creation_like_and_deletion(client, db, login):
    create = client.post("/api/pets", json=payload("  蜜柑  "))
    assert create.status_code == 201, create.text
    item = create.json()
    path = "/api/pets/" + item["id"]
    assert item["name"] == "蜜柑" and item["is_public"] and item["config"] == CAT
    assert item["published_at"] and item["revision"] == 1
    published = client.get(path).json()["published_at"]
    mine = client.get("/api/pets?scope=mine")
    assert "no-store" in mine.headers["cache-control"]
    assert mine.json()["usage"] == {"limit": 30, "total": 1}
    assert client.put(path + "/like", json={"liked": True}).status_code == 403
    for user in [None, "B"]:
        login(user)
        assert client.get(path).json()["config"] == CAT
        assert client.get("/api/pets").json()["total"] == 1
    assert client.patch(path, json={"name": "stolen", "revision": 1}).status_code == 404
    assert client.delete(path + "?revision=1").status_code == 404
    assert client.get("/api/pets?scope=mine").json()["total"] == 0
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
    client.post("/api/pets", json=payload("Dot", "dog"))
    assert client.get("/api/pets?page_size=1&order=popular").json()["items"][0]["likes"] == 1
    edited = client.patch(path, json={"revision": 1, "config": dict(CAT, bodyScale=115),
                                      "name": "Renamed", "schema_version": 1}).json()
    assert edited["name"] == "Renamed" and edited["config"]["bodyScale"] == 115
    assert edited["published_at"] == published and edited["is_public"]
    assert client.patch(path, json={"revision": 1, "name": "outdated"}).status_code == 409
    assert client.delete(path + "?revision=1").status_code == 409
    login("B")
    assert client.get("/api/pets?scope=liked").json()["items"][0]["name"] == "Renamed"
    assert client.get("/api/pets?page_size=1").json()["items"][0]["name"] == "Dot"
    login("A")
    assert client.delete(path + "?revision=2").status_code == 204
    assert db.query(PetLike).count() == 0
    assert db.query(Pet).count() == 1
    login("B")
    assert client.get(path).status_code == 404
    assert client.get("/api/pets?scope=liked").json()["total"] == 0


def test_visibility_is_read_only(client, login):
    item = client.post("/api/pets", json=payload()).json()
    path = "/api/pets/" + item["id"]
    for value in [False, True, None]:
        assert client.post("/api/pets", json={**payload(), "is_public": value}).status_code == 422
        assert client.patch(path, json={"revision": 1, "is_public": value, "name": "Hidden"}).status_code == 422
    login(None)
    assert client.get(path).json()["name"] == item["name"]
    assert client.get("/api/pets").json()["total"] == 1


def test_v1_cat_face_fields_round_trip_independently(client, login):
    for face in [
        {}, {"head": "narrow"}, {"cheeks": "slim"}, {"nose": "auto"},
        {"head": "standard", "cheeks": "auto", "nose": "#AB01fe"},
        {"head": "wide", "cheeks": "round", "nose": "auto"},
    ]:
        config = {**CAT, **face}
        saved = client.post("/api/pets", json={**payload(), "config": config})
        assert saved.status_code == 201, saved.text
        assert saved.json()["schema_version"] == 1
        path = "/api/pets/" + saved.json()["id"]
        assert client.get(path).json()["config"] == config

    # A client can add controls to a legacy save, then switch back to automatic colors.
    path = "/api/pets/" + client.post("/api/pets", json=payload()).json()["id"]
    for revision, nose in enumerate(["#123456", "auto"], start=1):
        config = dict(CAT, head="wide", cheeks="full", nose=nose)
        updated = client.patch(path, json={"revision": revision, "schema_version": 1, "config": config})
        assert updated.status_code == 200, updated.text
        assert client.get(path).json()["config"] == config


def test_rejects_invalid_cat_face_fields_and_keeps_dog_rules(client, login):
    path = "/api/pets/" + client.post("/api/pets", json=payload()).json()["id"]
    for key, values in {
        "head": ["auto", "round", None, 1],
        "cheeks": ["narrow", "FULL", None, []],
        "nose": ["odd", "#abc", "112233", "#aabbccff", "#zz0000", "#123456\n", None, {}],
        "eyes": ["auto"],
        "coat": ["auto"],
    }.items():
        for value in values:
            config = {**CAT, key: value}
            result = client.post("/api/pets", json={**payload(), "config": config})
            assert result.status_code == 422 and result.json()["detail"] == "invalid_pet", (key, value)
    rejected = client.patch(path, json={"revision": 1, "schema_version": 1, "config": dict(CAT, nose=None)})
    assert rejected.status_code == 422
    unchanged = client.get(path).json()
    assert unchanged["revision"] == 1 and unchanged["config"] == CAT
    for config in [dict(DOG, nose="auto"), dict(DOG, cheeks="slim"), dict(DOG, eyes="odd"),
                   {k: v for k, v in DOG.items() if k != "head"}, {k: v for k, v in DOG.items() if k != "nose"}]:
        result = client.post("/api/pets", json={**payload(species="dog"), "config": config})
        assert result.status_code == 422


def test_thirty_shared_slots_per_account(client, login):
    for i in range(30):
        result = client.post("/api/pets", json=payload(str(i), "cat" if i % 2 else "dog"))
        assert result.status_code == 201 and result.json()["is_public"]
    mine = client.get("/api/pets?scope=mine&species=dog").json()
    assert mine["total"] == 15 and mine["usage"] == {"total": 30, "limit": 30}
    first = "/api/pets/" + mine["items"][0]["id"]
    assert client.get(first).json()["config"] == DOG
    rejected = client.post("/api/pets", json=payload())
    assert rejected.status_code == 409 and rejected.json()["detail"] == "pet_limit"
    assert client.patch(first, json={"revision": 1, "name": "Updated"}).status_code == 200
    login(None)
    assert len(client.get("/api/pets?page_size=36").json()["items"]) == 30
    login("B")
    assert client.post("/api/pets", json=payload()).status_code == 201
    login("A")
    assert client.delete(first + "?revision=2").status_code == 204
    assert client.post("/api/pets", json=payload()).status_code == 201
    assert client.get("/api/pets").json()["total"] == 31


def test_creator_identity_and_frozen_account(client, db, login):
    path = "/api/pets/" + client.post("/api/pets", json=payload()).json()["id"]
    owner = db.get(User, "A")
    owner.profile_setup_completed = False
    db.commit()
    login("B")
    assert client.get("/api/pets?q=Alice").json()["total"] == 0
    assert client.get(path).json()["creator"] is None
    owner.deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    assert client.get(path).status_code == 404 and client.get("/api/pets").json()["total"] == 0


def test_rejects_non_design_content(client, db, login):
    for bad in [{"name": "   "}, {"name": "x" * 33}, {"name": "x\u202ey"}, {"schema_version": 2},
                {"user_id": "B"}, {"config": DOG}, {"config": {"preset": "siamese"}},
                {"config": dict(CAT, rawPhoto="https://example.com")}, {"config": dict(CAT, coat="red")},
                {"config": dict(CAT, bodyScale=500)}, {"config": dict(CAT, preset="constructor")}]:
        assert client.post("/api/pets", json={**payload(), **bad}).status_code == 422, bad
    for changes in [{"markingMap": {"face": ["abcdef"] * 5}}, {"marks": {"url": "#aabbcc"}}, {"legScale": 137}]:
        assert client.post("/api/pets", json={**payload("Dot", "dog"), "config": dict(DOG, **changes)}).status_code == 422
    assert db.query(Pet).count() == 0


def test_owner_only_space_choice_on_public_pet(client, login):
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
    assert client.get("/api/pets").json()["total"] == 2
    assert client.get("/api/pets?scope=mine&species=dog").json()["primary"]["id"] == cat["id"]
    assert client.get(path).json()["revision"] == 1
    assert client.patch(path, json={"name": "Star", "revision": 1}).json()["is_primary"]
    login("B")
    assert select(cat, rev=2).status_code == 404
    assert client.get(endpoint).json()["pet"] is None
    assert not client.get(path).json()["is_primary"]
    assert all(not item["is_primary"] for item in client.get("/api/pets").json()["items"])
    login("A")
    assert select(cat, False).status_code == 409
    assert select(dog).json()["is_primary"]
    assert not select(cat, False, 2).json()["is_primary"]
    assert client.get(endpoint).json()["pet"]["id"] == dog["id"]
    assert not select(dog, False).json()["is_primary"]
    assert client.get(endpoint).json()["pet"] is None
    assert select(cat, rev=2).json()["is_primary"]
    assert client.patch(path, json={"name": "Moon", "revision": 2}).json()["is_primary"]
    assert client.get(endpoint).json()["pet"]["name"] == "Moon"
    assert client.delete(path + "?revision=3").status_code == 204
    assert client.get(endpoint).json()["pet"] is None
