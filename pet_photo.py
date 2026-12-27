"""Development-only image-to-pet queue, accounting, and private results."""
import asyncio
from datetime import datetime, timezone
from io import BytesIO
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from redis import Redis
from redis.exceptions import RedisError
from rq import Queue, Worker
from rq.exceptions import NoSuchJobError
from rq.job import Job
from rq.serializers import JSONSerializer
from sqlalchemy.orm import Session

import auth
from config import _production_validation_enabled, settings
from credit_balance import available_balance
from database import get_db, SessionLocal
from generation_priority import promote_job
from ids import generate_base58_id
from licenses import generated_license
from models import CreditLog, PetPhotoJob, User
from pet_inference import _thumbnail
from pet_photo_worker import HIGH_QUEUE, INPUT_PREFIX, QUEUE
from routers.generate import QUEUE_POSITION_SCRIPT
from routers.pets import lock_owner, private_response, utc_timestamp, validate_config

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/pets/photo-jobs", tags=["pets"], dependencies=[Depends(private_response)])
connection = Redis.from_url(settings.PET_PHOTO_REDIS_URL, socket_connect_timeout=2, socket_timeout=3)
COST = 5
WAIT_SECONDS = 900
RUN_SECONDS = 75
ACTIVE = ("pending", "processing")
HISTORY_LIMIT = 12


def enabled():
    return settings.ENVIRONMENT.lower() == "development" and not _production_validation_enabled()


def photo_license_for_save(db, user, job_id, species):
    job = db.query(PetPhotoJob).filter_by(id=job_id, user_id=user.id, status="completed").first()
    if not job or job.credits_refunded or job.result["species"] != species:
        raise HTTPException(422, "invalid_photo_job")
    return job.license


def _queue(priority):
    return Queue(HIGH_QUEUE if priority else QUEUE, connection=connection, serializer=JSONSerializer)


def _rq_id(job_id):
    return f"generation_{job_id}_image_to_pet"


def _enqueue(job, image):
    pipe = connection.pipeline(transaction=True)
    # RQ 2.x starts MULTI if the caller hasn't already done so. Redis
    # rejects a late MULTI once SET is staged on the pipeline.
    pipe.multi()
    pipe.set(INPUT_PREFIX + job.id, image, ex=WAIT_SECONDS)
    _queue(job.pro_priority).enqueue_call(
        "pet_photo_worker.generate", args=(job.id,), job_id=_rq_id(job.id),
        timeout=RUN_SECONDS, ttl=WAIT_SECONDS, result_ttl=86400, failure_ttl=3600, pipeline=pipe,
    )
    pipe.execute()


def _fail(db, job, reason):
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
    job.finished_at = datetime.now(timezone.utc)
    db.commit()
    try:
        connection.delete(INPUT_PREFIX + job.id)
    except RedisError:
        pass  # The input still expires independently.


def _locked(db, job_id):
    return db.query(PetPhotoJob).filter_by(id=job_id).with_for_update().populate_existing().first()


def _validated_result(result):
    if not isinstance(result, dict) or result.get("species") not in ("cat", "dog") or not isinstance(result.get("config"), dict):
        return None
    try:
        validate_config(result["species"], result["config"])
    except (HTTPException, KeyError, TypeError, ValueError):
        return None
    return {"species": result["species"], "config": result["config"]}


def _reconcile(db, job_id):
    job = _locked(db, job_id)
    if not job or job.status not in ACTIVE:
        return
    age = (datetime.now(timezone.utc) - job.created_at.replace(tzinfo=timezone.utc)).total_seconds()
    try:
        task = Job.fetch(_rq_id(job.id), connection=connection, serializer=JSONSerializer)
        status = task.get_status()
        if status == "finished":
            result = task.return_value()
            design = _validated_result(result)
            if design is None:
                reason = "not_a_single_pet" if isinstance(result, dict) and result.get("error") == "not_a_single_pet" else "generation_failed"
                return _fail(db, job, reason)
            job.result = design
            job.status = "completed"
            job.finished_at = datetime.now(timezone.utc)
            db.commit()
            return
        if status in ("failed", "stopped", "canceled"):
            return _fail(db, job, "generation_failed")
        if status == "started" and job.status == "pending":
            job.status = "processing"
            db.commit()
        elif status == "queued" and not job.pro_priority and db.get(User, job.user_id).is_pro_active:
            # Same atomic, in-place Pro upgrade as the skin queue. No second dispatch.
            if promote_job(connection, job.id, _rq_id(job.id), QUEUE):
                job.pro_priority = True
                db.commit()
    except NoSuchJobError:
        # Allow the HTTP handler time to commit the charge and enqueue.
        if age > 30:
            return _fail(db, job, "generation_failed")
    except RedisError:
        pass
    if age > WAIT_SECONDS + RUN_SECONDS + 15:
        return _fail(db, job, "generation_failed")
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
    # Local uvicorn runs without the production payment/background service.
    while True:
        try:
            await asyncio.to_thread(_sweep)
        except Exception:
            logger.exception("Could not query active pet jobs")
        await asyncio.sleep(5)


def _describe(job):
    ahead = 0
    if job.status == "pending":
        try:
            ahead = int(connection.eval(QUEUE_POSITION_SCRIPT, 2, "rq:queue:" + HIGH_QUEUE,
                                        "rq:queue:" + QUEUE, _rq_id(job.id)))
        except RedisError:
            ahead = None
    return {"id": job.id, "request_id": job.request_id, "status": job.status,
            "queue_position": ahead, "credits_charged": job.credits_charged,
            "credits_refunded": job.credits_refunded, "license": {"code": job.license},
            "result": job.result, "error": job.error}


@router.post("", status_code=202)
def create_photo_job(request_id: UUID = Form(...), file: UploadFile = File(...),
                     db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    # Validate/decode before taking the balance lock. Never enqueue original metadata.
    try:
        photo = _thumbnail(file.file.read(512 * 1024))
        if min(photo.size) < 64:
            raise ValueError
        buffer = BytesIO()
        photo.save(buffer, format="PNG")
    except ValueError:
        raise HTTPException(422, "invalid_image") from None

    owner = lock_owner(db, user.id)
    prior = db.query(PetPhotoJob).filter_by(user_id=owner.id, request_id=str(request_id)).first()
    if prior:
        return _describe(prior)
    active = db.query(PetPhotoJob).filter(PetPhotoJob.status.in_(ACTIVE))
    if active.filter_by(user_id=owner.id).count() >= (2 if owner.is_pro_active else 1):
        raise HTTPException(429, "pet_queue_full")
    if available_balance(db, owner) < COST:
        raise HTTPException(403, "insufficient_credits")
    try:
        if not Worker.all(queue=_queue(False), serializer=JSONSerializer):
            raise HTTPException(503, "worker_unavailable")
    except RedisError:
        raise HTTPException(503, "worker_unavailable") from None

    job_id = generate_base58_id()
    job = PetPhotoJob(id=job_id, user_id=owner.id, request_id=str(request_id), status="pending",
                      credits_charged=COST, pro_priority=owner.is_pro_active, license=generated_license(owner))
    owner.credits -= COST
    db.add(job)
    db.add(CreditLog(user_id=owner.id, amount=-COST, action="generation",
                     idempotency_key="pet-generation:" + job_id, source="Pet Generation: " + job_id))
    db.commit()
    try:
        _enqueue(job, buffer.getvalue())
    except Exception:
        logger.exception("Could not enqueue pet job %s", job_id)
        db.rollback()
        stored = _locked(db, job_id)
        if stored and stored.status == "pending":
            _fail(db, stored, "generation_failed")
    return _describe(job)


@router.get("")
def recent_photo_jobs(db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    # Read completed snapshots only. A history visit never contacts RQ or changes a receipt.
    jobs = db.query(PetPhotoJob.id, PetPhotoJob.created_at, PetPhotoJob.license, PetPhotoJob.result).filter(
        PetPhotoJob.user_id == user.id, PetPhotoJob.status == "completed",
        PetPhotoJob.credits_refunded.is_(False), PetPhotoJob.result.is_not(None),
    ).order_by(PetPhotoJob.created_at.desc(), PetPhotoJob.id.desc())
    items = []
    for job in jobs.yield_per(HISTORY_LIMIT):
        design = _validated_result(job.result)
        if design is None:
            continue
        items.append({"id": job.id, "created_at": utc_timestamp(job.created_at).astimezone(timezone.utc),
                      "license": {"code": job.license}, "result": design})
        if len(items) == HISTORY_LIMIT:
            break
    return {"items": items}


@router.get("/{request_id}")
def photo_job_status(request_id: UUID, db: Session = Depends(get_db), user: User = Depends(auth.get_current_user)):
    job = db.query(PetPhotoJob).filter_by(user_id=user.id, request_id=str(request_id)).first()
    if not job:
        raise HTTPException(404, "photo_unavailable")
    if job.status in ACTIVE:
        _reconcile(db, job.id)
    return _describe(job)
