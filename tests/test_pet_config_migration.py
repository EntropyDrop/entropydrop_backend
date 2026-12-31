"""Exercise the in-place upgrade on account data without accessing any photos."""
from uuid import uuid4

import pytest

from models import Pet, PetPhotoJob
from pet_config_migration import canonical_config, migrate_pet_configs
from test_pets import CAT, DOG, LEGACY_CAT, login, payload


def receipt(config):
    return PetPhotoJob(user_id="A", request_id=str(uuid4()), status="completed", license="unknown",
                       credits_charged=5, pro_priority=False, result={"species": "cat", "config": config})


def test_upgrade_preserves_edited_pet_and_separate_receipt_and_is_idempotent(db, login):
    original = dict(LEGACY_CAT, preset="ragdoll", coat="#AAbbFF", nose="#105555")
    edited = dict(LEGACY_CAT, head="narrow", bellyColor="#135D9E")
    job = receipt(original)
    pet = Pet(id="edited", user_id="A", species="cat", name="Cat", config=edited, revision=8,
              is_public=False, license="unknown")
    dog = Pet(id="dog", user_id="A", species="dog", name="Dog", config=DOG, is_primary=True)
    db.add_all([pet, dog, job])
    db.commit()
    timestamp = pet.updated_at
    dry = migrate_pet_configs(db.connection())
    assert dry == dict(pets_scanned=2, pets_pending=1, pets_updated=0, pets_invalid=0,
                       results_scanned=1, results_pending=1, results_updated=0, results_invalid=0, invalid=0)
    db.expire_all()
    assert pet.config == edited and job.result["config"] == original
    applied = migrate_pet_configs(db.connection(), apply=True)
    assert applied == dict(dry, pets_updated=1, results_updated=1)
    db.commit()
    assert pet.revision == 8 and not pet.is_public and pet.updated_at == timestamp
    assert pet.license == "unknown" and dog.is_primary and dog.config == DOG
    assert pet.config == {**CAT, **edited}
    assert job.result == {"species": "cat", "config": {**CAT, **original}}
    assert job.result["config"]["face"] == "classic"
    assert migrate_pet_configs(db.connection(), apply=True) == dict(dry, pets_pending=0, results_pending=0)


def test_invalid_snapshot_blocks_all_changes_and_does_not_echo_payload(db, login):
    cat = Pet(user_id="A", species="cat", name="Cat", config=LEGACY_CAT)
    old = receipt(LEGACY_CAT)
    invalid = receipt(dict(LEGACY_CAT, nose=None))
    unknown = Pet(user_id="A", species="dog", name="Dog", config=DOG, schema_version=9)
    db.add_all([cat, old, invalid, unknown])
    db.commit()
    dry = migrate_pet_configs(db.connection())
    assert dry["invalid"] == 2 and dry["results_invalid"] == dry["pets_invalid"] == 1
    assert dry["pets_pending"] == dry["results_pending"] == 1
    assert all(type(value) is int for value in dry.values())
    assert migrate_pet_configs(db.connection(), apply=True) == dry
    db.commit()
    assert cat.config == old.result["config"] == LEGACY_CAT


def test_only_fill_absent_fields_and_keep_custom_paint():
    dog = dict(DOG, preset="chihuahua", muzzle="regular")
    assert canonical_config("dog", dog) == dog
    assert canonical_config("cat", LEGACY_CAT) == CAT
    for invalid in (dict(LEGACY_CAT, face=None), dict(LEGACY_CAT, url="unexpected"), None):
        with pytest.raises(ValueError):
            canonical_config("cat", invalid)


def test_read_and_save_legacy_project_through_one_format(client, db, login):
    project = {**payload(), "config": LEGACY_CAT}
    saved = client.post("/api/pets", json=project).json()
    pet = db.get(Pet, saved["id"])
    assert saved["config"] == pet.config == CAT
    pet.config = LEGACY_CAT
    pet.is_primary = True
    db.commit()
    path = "/api/pets/" + saved["id"]
    assert client.get(path).json()["config"] == CAT
    assert client.get("/api/pets/primary").json()["pet"]["config"] == CAT
    assert pet.config == LEGACY_CAT
    edit = {"config": LEGACY_CAT, "revision": 1, "schema_version": 1}
    assert client.patch(path, json=edit, headers={"X-Pet-Client": "3"}).json()["config"] == CAT
    assert pet.config == CAT
