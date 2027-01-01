"""Exercise the photo API with a real test database and no live queue or model."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

from PIL import Image, PngImagePlugin
from pydantic import ValidationError
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from redis.exceptions import RedisError
from rq.exceptions import NoSuchJobError
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

import config
import licenses
import pet_inference
import pet_photo_worker as worker
from models import CreditLog, Pet, PetPhotoJob, PetReferenceImage, SpaceCreditAuthorization, SpaceCreditReservation, User
from pet_inference.appearance import fit
import pet_photo as photo
from test_pets import CAT, DOG, LEGACY_CAT, assert_private_pro_required, login, payload, set_plan


URL = "/api/pets/photo-jobs"


def image(size=(768, 768)):
    stream = BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "private camera location")
    Image.new("RGB", size, "orange").save(stream, "PNG", pnginfo=metadata)
    return stream.getvalue()


def submit(client, request_id=None, content=None, *, is_public=None, auto_save=None, retain_reference=None,
           public_license_consent=None):
    data = {"request_id": str(request_id or uuid4())}
    if is_public is not None:
        data["is_public"] = str(is_public).lower()
    if auto_save is not None:
        data["auto_save"] = str(auto_save).lower()
    if retain_reference is not None:
        data["retain_reference"] = str(retain_reference).lower()
    if public_license_consent is not None:
        data["public_license_consent"] = str(public_license_consent).lower()
    return client.post(URL, data=data,
                       files={"file": ("private-pet.png", image() if content is None else content, "image/png")})


def status(client, job):
    return client.get(URL + "/" + job["request_id"])


@pytest.fixture
def queue(db, login, monkeypatch):
    owner = db.get(User, "A")
    owner.credits = db.get(User, "B").credits = 20
    db.commit()
    redis = Mock()
    redis.get.return_value = None
    redis.eval.return_value = 3
    workers = Mock(return_value=[object()])
    task = SimpleNamespace(get_status=Mock(return_value="queued"), return_value=Mock())
    fetch = Mock(return_value=task)
    normal, high = Mock(), Mock()
    monkeypatch.setattr(photo, "connection", redis)
    monkeypatch.setattr(photo, "Worker", SimpleNamespace(all=workers))
    monkeypatch.setattr(photo, "Job", SimpleNamespace(fetch=fetch))
    monkeypatch.setattr(photo, "_queue", lambda priority: high if priority else normal)
    return SimpleNamespace(owner=owner, redis=redis, workers=workers, fetch=fetch, task=task,
                           normal=normal, high=high)


@pytest.fixture
def sweep(db, monkeypatch):
    # The background service uses a separate session and never sees the browser's auth override.
    monkeypatch.setattr(photo, "SessionLocal", sessionmaker(bind=db.bind, autoflush=False))

    def run():
        photo._sweep()
        db.expire_all()

    return run


def test_feature_switch_defaults_to_local_development(monkeypatch):
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.setattr(photo.settings, "PET_PHOTO_ENABLED", None)
    monkeypatch.setattr(photo.settings, "STRICT_CONFIG_VALIDATION", False)
    for environment in ("production", "prod", "staging", "development"):
        monkeypatch.setattr(photo.settings, "ENVIRONMENT", environment)
        assert photo.enabled() is (environment == "development")
    monkeypatch.setenv("ENV_FILE", ".env.prod")
    assert not photo.enabled()
    monkeypatch.delenv("ENV_FILE")
    monkeypatch.setattr(photo.settings, "STRICT_CONFIG_VALIDATION", True)
    assert not photo.enabled()
    monkeypatch.setattr(photo.settings, "PET_PHOTO_ENABLED", True)
    assert photo.enabled()
    monkeypatch.setattr(photo.settings, "STRICT_CONFIG_VALIDATION", False)
    monkeypatch.setattr(photo.settings, "PET_PHOTO_ENABLED", False)
    assert not photo.enabled()


@pytest.mark.parametrize(("key", "value"), [
    ("AWS_EXECUTION_ENV", "AWS_ECS_FARGATE"),
    ("ECS_CONTAINER_METADATA_URI_V4", "http://metadata.invalid/task"),
])
def test_ecs_does_not_inherit_local_photo_defaults(monkeypatch, key, value):
    monkeypatch.delenv("ENV_FILE", raising=False)
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(config.settings, "STRICT_CONFIG_VALIDATION", False)
    monkeypatch.setattr(config.settings, "PET_PHOTO_ENABLED", None)
    assert not photo.enabled() and not config.pet_photo_development()
    monkeypatch.setattr(config.settings, "PET_PHOTO_ENABLED", True)
    monkeypatch.setattr(config.settings, "PET_PHOTO_REDIS_URL", "redis://127.0.0.1:16379/0")
    with pytest.raises(RuntimeError, match="PET_PHOTO_REDIS_URL"):
        config.validate_runtime_settings()
    monkeypatch.setattr(config.settings, "PET_PHOTO_REDIS_URL", "redis://photos.invalid:6381/0")
    config.validate_runtime_settings()
    assert photo.enabled() and not config.pet_photo_development()


def test_explicit_feature_switch(monkeypatch):
    for value in ("true", "false"):
        monkeypatch.setenv("PET_PHOTO_ENABLED", value)
        assert config.Settings(_env_file=None).PET_PHOTO_ENABLED is (value == "true")
    monkeypatch.setenv("PET_PHOTO_ENABLED", "yes")
    with pytest.raises(ValidationError, match="PET_PHOTO_ENABLED"):
        config.Settings(_env_file=None)


@pytest.fixture
def production(monkeypatch):
    for key, value in {
        "ENVIRONMENT": "production", "STRICT_CONFIG_VALIDATION": True,
        "SPACE_STANDALONE": False, "AUTH_SESSION_COOKIE_SECURE": True,
        "DATABASE_URL": "postgresql://example.invalid/test",
        "GOOGLE_CLIENT_ID": "test", "AWS_CDN_DOMAIN": "", "SPACE_ACCOUNT_SERVICE_TOKEN": "",
        "REDIS_URL": "redis://main.invalid:6379/0",
        "PET_PHOTO_ENABLED": True, "PET_PHOTO_REDIS_URL": "redis://main.invalid:6381/0",
    }.items():
        monkeypatch.setattr(config.settings, key, value)


@pytest.mark.parametrize("url", [
    "", "redis://127.0.0.1:16379/0", "redis://localhost/1", "redis://[::1]:16379/0",
    "redis://0.0.0.0/0", "redis://MAIN.invalid/1", "rediss://user:secret@main.invalid.:6379/2",
    "redis://main.invalid:bad/1", "redis://main.invalid?db=1", "unix:///tmp/not-allowed",
])
def test_reject_development_and_shared_redis(production, monkeypatch, url):
    monkeypatch.setattr(config.settings, "PET_PHOTO_REDIS_URL", url)
    with pytest.raises(RuntimeError, match="PET_PHOTO_REDIS_URL") as exc:
        config.validate_runtime_settings()
    assert "secret" not in str(exc.value)


def test_production_gate_keeps_existing_validation_and_avoids_disabled_redis(production, monkeypatch):
    config.validate_runtime_settings()
    factory = Mock()
    monkeypatch.setattr(photo.Redis, "from_url", factory)
    assert photo._connect() is factory.return_value
    assert factory.call_args.args == (config.settings.PET_PHOTO_REDIS_URL,)
    monkeypatch.setattr(config.settings, "PET_PHOTO_ENABLED", False)
    monkeypatch.setattr(config.settings, "PET_PHOTO_REDIS_URL", "")
    config.validate_runtime_settings()
    assert not photo.enabled() and photo._connect() is None
    factory.assert_called_once()
    monkeypatch.setattr(config.settings, "AUTH_SESSION_COOKIE_SECURE", False)
    with pytest.raises(RuntimeError, match="AUTH_SESSION_COOKIE_SECURE"):
        config.validate_runtime_settings()


@pytest.mark.parametrize("flag", [None, False, True])
def test_production_route_registration(production, monkeypatch, flag):
    monkeypatch.setattr(config.settings, "PET_PHOTO_ENABLED", flag)
    monkeypatch.setattr(config.settings, "AUTO_CREATE_TABLES", False)
    app = runpy.run_path(str(Path(__file__).resolve().parents[1] / "main.py"))["app"]
    paths = set(app.openapi()["paths"])
    for prefix in ("", "/skin"):
        assert prefix + "/api/pets" in paths
        assert (prefix + URL in paths) is bool(flag)
        assert (prefix + URL + "/queue-status" in paths) is bool(flag)


@pytest.mark.parametrize("value", [
    {"save": "3600 1", "appendonly": "no"}, {"save": "", "appendonly": "yes"},
    {"save": ""}, RedisError("server restarting"),
])
def test_unsafe_or_unavailable_redis_rejects_upload_before_charge_and_recovers(
        production, client, db, queue, value):
    queue.redis.config_get.side_effect = [value, value, {"save": "", "appendonly": "no"}]
    request_id = uuid4()
    assert client.get(URL + "/queue-status").status_code == 503
    assert submit(client, request_id).status_code == 503
    assert queue.owner.credits == 20 and not db.query(PetPhotoJob).count() and not db.query(CreditLog).count()
    queue.redis.pipeline.assert_not_called()
    assert submit(client, request_id).status_code == 202
    assert queue.owner.credits == 15
    assert client.get(URL).status_code == 200
    assert submit(client, request_id).status_code == 202
    assert queue.redis.config_get.call_args_list == [call("save", "appendonly")] * 3


def test_photo_request_requires_id_and_file_with_optional_visibility():
    api = FastAPI()
    api.include_router(photo.router)
    schema = api.openapi()
    content = schema["paths"][URL]["post"]["requestBody"]["content"]
    name = content["multipart/form-data"]["schema"]["$ref"].split("/")[-1]
    form = schema["components"]["schemas"][name]
    assert set(form["properties"]) == {"request_id", "file", "is_public", "auto_save", "retain_reference",
                                       "public_license_consent"}
    consent = form["properties"]["public_license_consent"]
    assert consent["default"] is False
    assert "retained reference image" in consent["description"]
    assert "both for model training" in consent["description"]
    assert "CC BY-NC 4.0 applies to the pet design only" in consent["description"]
    assert form["properties"]["retain_reference"]["default"] is False
    assert form["properties"]["auto_save"]["default"] is False
    assert set(form["required"]) == {"request_id", "file"}


def test_photo_migrations_preserve_legacy_receipts_without_assuming_visibility():
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    original = runpy.run_path(str(versions / "d71c829afb04_pet_photo_jobs.py"))
    migration = runpy.run_path(str(versions / "ac6e03c29b57_drop_pet_source_rights.py"))
    visibility = runpy.run_path(str(versions / "7b45e6765391_pet_photo_visibility.py"))
    save = runpy.run_path(str(versions / "b738e0649c25_pet_photo_auto_save.py"))
    refs = runpy.run_path(str(versions / "7e20c67bd05e_pet_reference_images.py"))
    assert refs["down_revision"] == save["revision"]
    assert save["down_revision"] == visibility["revision"]
    rows = [
        ("free", licenses.LICENSE_CC_BY_NC_4, "original"),
        ("pro", licenses.LICENSE_COMMERCIAL, "original"),
        ("source", licenses.LICENSE_SOURCE, "external"),
    ]
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
        db.exec_driver_sql("PRAGMA foreign_keys=ON")
        db.exec_driver_sql("CREATE TABLE users (id TEXT PRIMARY KEY)")
        db.exec_driver_sql("CREATE TABLE pets (id TEXT PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO users VALUES ('owner')")
        original["upgrade"]()
        db.exec_driver_sql(
            "INSERT INTO pet_photo_jobs (id, license, source_rights, request_id, user_id, pro_priority, "
            "status, credits_charged, credits_refunded, created_at, result) "
            "VALUES (?, ?, ?, ?, 'owner', false, 'completed', 5, false, CURRENT_TIMESTAMP, ?)",
            [(*row, str(uuid4()), '{"species":"cat"}') for row in rows],
        )
        snapshot = ("SELECT id, user_id, request_id, license, status, credits_charged, result "
                    "FROM pet_photo_jobs ORDER BY id")
        before = db.exec_driver_sql(snapshot).all()
        migration["upgrade"]()
        assert "source_rights" not in {c["name"] for c in inspect(db).get_columns("pet_photo_jobs")}
        visibility["upgrade"]()
        assert db.exec_driver_sql("SELECT is_public FROM pet_photo_jobs").scalars().all() == [None] * len(rows)
        assert db.exec_driver_sql(snapshot).all() == before
        db.exec_driver_sql("UPDATE pet_photo_jobs SET is_public = false WHERE id = 'pro'")
        db.exec_driver_sql("UPDATE pet_photo_jobs SET is_public = true WHERE id = 'free'")
        save["upgrade"]()
        assert db.exec_driver_sql(
            "SELECT is_public, auto_save, saved_pet_id FROM pet_photo_jobs ORDER BY id"
        ).all() == [(True, False, None), (False, False, None), (None, False, None)]
        assert db.exec_driver_sql(snapshot).all() == before
        db.exec_driver_sql("INSERT INTO pets VALUES ('pet')")
        refs["upgrade"]()
        assert not db.exec_driver_sql("SELECT * FROM pet_reference_images").all()
        db.exec_driver_sql("INSERT INTO pet_reference_images VALUES ('pet', ?)", (b"jpeg",))
        db.exec_driver_sql("UPDATE pet_photo_jobs SET auto_save = true, saved_pet_id = 'pet' WHERE id = 'free'")
        db.exec_driver_sql("DELETE FROM pets")
        assert not db.exec_driver_sql("SELECT * FROM pet_reference_images").all()
        refs["downgrade"]()
        assert db.exec_driver_sql(
            "SELECT auto_save, saved_pet_id FROM pet_photo_jobs WHERE id = 'free'"
        ).one() == (True, None)
        save["downgrade"]()
        assert not {"auto_save", "saved_pet_id"} & {c["name"] for c in inspect(db).get_columns("pet_photo_jobs")}
        assert db.exec_driver_sql("SELECT is_public FROM pet_photo_jobs ORDER BY id").scalars().all() == [True, False, None]
        visibility["downgrade"]()
        assert "is_public" not in {c["name"] for c in inspect(db).get_columns("pet_photo_jobs")}
        assert db.exec_driver_sql(snapshot).all() == before
        migration["downgrade"]()
        columns = {c["name"]: c for c in inspect(db).get_columns("pet_photo_jobs")}
        assert not columns["source_rights"]["nullable"]
        assert db.exec_driver_sql("SELECT id, license, source_rights FROM pet_photo_jobs ORDER BY id").all() == rows
        assert db.exec_driver_sql(snapshot).all() == before
    engine.dispose()


def test_upgrade_blocks_old_submissions_before_billing_but_keeps_receipts_readable(client, db, queue, monkeypatch):
    monkeypatch.setattr(photo.settings, "PET_MIN_CLIENT_VERSION", 2)
    denied = submit(client)
    assert denied.status_code == 409 and denied.json()["detail"] == "pet_client_upgrade_required"
    assert queue.owner.credits == 20 and not db.query(PetPhotoJob).count()
    queue.redis.pipeline.assert_not_called()
    client.headers["X-Pet-Client"] = "2"
    job = submit(client)
    del client.headers["X-Pet-Client"]
    assert job.status_code == 202 and queue.owner.credits == 15
    assert status(client, job.json()).status_code == 200


def test_retry_charges_once_and_queues_only_a_sanitized_thumbnail(client, db, queue):
    response = submit(client)
    assert response.status_code == 202 and "no-store" in response.headers["cache-control"]
    job = response.json()
    assert job["is_public"] is None
    assert job["status"] == "pending" and job["queue_position"] == 3
    assert job["credits_charged"] == 5 and job["license"]["code"] == licenses.LICENSE_CC_BY_NC_4
    repeated = submit(client, job["request_id"])
    assert repeated.json() == job
    assert queue.owner.credits == 15 and db.query(PetPhotoJob).count() == 1
    assert db.query(CreditLog).one().amount == -5
    queue.redis.pipeline.assert_called_once_with(transaction=True)
    pipe = queue.redis.pipeline.return_value
    assert [call[0] for call in pipe.method_calls] == ["multi", "set", "execute"]
    key, blob = pipe.set.call_args.args
    assert key == photo.INPUT_PREFIX + job["id"] and pipe.set.call_args.kwargs["ex"] == photo.WAIT_SECONDS
    with Image.open(BytesIO(blob)) as cleaned:
        assert cleaned.size == (768, 768) and cleaned.format == "PNG" and not cleaned.info
    queue.normal.enqueue_call.assert_called_once()
    call = queue.normal.enqueue_call.call_args
    assert call.kwargs["args"] == (job["id"],) and call.kwargs["pipeline"] is pipe
    assert call.kwargs["ttl"] == photo.WAIT_SECONDS
    pipe.execute.assert_called_once()
    assert "private-pet" not in response.text and "private camera location" not in response.text
    blocked = submit(client)
    assert blocked.status_code == 429 and blocked.json()["detail"] == "pet_queue_full"
    assert queue.owner.credits == 15


@pytest.mark.parametrize("plan", ["free", "expired"])
def test_private_preference_requires_active_pro_before_charge_or_dispatch(client, db, queue, plan):
    set_plan(db, queue.owner, plan)
    assert_private_pro_required(submit(client, is_public=False))
    assert submit(client, is_public="invalid").status_code == 422
    assert queue.owner.credits == 20
    assert not db.query(CreditLog).count() and not db.query(PetPhotoJob).count()
    queue.workers.assert_not_called()
    queue.redis.pipeline.assert_not_called()


@pytest.mark.parametrize("plan,is_public", [("free", True), ("active", True), ("active", False)])
def test_photo_visibility_is_an_owner_only_save_preference(client, db, queue, login, plan, is_public):
    set_plan(db, queue.owner, plan)
    job = submit(client, is_public=is_public).json()
    assert job["is_public"] is db.get(PetPhotoJob, job["id"]).is_public is is_public
    if plan == "active":
        set_plan(db, queue.owner, "expired")
    # A retry reads the original receipt even after the membership or the submitted choice changes.
    assert submit(client, job["request_id"], is_public=not is_public, auto_save=True).json() == job
    assert queue.owner.credits == 15 and db.query(CreditLog).one().amount == -5
    queue.redis.pipeline.assert_called_once()
    queue.task.get_status.return_value = "finished"
    queue.task.return_value.return_value = {"species": "cat", "config": CAT, "is_public": not is_public}
    completed = status(client, job).json()
    assert completed["is_public"] is is_public
    assert completed["saved_pet_id"] is None
    assert completed["result"] == {"species": "cat", "config": CAT}
    assert client.get(URL).json()["items"][0]["is_public"] is is_public
    assert not db.query(Pet).count()
    login("B")
    assert status(client, job).status_code == 404
    assert client.get(URL).json()["items"] == []
    assert client.get("/api/pets").json()["items"] == []


@pytest.mark.parametrize("consent", [None, False])
@pytest.mark.parametrize("plan", ["free", "active"])
def test_public_auto_save_needs_consent_before_charge_or_dispatch(client, db, queue, plan, consent):
    set_plan(db, queue.owner, plan)
    response = submit(client, auto_save=True, is_public=True, retain_reference=True, public_license_consent=consent)
    assert response.status_code == 400 and response.json()["detail"] == "pet_public_consent_required"
    assert queue.owner.credits == 20
    assert not db.query(CreditLog).count() and not db.query(PetPhotoJob).count()
    assert not db.query(Pet).count() and not db.query(PetReferenceImage).count()
    queue.workers.assert_not_called()
    queue.redis.pipeline.assert_not_called()


def test_auto_save_requires_visibility_and_space_before_charging(client, db, queue, monkeypatch):
    monkeypatch.setattr(config.settings, "PET_LIMIT", 1)
    missing = submit(client, auto_save=True)
    assert missing.status_code == 422 and missing.json()["detail"] == "invalid_pet"
    assert_private_pro_required(submit(client, auto_save=True, is_public=False))
    assert client.post("/api/pets", json=payload()).status_code == 201
    full = submit(client, auto_save=True, is_public=True, public_license_consent=True)
    assert full.status_code == 409 and full.json()["detail"] == "pet_limit"
    assert queue.owner.credits == 20 and not db.query(CreditLog).count() and not db.query(PetPhotoJob).count()
    queue.workers.assert_not_called()
    queue.redis.pipeline.assert_not_called()
    # Generating a preview without a save still needs no library slot.
    assert submit(client, auto_save=False, is_public=True).status_code == 202


@pytest.mark.parametrize("plan,is_public,species", [
    ("free", True, "cat"), ("active", True, "dog"), ("active", False, "cat"),
])
def test_auto_save_creates_one_pet_with_the_selected_visibility_and_license(
        client, db, queue, login, plan, is_public, species):
    set_plan(db, queue.owner, plan)
    job = submit(client, auto_save=True, is_public=is_public, public_license_consent=is_public).json()
    assert job["status"] == "pending" and job["saved_pet_id"] is None
    assert submit(client, job["request_id"], auto_save=False, is_public=not is_public).json() == job
    if plan == "active" and is_public:
        set_plan(db, queue.owner, "expired")
    design = {"species": species, "config": DOG if species == "dog" else CAT}
    queue.task.get_status.return_value = "finished"
    worker_design = design if species == "dog" else dict(design, config=LEGACY_CAT)
    queue.task.return_value.return_value = {**worker_design, "is_public": not is_public, "metadata": "worker secret"}
    done = status(client, job).json()
    assert done["status"] == "completed" and done["result"] == design
    pet_id = done["saved_pet_id"]
    assert pet_id and db.query(Pet).one().photo_job_id == job["id"]
    assert status(client, job).json() == submit(client, job["request_id"]).json() == done
    assert queue.owner.credits == 15 and db.query(CreditLog).one().amount == -5
    queue.redis.pipeline.assert_called_once()
    [item] = client.get(URL).json()["items"]
    assert item["saved_pet_id"] == pet_id and item["result"] == design
    mine = client.get("/api/pets?scope=mine").json()
    [pet] = mine["items"]
    assert mine["usage"]["total"] == 1 and pet["id"] == pet_id and pet["is_mine"]
    assert pet["source_type"] == "image-to-pet" and pet["config"] == design["config"]
    assert pet["species"] == species and pet["name"].strip()
    assert pet["is_public"] is is_public and bool(pet["published_at"]) is is_public
    grant = pet["license"]
    assert grant["code"] == (licenses.LICENSE_COMMERCIAL if plan == "active" else licenses.LICENSE_CC_BY_NC_4)
    assert grant["public_license"] == (licenses.LICENSE_CC_BY_NC_4 if is_public else None)
    assert grant["commercial_licensee_user_id"] == ("A" if plan == "active" else None)
    for viewer in ("A", "B", None):
        login(viewer)
        discovery = client.get("/api/pets?scope=discover")
        assert [p["id"] for p in discovery.json()["items"]] == ([pet_id] if is_public else [])
        detail = client.get("/api/pets/" + pet_id)
        assert detail.status_code == (200 if viewer == "A" or is_public else 404)
        for secret in (job["id"], job["request_id"], "photo_job_id", "worker secret", "private-pet.png"):
            assert secret not in discovery.text and secret not in detail.text
        if viewer == "B":
            assert status(client, job).status_code == 404 and client.get(URL).json()["items"] == []
            assert client.get("/api/pets?scope=mine").json()["total"] == 0


@pytest.mark.parametrize("public", [True, False])
def test_reference_visibility_and_removal(client, db, login, queue, sweep, public):
    if not public:
        set_plan(db, queue.owner, "active")
    job = submit(client, auto_save=True, is_public=public, retain_reference=True, public_license_consent=public).json()
    [worker, reference] = queue.redis.pipeline.return_value.set.call_args_list
    assert worker.args[0] == photo.INPUT_PREFIX + job["id"]
    key, jpeg = reference.args
    assert key == photo.REFERENCE_PREFIX + job["id"] and reference.kwargs["ex"] == photo.SETTLEMENT_TIMEOUT
    assert b"private camera location" not in jpeg
    with Image.open(BytesIO(jpeg)) as img:
        assert img.format == "JPEG" and img.size == (768, 768) and not img.getexif()
        assert img.getpixel((384, 384))[0] > 245
    assert db.query(PetReferenceImage).count() == 0
    queue.redis.get.side_effect = {key: jpeg}.get
    queue.task.get_status.return_value = "finished"
    queue.task.return_value.return_value = {"species": "cat", "config": CAT}
    sweep()
    sweep()
    queue.redis.delete.assert_called_once_with(photo.INPUT_PREFIX + job["id"], key)
    pet = db.query(Pet).one()
    path = "/api/pets/" + pet.id
    assert client.get(path).json()["has_reference"] is True
    result = client.get(path + "/reference")
    assert result.status_code == 200 and result.content == jpeg
    assert result.headers["cache-control"] == "private, no-store"
    assert result.headers["content-type"] == "image/jpeg" and result.headers["x-content-type-options"] == "nosniff"
    assert "has_reference" not in client.get("/api/pets?scope=mine").text
    assert "has_reference" not in client.get(URL).text
    assert db.query(PetReferenceImage).count() == 1
    assert db.query(CreditLog).one().amount == -5
    for viewer in ("B", None):
        login(viewer)
        detail = client.get(path)
        result = client.get(path + "/reference")
        assert result.headers["cache-control"] == "private, no-store"
        if public:
            assert detail.json()["has_reference"] is True
            assert result.status_code == 200 and result.content == jpeg
        else:
            assert detail.status_code == result.status_code == 404
    login("A")
    assert client.patch(path, json={"revision": 1, "name": "Sky"}).json()["has_reference"]
    assert client.delete(path + "?revision=2").status_code == 204
    assert db.query(PetReferenceImage).count() == 0
    assert client.get(path + "/reference").status_code == 404
    assert not client.get(URL).json()["items"]
    assert db.get(PetPhotoJob, job["id"]).result is None


@pytest.fixture
def existing_photo(db, login):
    # Seed an earlier saved pet without running the current submission flow.
    pet = Pet(user_id="A", species="cat", name="Sky", config=CAT, source_type="image-to-pet",
              photo_job_id="older", is_public=True, license=licenses.LICENSE_CC_BY_NC_4)
    db.add(pet)
    db.flush()
    db.add(PetPhotoJob(id=pet.photo_job_id, user_id=pet.user_id, request_id=str(uuid4()), status="completed",
                       license=licenses.LICENSE_CC_BY_NC_4, is_public=True, auto_save=True, saved_pet_id=pet.id,
                       credits_charged=5, pro_priority=False, result={"species": "cat", "config": CAT}))
    db.add(PetReferenceImage(pet_id=pet.id, jpeg=b"existing photo"))
    db.commit()
    return "/api/pets/" + pet.id


@pytest.mark.parametrize("keep_receipt", [True, False])
def test_existing_reference_follows_live_pet_visibility_and_freeze(client, db, login, existing_photo, keep_receipt):
    path = existing_photo
    if not keep_receipt:
        db.delete(db.get(PetPhotoJob, "older"))
        db.commit()
    owner = db.get(User, "A")
    set_plan(db, owner, "active")
    login(None)
    assert client.get(path).json()["has_reference"]
    assert client.get(path + "/reference").content == b"existing photo"
    login("A")
    assert client.patch(path, json={"revision": 1, "is_public": False}).json()["has_reference"]
    assert client.get(path + "/reference").status_code == 200
    for viewer in (None, "B"):
        login(viewer)
        assert client.get(path).status_code == client.get(path + "/reference").status_code == 404
    login("A")
    assert client.patch(path, json={"revision": 2, "is_public": True}).json()["has_reference"]
    login(None)
    assert client.get(path + "/reference").status_code == 200
    owner.deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    for viewer in (None, "A", "B"):
        login(viewer)
        assert client.get(path).status_code == client.get(path + "/reference").status_code == 404


def test_copy_does_not_inherit_the_original_photo(client, db, existing_photo):
    job = db.query(PetPhotoJob).one()
    for source in ({"parent_id": job.saved_pet_id}, {"photo_job_id": job.id}):
        copy = client.post("/api/pets", json={**payload(), **source})
        assert copy.status_code == 201
        path = "/api/pets/" + copy.json()["id"]
        assert "has_reference" not in client.get(path).json()
        assert client.get(path + "/reference").status_code == 404
        assert client.delete(path + "?revision=1").status_code == 204
    assert client.get(existing_photo + "/reference").content == b"existing photo"
    [original] = client.get(URL).json()["items"]
    assert original["saved_pet_id"] == job.saved_pet_id and original["result"]["config"] == CAT


def test_reference_requires_auto_save_and_is_discarded_on_failure(client, db, queue, sweep):
    assert submit(client, retain_reference=True).status_code == 422
    assert db.query(CreditLog).count() == 0
    job = submit(client, auto_save=True, is_public=True, retain_reference=True, public_license_consent=True).json()
    queue.task.get_status.return_value = "failed"
    sweep()
    assert queue.owner.credits == 20 and db.query(PetReferenceImage).count() == 0
    queue.redis.delete.assert_called_once_with(photo.INPUT_PREFIX + job["id"], photo.REFERENCE_PREFIX + job["id"])


def test_background_auto_save_without_polling_respects_later_edits_and_deletion(client, db, queue, sweep):
    set_plan(db, queue.owner, "active")
    job = submit(client, auto_save=True, is_public=True, public_license_consent=True).json()
    queue.task.get_status.return_value = "finished"
    queue.task.return_value.return_value = {"species": "cat", "config": CAT}
    sweep()
    sweep()
    [pet] = client.get("/api/pets?scope=discover").json()["items"]
    assert client.get(URL).json()["items"][0]["saved_pet_id"] == pet["id"]
    path = "/api/pets/" + pet["id"]
    assert "has_reference" not in client.get(path).json()
    assert client.get(path + "/reference").status_code == 404
    edited = client.patch(path, json={"revision": 1, "name": "Kit", "is_public": False}).json()
    assert edited["name"] == "Kit" and not edited["is_public"]
    assert submit(client, job["request_id"], auto_save=True, is_public=True).json()["saved_pet_id"] == pet["id"]
    assert client.get(path).json() == edited and not client.get("/api/pets?scope=discover").json()["items"]
    assert client.delete(path + "?revision=2").status_code == 204
    sweep()
    done = status(client, job).json()
    assert done["status"] == "completed" and done["saved_pet_id"] is None
    assert done["deleted"] and done["result"] is None and not done["credits_refunded"]
    assert submit(client, job["request_id"], auto_save=True, is_public=True).json() == done
    assert client.get(URL).json()["items"] == []
    assert db.query(PetPhotoJob).filter(PetPhotoJob.result.is_(None)).one().id == job["id"]
    assert client.post("/api/pets", json={**payload(), "photo_job_id": job["id"]}).status_code == 422
    assert db.query(Pet).count() == 0 and db.query(CreditLog).one().amount == -5
    queue.redis.pipeline.assert_called_once()


def test_old_deleted_auto_save_is_hidden_without_affecting_previews(client, db, queue):
    design = {"species": "cat", "config": CAT}
    for name in ("preview", "deleted"):
        db.add(PetPhotoJob(id=name, user_id="A", request_id=str(uuid4()), status="completed",
                           license=licenses.LICENSE_CC_BY_NC_4, auto_save=name == "deleted",
                           credits_charged=5, pro_priority=False, result=design))
    db.commit()
    [preview] = client.get(URL).json()["items"]
    assert preview["id"] == "preview" and preview["result"] == design
    request_id = db.get(PetPhotoJob, "deleted").request_id
    old = status(client, {"request_id": request_id}).json()
    assert old["deleted"] and old["result"] is None and old["status"] == "completed"
    assert submit(client, request_id).json() == old
    assert client.post("/api/pets", json={**payload(), "photo_job_id": "deleted"}).status_code == 422
    saved = client.post("/api/pets", json={**payload(), "photo_job_id": "preview"})
    assert saved.status_code == 201
    assert client.delete("/api/pets/" + saved.json()["id"] + "?revision=1").status_code == 204
    assert client.get(URL).json()["items"] == [preview]
    assert not db.query(CreditLog).count() and not queue.redis.mock_calls


@pytest.mark.parametrize("reason", ["pet_limit", "pet_private_pro_required", "account_unavailable"])
def test_auto_save_rechecks_eligibility_at_settlement_and_refunds_once(client, db, queue, sweep, monkeypatch, reason):
    monkeypatch.setattr(config.settings, "PET_LIMIT", 1)
    set_plan(db, queue.owner, "active")
    public = reason != "pet_private_pro_required"
    job = submit(client, auto_save=True, is_public=public, public_license_consent=public).json()
    if reason == "pet_limit":
        assert client.post("/api/pets", json=payload()).status_code == 201
    elif reason == "pet_private_pro_required":
        set_plan(db, queue.owner, "expired")
    else:
        queue.owner.deletion_frozen_at = datetime.now(timezone.utc)
        db.commit()
    queue.task.get_status.return_value = "finished"
    queue.task.return_value.return_value = {"species": "cat", "config": CAT}
    sweep()
    assert db.get(PetPhotoJob, job["id"]).status == "failed"
    sweep()
    failed = status(client, job).json()
    assert failed["status"] == "failed" and failed["error"] == reason and failed["credits_refunded"]
    assert failed["saved_pet_id"] is None and failed["result"] is None
    assert client.get(URL).json()["items"] == [] and not db.query(Pet).filter_by(photo_job_id=job["id"]).count()
    assert queue.owner.credits == 20 and sorted(entry.amount for entry in db.query(CreditLog)) == [-5, 5]


def test_job_requests_are_private_and_idempotency_is_per_account(client, db, queue, login):
    job = submit(client).json()
    login(None)
    assert status(client, job).status_code == submit(client).status_code == 401
    login("B")
    assert status(client, job).status_code == 404
    queue.fetch.assert_not_called()
    second = submit(client, job["request_id"]).json()
    assert second["id"] != job["id"] and status(client, job).json() == second
    assert db.query(PetPhotoJob).count() == 2 and db.get(User, "B").credits == 15


@pytest.fixture
def queue_redis(monkeypatch):
    redis = Mock()
    redis.smembers.return_value = {b"rq:worker:pet"}
    redis.pipeline.side_effect = lambda *, transaction: redis.snapshot if transaction else redis.stats
    redis.stats.execute.return_value = [[None, None, None]]
    monkeypatch.setattr(photo, "connection", redis)
    return redis


@pytest.mark.parametrize("plan,lengths,expected", [
    ("free", [2, 5], 7), ("expired", [2, 5], 7), ("active", [2], 2), ("free", [0, 0], 0),
])
def test_queue_status_counts_only_waiting_pet_jobs_ahead(client, db, login, queue_redis, plan, lengths, expected):
    owner = db.get(User, "A")
    set_plan(db, owner, plan)
    balance = owner.credits
    pipe = queue_redis.snapshot
    pipe.execute.return_value = [1, *lengths]
    response = client.get(URL + "/queue-status")
    assert response.status_code == 200 and response.json() == {"queued_count": expected, "estimated_minutes": None}
    assert response.headers["cache-control"] == "private, no-store"
    target = photo.HIGH_QUEUE if plan == "active" else photo.QUEUE
    queue_redis.smembers.assert_called_once_with("rq:workers:" + target)
    if not expected:
        queue_redis.pipeline.assert_called_once_with(transaction=True)
        assert not queue_redis.stats.mock_calls
    reads = [call.exists("rq:worker:pet"), call.llen("rq:queue:" + photo.HIGH_QUEUE)]
    if plan != "active":
        reads.append(call.llen("rq:queue:" + photo.QUEUE))
    assert pipe.method_calls == [*reads, call.execute()]
    assert owner.credits == balance and not db.query(CreditLog).count() and not db.query(PetPhotoJob).count()


def test_queue_status_uses_weighted_worker_times_and_rounds_up(client, login, queue_redis):
    queue_redis.smembers.return_value = {b"rq:worker:pet1", b"rq:worker:pet2", b"rq:worker:expired"}
    queue_redis.snapshot.execute.return_value = [2, 3, 5]
    queue_redis.stats.execute.return_value = [
        [b"12.5", b"1", None], [b"167.5", b"2", b"1"], [None, None, None],
    ]
    # 180 seconds / 4 jobs * (8 waiting + 1 new job) / 2 live workers = 202.5 seconds.
    response = client.get(URL + "/queue-status")
    assert response.json() == {"queued_count": 8, "estimated_minutes": 4}
    queue_redis.stats.hmget.assert_any_call("rq:worker:pet1", "total_working_time",
                                           "successful_job_count", "failed_job_count")


@pytest.mark.parametrize("elapsed", [b"0", b"nan", b"invalid", None])
def test_queue_status_keeps_count_when_estimate_unavailable(client, login, queue_redis, elapsed):
    queue_redis.snapshot.execute.return_value = [1, 0, 3]
    if elapsed is None:
        queue_redis.stats.execute.side_effect = RedisError()
    else:
        queue_redis.stats.execute.return_value = [[elapsed, b"1", None]]
    response = client.get(URL + "/queue-status")
    assert response.status_code == 200 and response.json() == {"queued_count": 3, "estimated_minutes": None}


def test_queue_status_requires_login_before_reading_redis(client, login, queue_redis):
    login(None)
    assert client.get(URL + "/queue-status").status_code == 401
    assert not queue_redis.mock_calls


@pytest.mark.parametrize("failure", ["offline", "stale", "redis"])
def test_queue_status_does_not_report_unavailable_as_empty(client, login, queue_redis, failure):
    if failure == "offline":
        queue_redis.smembers.return_value = set()
    elif failure == "stale":
        queue_redis.snapshot.execute.return_value = [0, 0, 0]
    else:
        queue_redis.snapshot.execute.side_effect = RedisError()
    response = client.get(URL + "/queue-status")
    assert response.status_code == 503 and response.json() == {"detail": "worker_unavailable"}
    assert response.headers["cache-control"] == "private, no-store"


def test_ragdoll_photo_keeps_generated_face_in_history_after_editing(client, queue):
    job = submit(client).json()
    result = fit(Image.new("RGB", (120, 90)), {"species": "cat", "preset": "ragdoll", "coat": "#f6f5f2"})
    assert result["config"]["face"] == "ragdoll"
    queue.task.get_status.return_value = "finished"
    queue.task.return_value.return_value = result
    assert status(client, job).json()["result"] == result

    edited = dict(result["config"], face="classic")
    saved = client.post("/api/pets", json={**payload(), "photo_job_id": job["id"], "config": edited})
    assert saved.status_code == 201, saved.text
    assert saved.json()["config"] == edited
    assert client.get(URL).json()["items"][0]["result"] == result


def test_photo_history_is_private_and_read_only(client, db, queue, login):
    login(None)
    assert client.get(URL).status_code == 401
    login("A")
    assert client.get(URL).json() == {"items": []}
    result = {"species": "cat", "config": CAT}
    for key, owner, state in [("cat", "A", "completed"), ("dog", "B", "completed"),
                              ("queued", "A", "pending"), ("running", "A", "processing"),
                              ("failed", "A", "failed"), ("refunded", "A", "completed")]:
        db.add(PetPhotoJob(id=key, request_id=str(uuid4()), user_id=owner, status=state,
                           license=licenses.LICENSE_SOURCE, credits_charged=5, pro_priority=False,
                           credits_refunded=key == "refunded",
                           result={"species": "dog", "config": DOG} if key == "dog"
                           else {**result, "worker_metadata": "private"}))
    db.commit()
    response = client.get(URL)
    assert response.status_code == 200 and "private, no-store" == response.headers["cache-control"]
    [item] = response.json()["items"]
    assert datetime.fromisoformat(item["created_at"]).tzinfo == timezone.utc
    assert item == {"id": "cat", "created_at": item["created_at"], "is_public": None, "saved_pet_id": None,
                    "license": {"code": licenses.LICENSE_SOURCE}, "result": result}
    login("B")
    assert [entry["id"] for entry in client.get(URL).json()["items"]] == ["dog"]
    assert not queue.redis.mock_calls and not queue.high.mock_calls and not queue.normal.mock_calls
    queue.workers.assert_not_called()
    queue.fetch.assert_not_called()
    assert queue.owner.credits == db.get(User, "B").credits == 20
    assert not db.query(CreditLog).count() and not db.query(Pet).count()
    assert db.query(PetPhotoJob).count() == 6


def test_photo_history_returns_latest_twelve_valid_results_in_stable_order(client, db, login):
    now = datetime.now(timezone.utc)
    result = {"species": "cat", "config": CAT}
    broken = [None, {}, {"species": "fish", "config": CAT}, {"species": "dog", "config": CAT},
              {"species": "cat", "config": dict(CAT, rawPhoto="private")}]
    for i, design in enumerate([result] * 14 + broken):
        db.add(PetPhotoJob(id=f"job{i:02}", request_id=str(uuid4()), user_id="A", status="completed",
                           created_at=now - timedelta(minutes=1 + i // 2) if i < 14 else now,
                           license=licenses.LICENSE_CC_BY_NC_4, credits_charged=5, pro_priority=False,
                           result=design))
    db.commit()
    rows = client.get(URL).json()["items"]
    assert [row["id"] for row in rows] == [
        "job01", "job00", "job03", "job02", "job05", "job04",
        "job07", "job06", "job09", "job08", "job11", "job10",
    ]
    assert all(row["result"] == result for row in rows)


@pytest.mark.parametrize("plan,code", [("free", licenses.LICENSE_CC_BY_NC_4), ("active", licenses.LICENSE_COMMERCIAL)])
def test_obsolete_multipart_field_cannot_override_photo_license(client, db, queue, plan, code):
    set_plan(db, queue.owner, plan)
    response = client.post(URL, data={"request_id": str(uuid4()), "source_rights": "external"},
                           files={"file": ("pet.png", image(), "image/png")})
    assert response.status_code == 202
    assert response.json()["license"]["code"] == db.query(PetPhotoJob).one().license == code
    assert "source_rights" not in response.json()


def test_legacy_job_keeps_its_source_license_on_retry_and_save(client, db, queue):
    set_plan(db, queue.owner, "active")
    request_id = str(uuid4())
    job = PetPhotoJob(user_id=queue.owner.id, request_id=request_id, license=licenses.LICENSE_SOURCE,
                      status="completed", result={"species": "cat", "config": LEGACY_CAT}, credits_charged=5,
                      pro_priority=False)
    db.add(job)
    db.commit()
    receipt = submit(client, request_id).json()
    assert receipt["id"] == job.id and receipt["license"]["code"] == licenses.LICENSE_SOURCE
    assert receipt == status(client, receipt).json()
    assert receipt["result"]["config"] == CAT and job.result["config"] == LEGACY_CAT
    assert queue.owner.credits == 20 and not db.query(CreditLog).count()
    queue.workers.assert_not_called()
    save = {**payload(), "is_public": True, "photo_job_id": job.id}
    assert client.post("/api/pets", json={**save, "source_rights": "original"}).status_code == 422
    saved = client.post("/api/pets", json=save).json()
    assert saved["source_type"] == "image-to-pet" and saved["license"]["code"] == licenses.LICENSE_SOURCE
    assert saved["license"]["public_license"] == licenses.LICENSE_CC_BY_NC_4
    assert saved["license"]["commercial_licensee_user_id"] is None


@pytest.mark.parametrize("fmt", ["JPEG", "WEBP"])
def test_square_photo_is_accepted_by_decoded_format(client, queue, fmt):
    stream = BytesIO()
    Image.new("RGB", (768, 768), "orange").save(stream, fmt)
    # An upload's filename and declared MIME type need not match its contents.
    assert submit(client, content=stream.getvalue()).status_code == 202
    queue.normal.enqueue_call.assert_called_once()


@pytest.mark.parametrize("size", [(767, 768), (768, 767), (769, 768), (768, 769),
                                  (512, 512), (800, 800), (1600, 1200)])
def test_wrong_dimensions_rejected_before_charge_or_dispatch(client, db, queue, size):
    response = submit(client, content=image(size))
    assert response.status_code == 422 and response.json()["detail"] == "invalid_image"
    assert queue.owner.credits == 20
    assert not db.query(CreditLog).count() and not db.query(PetPhotoJob).count()
    queue.workers.assert_not_called()
    queue.redis.pipeline.assert_not_called()


def test_validation_and_insufficient_balance_do_not_dispatch(client, db, queue):
    animated = BytesIO()
    Image.new("RGB", (768, 768), "orange").save(animated, "PNG", save_all=True,
                                              append_images=[Image.new("RGB", (768, 768), "white")])
    photo = image()
    for invalid in (b"not a photo", photo[:len(photo) // 2], animated.getvalue()):
        response = submit(client, content=invalid)
        assert response.status_code == 422 and response.json()["detail"] == "invalid_image"
    assert submit(client, request_id="bad").status_code == 422
    assert submit(client, content=b"x" * (512 * 1024)).status_code == 413
    queue.owner.credits = 4
    db.commit()
    denied = submit(client)
    assert denied.status_code == 403 and denied.json()["detail"] == "insufficient_credits"
    queue.workers.assert_not_called()
    assert queue.owner.credits == 4 and not db.query(CreditLog).count() and not db.query(PetPhotoJob).count()


def test_space_hold_protects_the_last_reserved_credit(client, db, queue):
    queue.owner.credits = 5
    db.add(SpaceCreditAuthorization(id="auth", user_id="A", world_id="w", entity_id="e",
                                    request_digest=bytes(32), max_credits=1, enabled=True))
    db.flush()
    hold = SpaceCreditReservation(id="hold", authorization_id="auth", user_id="A", state="reserved")
    db.add(hold)
    db.commit()
    assert submit(client).json()["detail"] == "insufficient_credits"
    assert queue.owner.credits == 5 and not db.query(CreditLog).count()
    hold.state = "released"
    db.commit()
    assert submit(client).status_code == 202 and queue.owner.credits == 0


@pytest.mark.parametrize("disconnected", [False, True])
def test_missing_worker_or_unreachable_queue_never_charges(client, db, queue, disconnected):
    queue.workers.return_value = []
    if disconnected:
        queue.workers.side_effect = RedisError()
    response = submit(client)
    assert response.status_code == 503 and response.json()["detail"] == "worker_unavailable"
    queue.redis.pipeline.assert_not_called()
    assert queue.owner.credits == 20 and not db.query(CreditLog).count() and not db.query(PetPhotoJob).count()


@pytest.mark.parametrize(("species", "reason"), [
    ("multiple", "multiple_pets"), ("other", "no_clear_cat_or_dog"), ("rabbit", "not_a_single_pet"),
])
def test_worker_rejection_survives_background_settlement(client, db, queue, sweep, monkeypatch, species, reason):
    job = submit(client, auto_save=True, is_public=True, public_license_consent=True, retain_reference=True).json()
    monkeypatch.setattr(worker, "get_current_job", lambda: SimpleNamespace(connection=queue.redis))
    queue.redis.getdel.return_value = image()
    monkeypatch.setattr(pet_inference, "_describe", lambda _: {"species": species, "description": "private"})
    result = worker.generate(job["id"])
    assert result == {"error": reason}
    queue.redis.getdel.assert_called_once_with(photo.INPUT_PREFIX + job["id"])
    queue.task.get_status.return_value = "finished"
    queue.task.return_value.return_value = result
    sweep()
    receipt = status(client, job).json()
    assert receipt["status"] == "failed" and receipt["error"] == reason and receipt["credits_refunded"]
    assert not db.query(Pet).count() and not db.query(PetReferenceImage).count()
    assert queue.owner.credits == 20


def test_worker_separates_invalid_images_and_keeps_unexpected_errors_private(monkeypatch):
    redis = Mock()
    monkeypatch.setattr(worker, "get_current_job", lambda: SimpleNamespace(connection=redis))
    redis.getdel.return_value = b"invalid bytes"
    assert worker.generate("id") == {"error": "invalid_image"}
    monkeypatch.setattr(pet_inference, "infer_pet", Mock(side_effect=ValueError("private image details")))
    assert worker.generate("id") == {"error": "generation_failed"}


@pytest.mark.parametrize("failure", [
    "enqueue", "failed", "canceled", "stopped", "invalid", "not_a_single_pet", "multiple_pets",
    "no_clear_cat_or_dog", "invalid_image", "private image details", ["multiple_pets"],
    "photo_expired", "pet_model_unavailable",
])
def test_failures_refund_once_and_cannot_authorize_saves(client, db, queue, failure):
    if failure == "enqueue":
        queue.redis.pipeline.return_value.execute.side_effect = RedisError()
    job = submit(client).json()
    if failure == "invalid":
        queue.task.return_value.return_value = {"species": "cat", "config": dict(CAT, rawPhoto="private")}
    else:
        queue.task.return_value.return_value = {"error": failure}
    queue.task.get_status.return_value = failure if failure in ("failed", "canceled", "stopped") else "finished"
    failed = status(client, job).json()
    assert failed["status"] == "failed" and failed["credits_refunded"] and failed["result"] is None
    photo_errors = ("not_a_single_pet", "multiple_pets", "no_clear_cat_or_dog", "invalid_image")
    assert failed["error"] == (failure if failure in photo_errors else "generation_failed")
    assert "monitor_failure" not in failed
    assert db.get(PetPhotoJob, job["id"]).monitor_failure == {
        "enqueue": "enqueue_failed", "failed": "rq_failed", "stopped": "rq_stopped", "canceled": "rq_canceled",
        "invalid": "invalid_result", "photo_expired": "photo_expired", "pet_model_unavailable": "pet_model_unavailable",
    }.get(str(failure))
    assert status(client, job).json() == submit(client, job["request_id"]).json() == failed
    assert queue.owner.credits == 20
    assert sorted((entry.action, entry.amount) for entry in db.query(CreditLog)) == [("generation", -5), ("refund", 5)]
    queue.redis.delete.assert_called_once_with(photo.INPUT_PREFIX + job["id"], photo.REFERENCE_PREFIX + job["id"])
    save = client.post("/api/pets", json={**payload(), "photo_job_id": job["id"]})
    assert save.status_code == 422 and save.json()["detail"] == "invalid_photo_job"


def test_missing_job_grace_and_queue_timeout(client, db, queue):
    job = submit(client).json()
    queue.fetch.side_effect = NoSuchJobError()
    assert status(client, job).json()["status"] == "pending"
    queue.fetch.side_effect = queue.redis.eval.side_effect = RedisError()
    assert status(client, job).json()["queue_position"] is None
    stored = db.get(PetPhotoJob, job["id"])
    stored.created_at -= timedelta(hours=1)
    db.commit()
    assert status(client, job).json()["credits_refunded"]
    assert stored.monitor_failure == "settlement_timeout"
    assert queue.owner.credits == 20


def test_pro_promotion_updates_priority_without_rebilling_or_upgrading_rights(client, db, queue, monkeypatch):
    job = submit(client).json()
    set_plan(db, queue.owner, "active")
    promote = Mock(return_value=1)
    monkeypatch.setattr(photo, "promote_job", promote)
    for _ in range(2):
        assert status(client, job).json()["license"]["code"] == licenses.LICENSE_CC_BY_NC_4
    promote.assert_called_once_with(queue.redis, job["id"], photo._rq_id(job["id"]), photo.QUEUE)
    assert db.get(PetPhotoJob, job["id"]).pro_priority
    assert queue.owner.credits == 15 and db.query(CreditLog).count() == 1
    queue.normal.enqueue_call.assert_called_once()
    queue.high.enqueue_call.assert_not_called()
    assert submit(client).status_code == 202
    queue.high.enqueue_call.assert_called_once()
    assert submit(client).status_code == 429 and queue.owner.credits == 10


def test_upgrade_unlocks_private_saving_without_changing_a_free_photo_license(client, db, queue):
    job = submit(client).json()
    queue.task.get_status.return_value = "finished"
    queue.task.return_value.return_value = {"species": "cat", "config": CAT}
    assert status(client, job).json()["status"] == "completed"
    save = {**payload(), "is_public": False, "photo_job_id": job["id"]}
    assert_private_pro_required(client.post("/api/pets", json=save))
    set_plan(db, queue.owner, "active")
    saved = client.post("/api/pets", json=save)
    assert saved.status_code == 201 and not saved.json()["is_public"]
    grant = saved.json()["license"]
    assert grant["code"] == licenses.LICENSE_CC_BY_NC_4 and grant["public_license"] is None
    assert queue.owner.credits == 15 and db.query(CreditLog).count() == db.query(Pet).count() == 1


def test_completed_job_binds_species_owner_and_license_even_after_plan_expiry(client, db, login, queue):
    set_plan(db, queue.owner, "active")
    job = submit(client, is_public=False).json()
    assert job["license"]["code"] == licenses.LICENSE_COMMERCIAL
    save = {**payload(), "is_public": False, "photo_job_id": job["id"]}
    queue.task.get_status.return_value = "started"
    assert status(client, job).json()["status"] == "processing"
    assert client.post("/api/pets", json=save).status_code == 422
    queue.task.get_status.return_value = "finished"
    result = {"species": "cat", "config": CAT}
    queue.task.return_value.return_value = {**result, "extra": "private worker output"}
    response = status(client, job)
    assert "no-store" in response.headers["cache-control"]
    assert response.json()["status"] == "completed" and response.json()["result"] == result
    assert submit(client, job["request_id"]).json() == response.json()
    assert not db.query(Pet).count() and queue.owner.credits == 15
    login("B")
    assert status(client, job).status_code == 404
    assert client.post("/api/pets", json={**save, "is_public": True}).status_code == 422
    login("A")
    assert client.post("/api/pets", json={**save, **payload(species="dog")}).status_code == 422
    set_plan(db, queue.owner, "expired")
    assert_private_pro_required(client.post("/api/pets", json=save))
    assert not db.query(Pet).count()
    assert status(client, job).json()["license"] == job["license"]
    saved = client.post("/api/pets", json={**save, "is_public": True, "config": dict(CAT, cheeks="full")})
    assert saved.status_code == 201 and saved.json()["is_public"] and saved.json()["source_type"] == "image-to-pet"
    assert status(client, job).json()["is_public"] is False
    grant = saved.json()["license"]
    assert grant["code"] == licenses.LICENSE_COMMERCIAL and grant["public_license"] == licenses.LICENSE_CC_BY_NC_4
    assert grant["commercial_licensee_user_id"] == "A"
    assert job["id"] not in saved.text and queue.owner.credits == 15 and db.query(CreditLog).count() == 1
