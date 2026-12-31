from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import create_engine
import auth
import licenses
from main import app
from models import User, Pet, PetLike

LEGACY_CAT = dict(preset="orange-tabby", ears="pointed", body="sleek", tail="high", muzzle="regular",
           coat="#de8139", accent="#fefefe", pattern="tabby", eyes="odd", accessory="bell",
           accessoryColor="#de2c17", legScale=100, bodyScale=105)
CAT = dict(LEGACY_CAT, face="classic", head="standard", cheeks="auto", nose="auto")
DOG = dict(LEGACY_CAT, preset="corgi", ears="upright", body="long", tail="stub", head="standard",
           fur="smooth", trim="#fbfbfb", pattern="bicolor", eyes="#161212", nose="#101010",
           eyeMode="same", leftEye="#204971", accessory="none", marks={"paint1": "#e1961b"},
           markingMap={"face": ["..1..."] * 5, "snout": ["A.C"] * 3})


def payload(name="蜜柑", species="cat"):
    return {"name": name, "species": species, "config": deepcopy(CAT if species == "cat" else DOG), "schema_version": 1}


def set_plan(db, user, plan):
    # An expired pass still has a paid tier until the next subscription sync.
    now = datetime.now(timezone.utc)
    user.pro_level = "free" if plan == "free" else "pro-plus"
    user.pro_expires_at = {"free": None, "active": now + timedelta(days=1), "expired": now - timedelta(days=1)}[plan]
    db.commit()


def assert_private_pro_required(response):
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "pet_private_pro_required"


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


@pytest.mark.parametrize("base", ["/api/pets", "/skin/api/pets"])
def test_client_upgrade_preserves_v1_saves_and_prevents_old_writes(client, db, login, monkeypatch, base):
    from config import settings
    legacy = client.post(base, json=payload()).json()
    path = base + "/" + legacy["id"]
    monkeypatch.setattr(settings, "PET_MIN_CLIENT_VERSION", 2)
    assert client.get(path).json()["config"] == CAT
    for value in [None, "1", "bogus", "2.0", "-2", "9999999"]:
        headers = {} if value is None else {"X-Pet-Client": value}
        denied = client.post(base, json=payload(), headers=headers)
        assert denied.status_code == 409 and denied.json()["detail"] == "pet_client_upgrade_required"
        assert denied.headers["x-pet-min-client"] == "2" and "no-store" in denied.headers["cache-control"]
    current = {"X-Pet-Client": "2"}
    assert client.post(base, json=payload(species="dog"), headers=current).status_code == 201
    edits = dict(schema_version=1, config=dict(CAT, cheekColor="#654321"), revision=1)
    saved = client.patch(path, json=edits, headers=current).json()
    assert saved["schema_version"] == 1 and saved["config"] == edits["config"]
    reset = dict(schema_version=1, config=CAT, revision=saved["revision"])
    assert client.patch(path, json=reset).status_code == 409
    assert client.put(path + "/primary", json={"primary": True, "revision": 2}).status_code == 409
    assert client.delete(path + "?revision=2").status_code == 409
    assert client.get(path).json()["config"] == edits["config"]
    assert client.patch(path, json=reset, headers=current).json()["config"] == CAT


@pytest.mark.parametrize("species,options", [
    ("cat", {"calicoFace": "flipped"}),
    ("dog", {"faceStyle": "chihuahua", "bodyLength": "long", "earStyle": "pointed"}),
    ("dog", {"headHeight": "tall", "earStyle": "drop"}),
    ("dog", {"faceStyle": "chihuahua"}),
    ("dog", {"bodyLength": "long"}),
    ("dog", {"headHeight": "tall"}),
    ("dog", {"earStyle": "pointed"}),
    ("dog", {"earStyle": "drop"}),
    ("dog", {"earStyle": "button"}),
])
def test_proportion_controls_preserve_v1_and_prevent_stale_writes(client, db, login, monkeypatch, species, options):
    from config import settings
    data = payload(species=species)
    if species == "cat":
        data["config"]["pattern"] = "calico"
    legacy = client.post("/api/pets", json=data).json()
    url = "/api/pets/" + legacy["id"]
    current = {"X-Pet-Client": "3"}
    # During rollout the new editor works at the previous minimum.
    monkeypatch.setattr(settings, "PET_MIN_CLIENT_VERSION", 2)
    new = dict(data["config"], **options)
    edited = dict(schema_version=1, config=new, revision=legacy["revision"])
    saved = client.patch(url, json=edited, headers=current).json()
    assert saved["config"] == new and saved["schema_version"] == 1
    reset = dict(schema_version=1, config=data["config"], revision=saved["revision"])
    # An old tab can load the latest revision while newer editors are rolling out.
    for minimum in (2, 3):
        monkeypatch.setattr(settings, "PET_MIN_CLIENT_VERSION", minimum)
        blocked = client.patch(url, json=reset, headers={"X-Pet-Client": "2"})
        assert blocked.status_code == 409 and blocked.headers["x-pet-min-client"] == "3"
        assert client.get(url).json()["config"] == new
    for field in options:
        for value in (None, "unknown", ["tall"], 1):
            malformed = dict(reset, config={**new, field: value})
            assert client.patch(url, json=malformed, headers=current).status_code == 422
    assert client.patch(url, json=reset, headers=current).json()["config"] == legacy["config"]


def test_legacy_migration_preserves_visibility_without_granting_reuse():
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    migration = runpy.run_path(str(versions / "b926d31ce7a4_pet_rights.py"))
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
        db.exec_driver_sql("CREATE TABLE pets (id TEXT PRIMARY KEY, is_public BOOLEAN, is_primary BOOLEAN)")
        db.exec_driver_sql("INSERT INTO pets VALUES ('public', true, true), ('private', false, true)")
        migration["upgrade"]()
        result = db.exec_driver_sql(
            "SELECT id, is_public, is_primary, source_type, license, public_license, license_granted_at "
            "FROM pets ORDER BY id"
        ).all()
        assert result == [
            ("private", False, False, "human-edited", "unknown", None, None),
            ("public", True, True, "human-edited", "unknown", None, None),
        ]
        migration["downgrade"]()
        assert db.exec_driver_sql("SELECT * FROM pets ORDER BY id").all() == [
            ("private", False, False), ("public", True, True),
        ]
    engine.dispose()


def test_public_creation_like_and_deletion(client, db, login):
    create = client.post("/api/pets", json=payload("  蜜柑  "))
    assert create.status_code == 201, create.text
    item = create.json()
    path = "/api/pets/" + item["id"]
    assert item["name"] == "蜜柑" and item["is_public"] and item["config"] == CAT
    assert item["license"]["code"] == licenses.LICENSE_ORIGINAL and "source_rights" not in item
    assert item["published_at"] and item["revision"] == 1
    published = client.get(path).json()["published_at"]
    mine = client.get("/api/pets?scope=mine")
    assert "no-store" in mine.headers["cache-control"]
    assert mine.json()["usage"] == {"limit": 30, "total": 1}
    discover = client.get("/api/pets?scope=discover").json()
    assert discover["total"] == 1 and discover["items"][0]["id"] == item["id"]
    assert discover["items"][0]["is_mine"] and discover["usage"] is None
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
    popular = client.get("/api/pets?page_size=1&order=popular").json()
    assert popular["total"] == 2 and popular["items"][0]["id"] == item["id"]
    assert popular["items"][0]["likes"] == 1 and not popular["items"][0]["liked"]
    assert client.get("/api/pets?scope=liked").json()["total"] == 0
    assert client.get("/api/pets?scope=mine&page_size=1&order=popular").json()["items"][0]["likes"] == 1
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


@pytest.mark.parametrize("plan", ["free", "expired"])
def test_private_writes_require_active_pro_and_preserve_primary_and_likes(client, db, login, plan):
    set_plan(db, db.get(User, "A"), plan)
    item = client.post("/api/pets", json={**payload(), "is_public": True}).json()
    path = "/api/pets/" + item["id"]
    assert client.put(path + "/primary", json={"revision": 1, "primary": True}).json()["is_primary"]
    login("B")
    assert client.put(path + "/like", json={"liked": True}).json()["likes"] == 1
    source = client.post("/api/pets", json={**payload("Remix"), "is_public": True}).json()
    login("A")
    before = client.get(path).json()
    assert before["likes"] == 1 and before["is_primary"]
    for origin in ({}, {"parent_id": item["id"]}, {"parent_id": source["id"]}):
        assert_private_pro_required(client.post("/api/pets", json={**payload(), **origin, "is_public": False}))
    assert client.get("/api/pets?scope=mine").json()["usage"]["total"] == 1
    assert_private_pro_required(client.patch(path, json={"revision": 1, "is_public": False, "name": "Hidden"}))
    assert client.get(path).json() == before
    assert client.get("/api/pets/primary").json()["pet"]["id"] == item["id"]
    login("B")
    liked = client.get("/api/pets?scope=liked").json()["items"]
    assert len(liked) == 1 and liked[0]["id"] == item["id"] and liked[0]["liked"]
    login("A")
    remix = client.post("/api/pets", json={**payload(), "parent_id": source["id"], "is_public": True})
    assert remix.status_code == 201 and remix.json()["parent_id"] == source["id"]


def test_private_writes_use_current_owner_even_if_auth_still_reports_pro(client, login):
    item = client.post("/api/pets", json=payload()).json()
    app.dependency_overrides[auth.get_current_user] = lambda: SimpleNamespace(id="A", is_pro_active=True)
    assert_private_pro_required(client.post("/api/pets", json={**payload(), "is_public": False}))
    path = "/api/pets/" + item["id"]
    assert_private_pro_required(client.patch(path, json={"revision": 1, "is_public": False}))
    assert client.get(path).json() == item


@pytest.mark.parametrize("plan", ["free", "expired"])
def test_existing_private_pets_can_be_read_published_or_deleted_after_pro(client, db, login, plan):
    owner = db.get(User, "A")
    set_plan(db, owner, "active")
    item = client.post("/api/pets", json={**payload(), "is_public": False}).json()
    copy = {**payload("Copy"), "is_public": False, "parent_id": item["id"]}
    duplicate = client.post("/api/pets", json=copy).json()
    assert not duplicate["is_public"] and duplicate["license"]["code"] == licenses.LICENSE_ORIGINAL
    set_plan(db, owner, plan)
    path = "/api/pets/" + item["id"]
    assert client.get(path).json() == item
    assert client.get("/api/pets?scope=mine").json()["total"] == 2
    assert_private_pro_required(client.post("/api/pets", json=copy))
    config = {"config": dict(CAT, cheeks="full"), "schema_version": 1}
    for edit in ({"name": "Kit"}, {"title": "Kit"}, config, {"is_public": False}):
        assert_private_pro_required(client.patch(path, json={"revision": 1, **edit}))
    assert client.get(path).json() == item
    assert client.delete("/api/pets/" + duplicate["id"] + "?revision=1").status_code == 204
    published = client.patch(path, json={**config, "revision": 1, "name": "Kit", "is_public": True}).json()
    assert published["is_public"] and published["revision"] == 2 and published["published_at"]
    assert published["name"] == "Kit" and published["config"] == config["config"]
    assert published["license"] == {**item["license"], "public_license": licenses.LICENSE_CC_BY_NC_4}


def test_private_edits_first_publication_and_primary_withdrawal(client, db, login):
    set_plan(db, db.get(User, "A"), "active")
    item = client.post("/api/pets", json={**payload(), "is_public": False}).json()
    path = "/api/pets/" + item["id"]
    assert not item["is_public"] and item["published_at"] is None
    assert item["source_type"] == "human-edited" and item["parent_id"] is None
    assert item["license"]["code"] == "original-work" and item["license"]["public_license"] is None
    assert item["license"]["granted_at"] and item["license"]["version"] == licenses.LICENSE_VERSION
    assert client.get("/api/pets?scope=mine").json()["items"][0]["id"] == item["id"]
    assert client.get("/api/pets?scope=discover").json()["total"] == 0
    assert client.put(path + "/primary", json={"revision": 1, "primary": True}).status_code == 403
    for key in (None, "B"):
        login(key)
        assert client.get(path).status_code == 404
        assert client.get("/api/pets").json()["total"] == 0
    assert client.put(path + "/like", json={"liked": True}).status_code == 404
    assert client.patch(path, json={"revision": 1, "is_public": True}).status_code == 404
    login("A")
    edit = client.patch(path, json={"revision": 1, "title": "Kit", "config": dict(CAT, cheeks="full"),
                                   "schema_version": 1}).json()
    assert edit["name"] == "Kit" and not edit["is_public"] and edit["config"]["cheeks"] == "full"
    assert client.patch(path, json={"revision": 1, "is_public": True}).status_code == 409
    public = client.patch(path, json={"revision": 2, "is_public": True}).json()
    assert public["is_public"] and public["published_at"]
    assert public["license"] == {**item["license"], "public_license": "cc-by-nc-4.0"}
    assert client.put(path + "/primary", json={"revision": 3, "primary": True}).json()["is_primary"]
    assert client.get("/api/pets/primary").json()["pet"]["is_public"]
    login("B")
    assert client.put(path + "/like", json={"liked": True}).json()["liked"]
    assert client.get("/api/pets?scope=liked").json()["total"] == 1
    login("A")
    hidden = client.patch(path, json={"revision": 3, "is_public": False}).json()
    assert hidden["license"] == item["license"] and not hidden["is_primary"]
    assert not db.get(Pet, item["id"]).is_primary
    assert client.get("/api/pets/primary").json()["pet"] is None
    assert client.get("/api/pets?scope=mine").json()["primary"] is None
    login("B")
    assert client.get("/api/pets?scope=liked").json()["total"] == 0
    assert client.get(path).status_code == 404
    login("A")
    republished = client.patch(path, json={"revision": 4, "name": "Sun", "is_public": True}).json()
    assert not republished["is_primary"] and republished["published_at"] == public["published_at"]
    assert republished["license"] == public["license"]
    assert client.get("/api/pets").json()["items"][0]["id"] == item["id"]
    login(None)
    assert client.get("/api/pets").json()["total"] == 1


def test_public_edit_requires_grant_and_preserves_snapshot_when_hidden_or_deleted(client, db, login):
    source = client.post("/api/pets", json=payload()).json()
    path = "/api/pets/" + source["id"]
    # Older clients made work visible without asking for a reuse grant.
    assert source["is_public"] and source["license"]["public_license"] is None
    copy = {**payload(), "is_public": True, "parent_id": source["id"]}
    login("B")
    assert client.post("/api/pets", json=copy).status_code == 403
    login("A")
    client.patch(path, json={"revision": 1, "is_public": True}).raise_for_status()
    login("B")
    wrong_species = {**payload(species="dog"), "parent_id": source["id"]}
    assert client.post("/api/pets", json=wrong_species).status_code == 422
    derived = client.post("/api/pets", json=copy).json()
    child_path = "/api/pets/" + derived["id"]
    assert derived["parent_id"] == source["id"] and derived["source_type"] == "human-edited"
    assert derived["license"]["code"] == derived["license"]["public_license"] == "cc-by-nc-4.0"
    discover = client.get("/api/pets").json()
    assert discover["total"] == 2
    assert {pet["id"]: pet["is_mine"] for pet in discover["items"]} == {source["id"]: False, derived["id"]: True}
    login("A")
    set_plan(db, db.get(User, "A"), "active")
    assert client.patch(path, json={"revision": 2, "is_public": False}).status_code == 200
    assert client.get(child_path).json()["parent_id"] == source["id"]
    login("B")
    assert client.post("/api/pets", json=copy).status_code == 404
    assert client.get(child_path).json()["parent_id"] is None
    assert client.get("/api/pets?scope=mine").json()["items"][0]["parent_id"] is None
    assert client.patch(child_path, json={"revision": 1, "name": "Cloud"}).json()["parent_id"] is None
    assert db.get(Pet, derived["id"]).parent_id == source["id"]
    login("A")
    assert client.delete(path + "?revision=3").status_code == 204
    assert client.get(child_path).json()["license"] == derived["license"]
    assert client.get("/api/pets").json()["items"][0]["parent_id"] is None


def test_copy_of_own_private_design_preserves_legacy_license_and_hides_private_link(client, db, login):
    set_plan(db, db.get(User, "A"), "active")
    source = client.post("/api/pets", json={**payload(), "is_public": False}).json()
    # Older saves can carry a source license no longer selectable in the workshop.
    db.get(Pet, source["id"]).license = licenses.LICENSE_SOURCE
    db.commit()
    copy = {**payload(), "is_public": True, "parent_id": source["id"]}
    assert client.post("/api/pets", json={**copy, "source_rights": "original"}).status_code == 422
    result = client.post("/api/pets", json=copy).json()
    assert result["license"]["code"] == licenses.LICENSE_SOURCE and result["parent_id"] == source["id"]
    assert result["license"]["public_license"] == licenses.LICENSE_CC_BY_NC_4
    login("B")
    assert source["id"] not in client.get("/api/pets").text
    assert client.get("/api/pets/" + result["id"]).json()["parent_id"] is None
    remix = client.post("/api/pets", json={**copy, "parent_id": result["id"]}).json()
    assert remix["license"]["code"] == licenses.LICENSE_CC_BY_NC_4
    db.get(User, "A").deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    assert client.post("/api/pets", json={**copy, "parent_id": result["id"]}).status_code == 404


def test_photo_rights_are_resolved_by_job_and_cannot_be_rewritten(client, db, login, monkeypatch):
    set_plan(db, db.get(User, "A"), "active")
    lookup = Mock(return_value=licenses.LICENSE_COMMERCIAL)
    monkeypatch.setitem(sys.modules, "pet_photo", SimpleNamespace(photo_license_for_save=lookup))
    data = {**payload(), "photo_job_id": "private-job", "is_public": False}
    assert client.post("/api/pets", json={**data, "parent_id": "another"}).status_code == 422
    assert client.post("/api/pets", json={**data, "source_rights": "external"}).status_code == 422
    lookup.assert_not_called()
    photo = client.post("/api/pets", json=data).json()
    lookup.assert_called_once_with(db, db.get(User, "A"), "private-job", "cat")
    assert photo["license"]["code"] == licenses.LICENSE_COMMERCIAL
    assert photo["license"]["commercial_licensee_user_id"] == "A"
    assert photo["source_type"] == "image-to-pet" and "photo_job_id" not in photo
    path = "/api/pets/" + photo["id"]
    changed = client.patch(path, json={"revision": 1, "is_public": True,
                                      "config": dict(CAT, head="wide"), "schema_version": 1}).json()
    assert changed["source_type"] == photo["source_type"]
    assert changed["license"] == {**photo["license"], "public_license": "cc-by-nc-4.0"}
    original_edit = client.post("/api/pets", json={**payload(), "parent_id": photo["id"]}).json()
    assert original_edit["license"]["code"] == licenses.LICENSE_COMMERCIAL
    assert original_edit["source_type"] == "human-edited"
    login("B")
    assert "private-job" not in client.get("/api/pets").text
    other_edit = client.post("/api/pets", json={**payload(), "parent_id": photo["id"]}).json()
    assert other_edit["license"]["code"] == "cc-by-nc-4.0"
    assert other_edit["license"]["commercial_licensee_user_id"] is None
    lookup.side_effect = HTTPException(404, "photo_unavailable")
    assert client.post("/api/pets", json={**data, "is_public": True}).status_code == 404
    assert db.query(Pet).count() == 3


def test_invalid_visibility_and_provenance_are_rejected(client, login):
    item = client.post("/api/pets", json=payload()).json()
    path = "/api/pets/" + item["id"]
    invalid = [{"is_public": value} for value in (None, 0, "true")]
    invalid.extend([{"license": "original-work"}, {"public_license": "cc-by-nc-4.0"},
                    {"source_type": "image-to-pet"}, {"photo_job_id": ""}, {"parent_id": ""}])
    invalid.extend({"source_rights": value} for value in ("original", "external", None))
    for fields in invalid:
        assert client.post("/api/pets", json={**payload(), **fields}).status_code == 422
    for fields in invalid + [{"photo_job_id": "x"}, {"parent_id": "x"}]:
        assert client.patch(path, json={"revision": 1, "name": "New", **fields}).status_code == 422
    assert client.get(path).json()["revision"] == 1


def test_v1_cat_face_fields_round_trip_independently(client, login):
    for face in [
        {}, {"head": "narrow"}, {"cheeks": "slim"}, {"nose": "auto"},
        {"preset": "ragdoll", "pattern": "ragdoll"}, {"face": "classic"}, {"face": "ragdoll"},
        {"head": "standard", "cheeks": "auto", "nose": "#AB01fe"},
        {"face": "ragdoll", "head": "wide", "cheeks": "round", "nose": "auto"},
        {"bellyColor": "#916843"}, {"pawColor": "#ADA4A3"},
        {"bellyColor": "#bbdd99", "pawColor": "#e2a243"}, {"pattern": "tuxedo", "backColor": "#ffeedd"},
        {"muzzleColor": "#8d8e92", "cheekColor": "#939699"},
    ]:
        config = {**LEGACY_CAT, **face}
        saved = client.post("/api/pets", json={**payload(), "config": config})
        assert saved.status_code == 201, saved.text
        assert saved.json()["schema_version"] == 1
        path = "/api/pets/" + saved.json()["id"]
        assert client.get(path).json()["config"] == {**CAT, **face}

    # A client can add controls to a legacy save, then switch back to automatic colors.
    path = "/api/pets/" + client.post("/api/pets", json=payload()).json()["id"]
    for revision, (face, nose) in enumerate([("ragdoll", "#123456"), ("classic", "auto")], start=1):
        config = dict(CAT, face=face, head="wide", cheeks="full", nose=nose)
        updated = client.patch(path, json={"revision": revision, "schema_version": 1, "config": config})
        assert updated.status_code == 200, updated.text
        assert client.get(path).json()["config"] == config


def test_rejects_invalid_cat_face_fields_and_keeps_dog_rules(client, login):
    path = "/api/pets/" + client.post("/api/pets", json=payload()).json()["id"]
    for key, values in {
        "face": ["wide", "Ragdoll", None, []],
        "head": ["auto", "round", None, 1],
        "cheeks": ["narrow", "FULL", None, []],
        "nose": ["odd", "#abc", "112233", "#aabbccff", "#zz0000", "#123456\n", None, {}],
        "bellyColor": ["odd", "auto", "#abc", None, []],
        "pawColor": ["123456", "#12345678", "#FFFFFF\n", None, {}],
        "backColor": [True, None, "#ffffffdd"],
        "muzzleColor": ["#bad", "odd", "auto", None],
        "cheekColor": ["#ffccddcc", False, [], None],
        "earStyle": ["butterfly"],
        "faceStyle": ["hound"],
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
    for config in [dict(DOG, face="ragdoll"), dict(DOG, nose="auto"), dict(DOG, cheeks="slim"), dict(DOG, eyes="odd"),
                   dict(DOG, cheekColor="#123456"), dict(DOG, muzzleColor="#654321"),
                   dict(DOG, bellyColor="#aabbcc"), dict(DOG, pawColor="#ffeedd"), dict(DOG, backColor="#ffeedd"),
                   {k: v for k, v in DOG.items() if k != "head"}, {k: v for k, v in DOG.items() if k != "nose"}]:
        result = client.post("/api/pets", json={**payload(species="dog"), "config": config})
        assert result.status_code == 422


def test_optional_dog_styles_round_trip_and_legacy_reset(client, login):
    base = payload(species="dog")
    for field, styles in {"faceStyle": ("hound", "bulldog"), "earStyle": ("butterfly",)}.items():
        for value in styles:
            config = dict(DOG, **{field: value})
            created = client.post("/api/pets", json={**base, "config": config})
            assert created.status_code == 201
            path = "/api/pets/" + created.json()["id"]
            assert client.get(path).json()["config"] == config
            saved = client.patch(path, json={"revision": 1, "schema_version": 1, "config": DOG})
            assert saved.status_code == 200 and client.get(path).json()["config"] == DOG
        for invalid in (None, "auto", "#abcdef", [], {}, 3, "butterfly" if field == "faceStyle" else "hound"):
            config = dict(DOG, **{field: invalid})
            assert client.post("/api/pets", json={**base, "config": config}).status_code == 422


def test_thirty_shared_slots_per_account(client, db, login):
    set_plan(db, db.get(User, "A"), "active")
    for i in range(30):
        data = payload(str(i), "cat" if i % 2 else "dog")
        result = client.post("/api/pets", json={**data, "is_public": i != 1})
        assert result.status_code == 201 and result.json()["is_public"] == (i != 1)
    mine = client.get("/api/pets?scope=mine&species=dog").json()
    assert mine["total"] == 15 and mine["usage"] == {"total": 30, "limit": 30}
    first = "/api/pets/" + mine["items"][0]["id"]
    assert client.get(first).json()["config"] == DOG
    rejected = client.post("/api/pets", json=payload())
    assert rejected.status_code == 409 and rejected.json()["detail"] == "pet_limit"
    assert client.patch(first, json={"revision": 1, "name": "Updated"}).status_code == 200
    login(None)
    assert len(client.get("/api/pets?page_size=36").json()["items"]) == 29
    login("B")
    assert client.post("/api/pets", json=payload()).status_code == 201
    login("A")
    assert client.delete(first + "?revision=2").status_code == 204
    assert client.post("/api/pets", json=payload()).status_code == 201
    discover = client.get("/api/pets?page_size=36").json()
    assert discover["total"] == 30
    assert sum(pet["is_mine"] for pet in discover["items"]) == 29
    login(None)
    assert client.get("/api/pets").json()["total"] == 30


def test_public_pet_profile_filters_before_paging_for_all_viewers(client, db, login):
    profile = "/api/pets?owner_id=A"
    set_plan(db, db.get(User, "A"), "active")
    hidden = client.post("/api/pets", json={**payload("Hidden"), "is_public": False}).json()
    empty = client.get(profile).json()
    assert empty["owner"] == {"id": "A", "username": "Alice"}
    assert empty["total"] == 0 and empty["items"] == []

    cat = client.post("/api/pets", json=payload("Mango")).json()
    dog = client.post("/api/pets", json=payload("Dot", "dog")).json()
    path = "/api/pets/" + cat["id"]
    assert client.put(path + "/primary", json={"primary": True, "revision": 1}).status_code == 200
    login("B")
    client.post("/api/pets", json=payload("Mango"))
    assert client.put(path + "/like", json={"liked": True}).status_code == 200
    assert client.get(path).json()["creator_id"] == "A"
    for viewer in [None, "B", "A"]:
        login(viewer)
        response = client.get(profile + "&scope=discover&order=popular&page_size=1")
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert hidden["id"] not in response.text and "secret" not in response.text
        data = response.json()
        assert data["owner"] == empty["owner"] and data["total"] == 2
        assert data["usage"] is None and data["primary"] is None
        first, = data["items"]
        assert first["id"] == cat["id"] and first["creator_id"] == "A"
        assert first["liked"] == (viewer == "B") and first["is_primary"] == (viewer == "A")
        second = client.get(profile + "&order=popular&page_size=1&page=2").json()
        assert [item["id"] for item in second["items"]] == [dog["id"]]
        assert client.get(profile + "&q=mango&species=cat").json()["total"] == 1
        assert client.get(profile + "&q=hidden").json()["total"] == 0
    assert client.get("/api/pets?scope=mine").json()["total"] == 3


def test_public_pet_profile_rejects_invalid_owners_and_scopes(client, login):
    for query in ["owner_id=", "owner_id=" + "a" * 17, "owner_id=B&scope=mine", "owner_id=B&scope=liked"]:
        assert client.get("/api/pets?" + query).status_code == 422
    # IDs are case sensitive. A missing user must never return the discovery feed.
    response = client.get("/api/pets?owner_id=a")
    assert response.status_code == 404 and response.json()["detail"] == "pet_unavailable"


def test_creator_identity_and_frozen_account(client, db, login):
    path = "/api/pets/" + client.post("/api/pets", json=payload()).json()["id"]
    owner = db.get(User, "A")
    owner.profile_setup_completed = False
    db.commit()
    login("B")
    assert client.get("/api/pets?q=Alice").json()["total"] == 0
    assert client.get(path).json()["creator"] is None
    assert client.get("/api/pets?owner_id=A").json()["owner"] == {"id": "A", "username": None}
    owner.deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    assert client.get(path).status_code == 404 and client.get("/api/pets").json()["total"] == 0
    assert client.get("/api/pets?owner_id=A").status_code == 404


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
    discover = client.get("/api/pets").json()
    assert discover["total"] == 2 and discover["primary"] is None
    assert [pet["id"] for pet in discover["items"] if pet["is_primary"]] == [cat["id"]]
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
