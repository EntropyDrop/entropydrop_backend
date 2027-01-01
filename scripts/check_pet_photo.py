"""Pet generation browser checks with a disposable database and an optional offline queue."""
import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time


def offline_queue(photo, frontend):
    """Replace only the queue boundary. Exercise real upload, settlement, listing and editing."""
    from unittest.mock import Mock
    from pet_inference.appearance import PRESETS

    examples = frontend / "public/images/pet-examples"
    os.environ.update(PET_TEST_CAT=str(examples / "ragdoll-front.webp"),
                      PET_TEST_DOG=str(examples / "shiba-front.webp"))
    results = iter([
        {"species": "cat", "config": PRESETS["cat"]["ragdoll"]},
        {"species": "dog", "config": PRESETS["dog"]["shiba"]},
        {"error": "no_clear_cat_or_dog"},
    ])
    tasks = {}

    references = {}

    def settle(job, result):
        task = Mock()
        task.get_status.side_effect = ["started", "finished"]
        task.return_value.return_value = result
        tasks[photo._rq_id(job.id, bool(job.text_species))] = task

    def enqueue(job, image, reference):
        if reference is not None:
            references[photo.REFERENCE_PREFIX + job.id] = reference
        settle(job, next(results))

    def enqueue_text(job, prompt):
        assert prompt.strip() and job.retain_generation_details
        species = job.text_species
        preset = {"dog": "shiba", "cat": "ragdoll"}[species]
        references[photo.TEXT_PROMPT_PREFIX + job.id] = prompt.encode()
        if prompt == "画一台蓝色的收音机，画面里没有动物。":
            settle(job, {"error": "pet_text_rejected"})
        else:
            settle(job, {"species": species, "config": PRESETS[species][preset]})

    photo.connection = Mock()
    photo.connection.get.side_effect = references.get
    photo.connection.delete.side_effect = lambda *keys: sum(references.pop(key, None) is not None for key in keys)
    photo.connection.eval.return_value = 0
    photo.Worker = Mock()
    photo.Worker.all_keys.return_value = ["test-worker"]
    photo.connection.pipeline.return_value.execute.return_value = [1, 0, 0]
    photo.Worker.all.return_value = [object()]
    photo._queue = Mock()
    photo._enqueue = enqueue
    photo._text_queue = Mock()
    photo._enqueue_text = enqueue_text
    photo.Job = Mock()
    photo.Job.fetch.side_effect = lambda key, **kwargs: tasks[key]


def check(root, offline, text=False):
    frontend = Path(os.environ.get("PET_FRONTEND_TEST_DIR", "../entropydrop_frontend")).resolve()
    if offline:
        os.environ.update(ENV_FILE="/dev/null", JWT_ALGORITHM="HS256", PET_PHOTO_ENABLED="true",
                          PET_TEXT_ENABLED="true" if text else "false",
                          VITE_PET_PHOTO_ENABLED="true")
    os.environ.update(ENVIRONMENT="development", DATABASE_URL=f"sqlite:///{root}/photo.db",
                      JWT_SECRET_KEY=secrets.token_urlsafe(48), SPACE_SERVICE_URL="")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fastapi import FastAPI
    import uvicorn
    import auth
    from database import Base, SessionLocal, engine
    from models import CreditLog, User, Pet, PetPhotoJob, PetReferenceImage, PetTextPrompt
    from routers import pets
    import pet_photo

    assert pet_photo.enabled()
    if offline:
        offline_queue(pet_photo, frontend)
    else:
        assert pet_photo.connection.connection_pool.connection_kwargs["host"] in {"127.0.0.1", "localhost"}
        assert pet_photo.Worker.all(queue=pet_photo._queue(False), serializer=pet_photo.JSONSerializer)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        now = datetime.now(timezone.utc)
        extra = 5 if text else 0
        db.add(User(id="Photo", username="Photo", email="photo@example.invalid", terms_agreed=True, credits=10 + extra,
                    last_login_date=now.date()))
        db.add(User(id="PhotoPro", username="PhotoPro", email="photo-pro@example.invalid", terms_agreed=True,
                    credits=5 + extra, pro_level="pro-plus", pro_expires_at=now + timedelta(days=1), last_login_date=now.date()))
        db.commit()
    app = FastAPI()
    app.include_router(pet_photo.router)
    app.include_router(pets.router)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            subprocess.run(["node", "scripts/check-pet-photo.mjs"], check=True, timeout=240,
                           cwd=frontend,
                           env={**os.environ, "VITE_API_BASE_URL": "http://127.0.0.1:" + str(sock.getsockname()[1]),
                                "PET_TEXT_BROWSER_TEST": "1" if text else "0",
                                "PET_PHOTO_TEST_TOKEN": auth.create_access_token({"sub": "Photo"}),
                                "PET_PHOTO_PRO_TOKEN": auth.create_access_token({"sub": "PhotoPro"})})
            with SessionLocal() as db:
                attempts, refunds = (6, 2) if text else (3, 1)
                assert db.query(PetPhotoJob).count() == attempts
                assert db.query(PetPhotoJob).filter_by(credits_refunded=True).count() == refunds
                assert db.get(User, "Photo").credits == 5
                assert db.get(User, "PhotoPro").credits == 0
                assert sorted(row.amount for row in db.query(CreditLog)) == [-5] * attempts + [5] * refunds
                assert db.query(Pet).filter_by(source_type="image-to-pet", user_id="Photo").one().is_public
                assert not db.query(Pet).filter_by(source_type="image-to-pet", user_id="PhotoPro").one().is_public
                if text:
                    assert db.query(PetReferenceImage).count() == 2
                    assert db.query(PetTextPrompt).count() == 2
                    rejected = db.query(PetPhotoJob).filter_by(error="pet_text_rejected").one()
                    assert rejected.credits_refunded and rejected.saved_pet_id is None and rejected.result is None
                    assert db.query(CreditLog).filter_by(idempotency_key="pet-refund:" + rejected.id).count() == 1
                    assert db.query(Pet).filter_by(source_type="text-to-pet", user_id="Photo").one().is_public
                    assert not db.query(Pet).filter_by(source_type="text-to-pet", user_id="PhotoPro").one().is_public
                print("PASS free public pet, Pro private pet,", attempts - refunds, "net charges,", refunds, "refunds")
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Use local fixtures instead of Redis and the GPU worker")
    parser.add_argument("--text", action="store_true", help="Also test text generation with the offline queue")
    args = parser.parse_args()
    if args.text and not args.offline:
        parser.error("--text requires --offline")
    with tempfile.TemporaryDirectory() as root:
        check(root, args.offline, args.text)
