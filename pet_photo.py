"""Photo and text pet queues with shared receipts, accounting and settlement."""
import asyncio
from datetime import datetime, timezone
from io import BytesIO
import json
import logging
import math
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry
from rq import Queue, Worker
from rq.exceptions import NoSuchJobError
from rq.job import Job
from rq.serializers import JSONSerializer
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

import auth
import pet_text_worker as text_worker
from config import pet_photo_development, pet_photo_enabled as enabled, settings
from credit_balance import available_balance
from database import get_db, SessionLocal
from generation_priority import promote_job
from ids import generate_base58_id
from licenses import generated_license
from media_validation import GENERATION_IMAGE_SIZE
from models import CreditLog, PetPhotoJob, PetReferenceImage, PetTextPrompt, User
from pet_inference import _thumbnail
from pet_photo_worker import HIGH_QUEUE, INPUT_PREFIX, QUEUE, photo_error_code
from routers.generate import QUEUE_POSITION_SCRIPT
from routers.pets import (
    NewPet, insert_pet, lock_owner, private_response, require_create_access, require_save_access,
    utc_timestamp, validate_config,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/pets", tags=["pets"], dependencies=[Depends(private_response)])
COST = 5
WAIT_SECONDS = 900
RUN_SECONDS = 75
ACTIVE = ("pending", "processing")
HISTORY_LIMIT = 12
REFERENCE_PREFIX = "pet-photo:reference:"
SETTLEMENT_TIMEOUT = WAIT_SECONDS + RUN_SECONDS + 15
TEXT_PROMPT_PREFIX = "pet-text:prompt:"
TEXT_SETTLEMENT_TIMEOUT = WAIT_SECONDS + text_worker.RUN_SECONDS + 15


def _connect():
    if not enabled():
        return None
    url = settings.PET_PHOTO_REDIS_URL
    if not url and pet_photo_development():
        url = "redis://127.0.0.1:16379/0"
    # Build a lazy pool. Do not retry an ambiguous enqueue or block startup on Redis recovery.
    return Redis.from_url(url, socket_connect_timeout=2, socket_timeout=3, retry=Retry(NoBackoff(), 0))


connection = _connect()


def require_memory_only():
    # Recheck before each new charge. A restart can change persistence after the API has started.
    if not pet_photo_development() and connection.config_get("save", "appendonly") != {"save": "", "appendonly": "no"}:
        raise RedisError("Pet photo Redis must disable RDB and AOF")


def _deleted_result(job):
    # A successful auto-save always commits the original pet and receipt together.
    # Earlier deletes nulled only the link. Preview-only jobs never had a link.
    return job.status == "completed" and job.auto_save and job.saved_pet_id is None


def photo_license_for_save(db, user, job_id, species):
    # Serialize a copy with deletion of the original receipt's design.
    job = (db.query(PetPhotoJob).filter_by(id=job_id, user_id=user.id, status="completed")
           .with_for_update().populate_existing().first())
    design = _validated_result(job.result) if job and not _deleted_result(job) else None
    if not design or job.credits_refunded or design["species"] != species:
        raise HTTPException(422, "invalid_photo_job")
    return job.license


def _queue(priority):
    return Queue(HIGH_QUEUE if priority else QUEUE, connection=connection, serializer=JSONSerializer)


def _text_queue(priority):
    name = text_worker.HIGH_QUEUE if priority else text_worker.QUEUE
    return Queue(name, connection=connection, serializer=JSONSerializer)


def _rq_id(job_id, text=False):
    return f"generation_{job_id}_" + ("text_to_pet" if text else "image_to_pet")


def _enqueue_text(job, prompt):
    # Keep text out of RQ arguments, results, receipts and logs.
    payload = {"species": job.text_species, "prompt": prompt}
    pipe = connection.pipeline(transaction=True)
    pipe.multi()
    if job.retain_generation_details:
        # Use the user's exact submission at settlement, never a worker-supplied caption.
        pipe.set(TEXT_PROMPT_PREFIX + job.id, prompt, ex=TEXT_SETTLEMENT_TIMEOUT)
    pipe.set(text_worker.INPUT_PREFIX + job.id, json.dumps(payload), ex=WAIT_SECONDS)
    _text_queue(job.pro_priority).enqueue_call(
        "pet_text_worker.generate", args=(job.id,), job_id=_rq_id(job.id, True),
        timeout=text_worker.RUN_SECONDS, ttl=WAIT_SECONDS, result_ttl=86400, failure_ttl=3600, pipeline=pipe,
    )
    pipe.execute()


def _enqueue(job, image, reference=None):
    pipe = connection.pipeline(transaction=True)
    # RQ 2.x starts MULTI if the caller hasn't already done so. Redis
    # rejects a late MULTI once SET is staged on the pipeline.
    pipe.multi()
    pipe.set(INPUT_PREFIX + job.id, image, ex=WAIT_SECONDS)
    if reference is not None:
        # The worker consumes its own input. Only successful settlement may
        # persist this separate copy, never the untrusted upload or its metadata.
        pipe.set(REFERENCE_PREFIX + job.id, reference, ex=SETTLEMENT_TIMEOUT)
    _queue(job.pro_priority).enqueue_call(
        "pet_photo_worker.generate", args=(job.id,), job_id=_rq_id(job.id),
        timeout=RUN_SECONDS, ttl=WAIT_SECONDS, result_ttl=86400, failure_ttl=3600, pipeline=pipe,
    )
    pipe.execute()


def _clear_inputs(job_id, text, retain_details):
    try:
        if text:
            keys = [text_worker.INPUT_PREFIX + job_id]
            if retain_details:
                keys.append(TEXT_PROMPT_PREFIX + job_id)
            connection.delete(*keys)
        else:
            connection.delete(INPUT_PREFIX + job_id, REFERENCE_PREFIX + job_id)
    except RedisError:
        pass  # All staged inputs expire independently if cleanup fails.


def _fail(db, job, reason, *, diagnostic=None):
    # Caller holds the receipt lock. Refund and terminal state are a single commit.
    if job.status not in ACTIVE:
        return
    user = db.query(User).filter_by(id=job.user_id).with_for_update().populate_existing().one()
    user.credits += job.credits_charged
    db.add(CreditLog(user_id=user.id, amount=job.credits_charged, action="refund",
                     idempotency_key="pet-refund:" + job.id, source="Pet Generation Refund: " + job.id))
    job.credits_refunded = True
    job.status = "failed"
    job.error = reason
    job.monitor_failure = diagnostic
    job.finished_at = datetime.now(timezone.utc)
    job_id = job.id
    text, retain_details = bool(job.text_species), job.retain_generation_details
    db.commit()
    _clear_inputs(job_id, text, retain_details)


def _locked(db, job_id):
    return db.query(PetPhotoJob).filter_by(id=job_id).with_for_update().populate_existing().first()


def _validated_result(result):
    if not isinstance(result, dict) or result.get("species") not in ("cat", "dog") or not isinstance(result.get("config"), dict):
        return None
    try:
        config = validate_config(result["species"], result["config"])
    except (HTTPException, KeyError, TypeError, ValueError):
        return None
    return {"species": result["species"], "config": config}


def _text_prompt(job_id):
    # Read the exact, opted-in submission. Keep it until commit so retries can
    # recover it. A direct text job never creates or requires a reference JPEG.
    raw = connection.get(TEXT_PROMPT_PREFIX + job_id)
    if not isinstance(raw, bytes):
        raise ValueError("pet_prompt_unavailable")
    return text_worker.display_prompt(raw.decode("utf8"))


def _complete(db, job, design):
    # The receipt lock makes a concurrent poll and background sweep share one insert.
    # Only the original submission controls publication, never worker output or a retry.
    job_id = job.id
    prompt = reference = None
    if job.auto_save:
        if job.is_public is None:
            return _fail(db, job, "generation_failed", diagnostic="missing_visibility")
        # Read before inserting, and keep the key until the transaction commits
        # so a retry after a database rollback can still attach the photo.
        if not job.text_species:
            reference = connection.get(REFERENCE_PREFIX + job_id)
        elif job.retain_generation_details:
            try:
                prompt = _text_prompt(job_id)
            except ValueError:
                return _fail(db, job, "generation_failed", diagnostic="pet_prompt_unavailable")
        try:
            owner = lock_owner(db, job.user_id)
            require_create_access(db, owner, job.is_public)
        except HTTPException as error:
            return _fail(db, job, error.detail)
        pet_id = generate_base58_id()
        data = NewPet(
            **design, schema_version=1, name=f"{design['species'].title()} {pet_id[-4:]}",
            is_public=job.is_public, photo_job_id=job.id,
        )
        pet = insert_pet(db, owner, data, job.license, pet_id=pet_id)
        if prompt is not None:
            db.add(PetTextPrompt(pet_id=pet.id, prompt=prompt))
        elif reference is not None:
            db.add(PetReferenceImage(pet_id=pet.id, jpeg=reference))
        job.saved_pet_id = pet.id
    job.result = design
    job.status = "completed"
    job.finished_at = datetime.now(timezone.utc)
    text, retain_details = bool(job.text_species), job.retain_generation_details
    try:
        db.commit()
    except SQLAlchemyError as error:
        if reference is None and prompt is None:
            raise
        # SQLAlchemy can print the bound prompt and image in the traceback.
        # Both the HTTP poll and background sweep log unhandled exceptions.
        db.rollback()
        raise RuntimeError(f"Pet attachment commit failed ({type(error).__name__})") from None
    _clear_inputs(job_id, text, retain_details)


def _reconcile(db, job_id):
    job = _locked(db, job_id)
    if not job or job.status not in ACTIVE:
        return
    age = (datetime.now(timezone.utc) - job.created_at.replace(tzinfo=timezone.utc)).total_seconds()
    text = bool(job.text_species)
    task_id = _rq_id(job.id, text)
    try:
        task = Job.fetch(task_id, connection=connection, serializer=JSONSerializer)
        status = task.get_status()
        if status == "finished":
            result = task.return_value()
            design = _validated_result(result)
            if design is None:
                reason = result.get("error") if isinstance(result, dict) else None
                # Only service-defined codes may reach Monitor. Never store arbitrary worker output.
                diagnostic = reason if reason in (
                    "photo_expired", "pet_model_unavailable", "pet_text_expired", "pet_text_rejected",
                    "pet_reference_unavailable", "pet_reference_rejected", "pet_species_mismatch",
                ) else None
                if reason is None:
                    diagnostic = "invalid_result"
                if text:
                    rejected = diagnostic in ("pet_text_rejected", "pet_reference_rejected", "pet_species_mismatch")
                    reason = "pet_text_rejected" if rejected else "generation_failed"
                else:
                    reason = photo_error_code(reason)
                return _fail(db, job, reason, diagnostic=diagnostic)
            if text and design["species"] != job.text_species:
                return _fail(db, job, "pet_text_rejected", diagnostic="pet_species_mismatch")
            return _complete(db, job, design)
        if status in ("failed", "stopped", "canceled"):
            return _fail(db, job, "generation_failed", diagnostic="rq_" + status)
        if status == "started" and job.status == "pending":
            job.status = "processing"
            db.commit()
        elif status == "queued" and not job.pro_priority and db.get(User, job.user_id).is_pro_active:
            # Same atomic, in-place Pro upgrade as the skin queue. No second dispatch.
            if promote_job(connection, job.id, task_id, text_worker.QUEUE if text else QUEUE):
                job.pro_priority = True
                db.commit()
    except NoSuchJobError:
        # Allow the HTTP handler time to commit the charge and enqueue.
        if age > 30:
            return _fail(db, job, "generation_failed", diagnostic="rq_missing")
    except RedisError:
        pass
    deadline = TEXT_SETTLEMENT_TIMEOUT if text else SETTLEMENT_TIMEOUT
    if age > deadline:
        return _fail(db, job, "generation_failed", diagnostic="settlement_timeout")
    db.commit()


def _sweep():
    with SessionLocal() as db:
        ids = db.query(PetPhotoJob.id).filter(PetPhotoJob.status.in_(ACTIVE)).all()
        for (job_id,) in ids:
            try:
                _reconcile(db, job_id)
            except Exception:
                db.rollback()
                logger.exception("Pet job reconciliation failed for %s", job_id)


async def reconcile_loop():
    # Run in the singleton background service, or in local uvicorn during development.
    while True:
        try:
            await asyncio.to_thread(_sweep)
        except Exception:
            logger.exception("Could not query active pet jobs")
        await asyncio.sleep(5)


def _source(job):
    return {"mode": "text", "species": job.text_species} if job.text_species else {}


def _describe(job):
    ahead = 0
    deleted = _deleted_result(job)
    if job.status == "pending":
        try:
            group = text_worker.QUEUE if job.text_species else QUEUE
            ahead = int(connection.eval(QUEUE_POSITION_SCRIPT, 2, "rq:queue:high_" + group,
                                        "rq:queue:" + group, _rq_id(job.id, job.text_species)))
        except RedisError:
            ahead = None
    return {**_source(job), "id": job.id, "request_id": job.request_id, "status": job.status,
            "queue_position": ahead, "credits_charged": job.credits_charged,
            "credits_refunded": job.credits_refunded, "license": {"code": job.license},
            "is_public": job.is_public, "saved_pet_id": job.saved_pet_id,
            "result": None if deleted else _validated_result(job.result), "error": job.error,
            **({"deleted": True} if deleted else {})}


@router.post("/photo-jobs", status_code=202)
def create_photo_job(request_id: UUID = Form(...), file: UploadFile = File(...),
                     db: Session = Depends(get_db), user: User = Depends(auth.get_current_user),
                     is_public: Annotated[bool | None, Form(description="Pet visibility, required for auto_save")] = None,
                     auto_save: Annotated[bool, Form(description="Save the generated pet to My Pets")] = False,
                     retain_reference: Annotated[bool, Form(description="Keep the processed reference with the pet")] = False,
                     public_license_consent: Annotated[bool, Form(
                         description="Consent to publish the pet design and any retained reference image "
                                     "and allow EntropyDrop to use both for model training. "
                                     "CC BY-NC 4.0 applies to the pet design only."
                     )] = False):
    # Validate/decode before taking the balance lock. Never enqueue original metadata.
    if retain_reference and not auto_save:
        raise HTTPException(422, "reference_requires_auto_save")
    reference = None
    try:
        photo = _thumbnail(file.file.read(512 * 1024), required_size=GENERATION_IMAGE_SIZE)
        buffer = BytesIO()
        photo.save(buffer, format="PNG")
        if retain_reference:
            clean = BytesIO()
            photo.save(clean, format="JPEG", quality=90, optimize=True)
            reference = clean.getvalue()
    except ValueError:
        raise HTTPException(422, "invalid_image") from None

    return _submit(db, user, request_id, is_public, auto_save, public_license_consent,
                   image=buffer.getvalue(), reference=reference)


async def _check_text_form(request: Request):
    # FastAPI already parsed the form. Reject accidental uploads, duplicate
    # visibility/consent fields and unsupported options before charging.
    form = await request.form()
    allowed = {"request_id", "species", "prompt", "is_public", "public_license_consent", "retain_generation_details"}
    if (len(form.multi_items()) != len(form) or not set(form).issubset(allowed)
            or any(not isinstance(value, str) for value in form.values())):
        raise HTTPException(422, "invalid_pet_prompt")


@router.post("/text-jobs", status_code=202, dependencies=[Depends(_check_text_form)])
def create_text_job(request_id: UUID = Form(...), species: Literal["cat", "dog"] = Form(...),
                    prompt: str = Form(...), is_public: bool = Form(...),
                    public_license_consent: bool = Form(False),
                    db: Session = Depends(get_db), user: User = Depends(auth.get_current_user),
                    retain_generation_details: Annotated[bool, Form(
                        description="Save the original prompt with the pet, using the pet's visibility"
                    )] = False):
    try:
        prompt = text_worker.display_prompt(prompt)
    except ValueError:
        raise HTTPException(422, "invalid_pet_prompt") from None
    return _submit(db, user, request_id, is_public, True, public_license_consent,
                   text_species=species, prompt=prompt, retain_details=retain_generation_details)


def _submit(db, user, request_id, is_public, auto_save, public_license_consent, *,
            image=None, reference=None, text_species=None, prompt=None, retain_details=False):
    owner = lock_owner(db, user.id)
    prior = db.query(PetPhotoJob).filter_by(user_id=owner.id, request_id=str(request_id)).first()
    if prior:
        if prior.text_species != text_species:
            raise HTTPException(409, "pet_request_conflict")
        return _describe(prior)
    if text_species and not settings.PET_TEXT_ENABLED:
        raise HTTPException(503, "worker_unavailable")
    if auto_save:
        if is_public is None:
            raise HTTPException(422, "invalid_pet")
        # A replay returns its original receipt above. Only a new public save grants a license.
        if is_public and not public_license_consent:
            raise HTTPException(400, "pet_public_consent_required")
        require_create_access(db, owner, is_public)
    elif is_public is not None:
        require_save_access(owner, is_public)
    active = db.query(PetPhotoJob).filter(PetPhotoJob.status.in_(ACTIVE))
    if active.filter_by(user_id=owner.id).count() >= (2 if owner.is_pro_active else 1):
        raise HTTPException(429, "pet_queue_full")
    if available_balance(db, owner) < COST:
        raise HTTPException(403, "insufficient_credits")
    try:
        require_memory_only()
        queue = _text_queue if text_species else _queue
        if not Worker.all(queue=queue(owner.is_pro_active), serializer=JSONSerializer):
            raise HTTPException(503, "worker_unavailable")
    except RedisError:
        raise HTTPException(503, "worker_unavailable") from None

    job_id = generate_base58_id()
    job = PetPhotoJob(id=job_id, user_id=owner.id, request_id=str(request_id), status="pending",
                      credits_charged=COST, pro_priority=owner.is_pro_active, license=generated_license(owner),
                      is_public=is_public, auto_save=auto_save, text_species=text_species,
                      retain_generation_details=retain_details)
    owner.credits -= COST
    db.add(job)
    db.add(CreditLog(user_id=owner.id, amount=-COST, action="generation",
                     idempotency_key="pet-generation:" + job_id, source="Pet Generation: " + job_id))
    db.commit()
    try:
        if text_species:
            _enqueue_text(job, prompt)
        else:
            _enqueue(job, image, reference)
    except Exception:
        # Pipeline errors can quote the SET command, which contains the input.
        logger.error("Could not enqueue pet job %s", job_id)
        db.rollback()
        stored = _locked(db, job_id)
        if stored and stored.status == "pending":
            _fail(db, stored, "generation_failed", diagnostic="enqueue_failed")
    return _describe(job)


@router.get("/photo-jobs")
def recent_photo_jobs(db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    # Read completed snapshots only. A history visit never contacts RQ or changes a receipt.
    jobs = db.query(PetPhotoJob.id, PetPhotoJob.created_at, PetPhotoJob.license,
                    PetPhotoJob.is_public, PetPhotoJob.saved_pet_id, PetPhotoJob.result,
                    PetPhotoJob.text_species).filter(
        PetPhotoJob.user_id == user.id, PetPhotoJob.status == "completed",
        PetPhotoJob.credits_refunded.is_(False), PetPhotoJob.result.is_not(None),
        PetPhotoJob.auto_save.is_(False) | PetPhotoJob.saved_pet_id.is_not(None),
    ).order_by(PetPhotoJob.created_at.desc(), PetPhotoJob.id.desc())
    items = []
    for job in jobs.yield_per(HISTORY_LIMIT):
        design = _validated_result(job.result)
        if design is None:
            continue
        items.append({**_source(job), "id": job.id, "created_at": utc_timestamp(job.created_at).astimezone(timezone.utc),
                      "license": {"code": job.license}, "is_public": job.is_public,
                      "saved_pet_id": job.saved_pet_id, "result": design})
        if len(items) == HISTORY_LIMIT:
            break
    return {"items": items, **({"text_enabled": True} if settings.PET_TEXT_ENABLED else {})}


def _estimated_minutes(workers: list[str], online: int, ahead: int) -> int | None:
    # Use the same counters as RQ's Worker.refresh(), without loading individual jobs.
    try:
        pipe = connection.pipeline(transaction=False)
        for key in workers:
            pipe.hmget(key, "total_working_time", "successful_job_count", "failed_job_count")
        samples = pipe.execute()
    except RedisError:
        return None
    seconds = 0.0
    jobs = 0
    for elapsed, succeeded, failed in samples:
        try:
            duration = float(elapsed or 0)
            completed = int(succeeded or 0) + int(failed or 0)
        except (TypeError, ValueError):
            continue
        if duration > 0 and math.isfinite(duration) and completed > 0:
            seconds += duration
            jobs += completed
    if not jobs:
        return None
    minutes = (seconds / jobs) * (ahead + 1) / (online * 60)
    return math.ceil(minutes) if math.isfinite(minutes) else None


@router.get("/photo-jobs/queue-status")
def photo_queue_status(user: User = Depends(auth.get_current_user), mode: Literal["photo", "text"] = "photo") -> dict[str, int | None]:
    if mode == "text" and not settings.PET_TEXT_ENABLED:
        raise HTTPException(503, "worker_unavailable")
    queue = _text_queue if mode == "text" else _queue
    priority = user.is_pro_active
    try:
        require_memory_only()
        # Worker.all() can prune stale registry entries. Keep this check read-only.
        workers = Worker.all_keys(queue=queue(priority))
        if workers:
            # Take one snapshot so a concurrent priority promotion can't count a job twice.
            pipe = connection.pipeline(transaction=True)
            pipe.exists(*workers)
            pipe.llen(queue(True).key)
            if not priority:
                pipe.llen(queue(False).key)
            online, *lengths = pipe.execute()
            if online:
                ahead = sum(lengths)
                estimate = _estimated_minutes(workers, online, ahead) if ahead else None
                return {"queued_count": ahead, "estimated_minutes": estimate}
    except RedisError:
        pass
    raise HTTPException(503, "worker_unavailable", headers={"Cache-Control": "private, no-store"})


@router.get("/photo-jobs/{request_id}")
def photo_job_status(request_id: UUID, db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    job = db.query(PetPhotoJob).filter_by(user_id=user.id, request_id=str(request_id)).first()
    if not job:
        raise HTTPException(404, "photo_unavailable")
    if job.status in ACTIVE:
        _reconcile(db, job.id)
    return _describe(job)
