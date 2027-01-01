from credit_balance import lock_balance
from fastapi import APIRouter, Depends, BackgroundTasks, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field, HttpUrl, field_validator
from redis import Redis
from redis.exceptions import RedisError
from rq import Worker, Queue
from rq.exceptions import NoSuchJobError
from rq.serializers import JSONSerializer
import pet_photo
from config import settings
import json
import math
from collections import Counter, defaultdict
from typing import Optional, List, Dict, Any, Literal
from datetime import datetime, timezone, timedelta
from auth import get_current_admin
from models import (
    User, GenerationLog, Order, CollectionItem, UserLike, UserFeedback,
    Collection, OrderItem, ForumPost, ForumComment,
    ForumPostLike, ForumNotification, CreditLog, AuthSession, SpaceApiKey,
    SpaceAgentAuthorization, DigitalCheckout, PetPhotoJob, AccountGrowth,
)
from account_growth import growth_stats
from signup_stats import daily_signups
from account_deletion import (
    ensure_deletable_target,
    ensure_user_writable,
    freeze_user_for_deletion,
    get_user_deletion_blockers,
    raise_if_deletion_blocked,
)
from sqlalchemy.orm import Session
from sqlalchemy import case, func, literal, select
from database import get_db
from digital_review import ReviewDecision, resolve_checkout
from rate_limit import limiter, get_authenticated_or_remote_address
from instance_monitor import list_backend_instance_history, list_backend_instance_metrics
from payment_alerts import overdue_checkouts
from subscription_billing import PRO_CYCLE_CREDITS, PRO_PASS_CATALOG, utc

PASS_CREDITS = {plan["model_type"]: plan["bonus_credits_per_cycle"] for plan in PRO_PASS_CATALOG.values()}

router = APIRouter(
    prefix="/api/monitor",
    tags=["monitor"],
)

# Use the same connection params as in worker_tasks.py
redis_conn = Redis.from_url(
    settings.REDIS_URL,
    health_check_interval=20,
    socket_timeout=5,
    socket_connect_timeout=5,
    retry_on_timeout=True,
)
MONITOR_READ_RATE_LIMIT = "240/minute; 10000/hour"
MONITOR_WRITE_RATE_LIMIT = "30/minute; 300/hour"
MONITOR_CONFIG_RATE_LIMIT = "60/minute; 600/hour"
MONITOR_BULK_GIFT_RATE_LIMIT = "10/minute; 100/hour"


@router.get("/backend-instances/history")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def get_backend_instance_history(
    request: Request,
    admin: User = Depends(get_current_admin),
):
    return list_backend_instance_history(
        redis_conn,
        history_hours=max(1, settings.BACKEND_METRICS_HISTORY_HOURS),
        bucket_seconds=max(60, settings.BACKEND_METRICS_HISTORY_BUCKET_SECONDS),
    )


@router.get("/backend-instances")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def get_backend_instances(
    request: Request,
    admin: User = Depends(get_current_admin),
):
    return list_backend_instance_metrics(
        redis_conn,
        stale_after_seconds=max(1, settings.BACKEND_METRICS_STALE_AFTER_SECONDS),
    )


def _queue_snapshot(connection, queues_to_check, now, *, pet=False):
    options = {"connection": connection}
    if pet:
        options["serializer"] = JSONSerializer

    def registry_count(registry):
        # Leave recovery of abandoned photo jobs to the dedicated worker.
        return registry.get_job_count(cleanup=False) if pet else registry.count

    queue_stats = {}
    for q_name in queues_to_check:
        q = Queue(q_name, **options)
        queue_stats[q_name] = {
            "count": q.count,
            "started_count": registry_count(q.started_job_registry),
            "deferred_count": registry_count(q.deferred_job_registry),
            "finished_count": registry_count(q.finished_job_registry),
            "failed_count": registry_count(q.failed_job_registry),
            "scheduled_count": registry_count(q.scheduled_job_registry),
        }

    worker_info = []
    busy_per_queue = {q: 0 for q in queues_to_check}
    for w in Worker.all(**options):
        queues = w.queue_names()
        if pet and set(queues).isdisjoint(queues_to_check):
            continue
        heartbeat = utc(w.last_heartbeat)
        is_active = heartbeat is not None and abs((now - heartbeat).total_seconds()) < 600
        state = w.get_state()
        info = {
            "name": w.name,
            "queues": queues,
            "state": state,
            "is_active": is_active,
            "current_job_id": w.get_current_job_id(),
            "last_heartbeat": w.last_heartbeat.isoformat() if w.last_heartbeat else None,
            "birth_date": w.birth_date.isoformat() if w.birth_date else None,
        }

        if is_active and state == 'busy':
            try:
                job = w.get_current_job()
            except NoSuchJobError:
                job = None  # Finished between the worker and job lookups.
            if job:
                if job.origin in busy_per_queue:
                    busy_per_queue[job.origin] += 1
                info["current_job"] = {
                    "id": job.id,
                    "enqueued_at": job.enqueued_at.isoformat() if job.enqueued_at else None,
                    "description": ("text_to_pet" if job.origin in (
                        pet_photo.text_worker.QUEUE, pet_photo.text_worker.HIGH_QUEUE
                    ) else "image_to_pet") if pet else job.description,
                }

        worker_info.append(info)

    for q_name in queues_to_check:
        # If worker reports more busy jobs than the registry, use worker count
        queue_stats[q_name]["started_count"] = max(queue_stats[q_name]["started_count"], busy_per_queue[q_name])
    return queue_stats, worker_info


def _generation_history(db: Session, now: datetime, include_pets: bool):
    """Count submissions once per UTC hour for both monitor charts."""
    start = (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=7)

    def by_hour(created_at, *counts):
        # SQLite stores UTC datetimes as ISO strings, Postgres stores timestamptz.
        if db.get_bind().dialect.name == "sqlite":
            hour = func.substr(created_at, 1, 13)
        else:
            hour = func.to_char(func.timezone("UTC", created_at), "YYYY-MM-DD HH24")
        return db.query(hour, *counts).filter(created_at >= start, created_at < end).group_by(hour)

    hourly = defaultdict(Counter)
    for hour, regular, pro in by_hour(
        GenerationLog.created_at,
        func.count().filter(GenerationLog.is_pro.is_(False)),
        func.count().filter(GenerationLog.is_pro.is_(True)),
    ):
        hourly[hour].update(gen_regular=regular, gen_pro=pro)
    if include_pets:
        for hour, pets in by_hour(PetPhotoJob.created_at, func.count()):
            hourly[hour]["gen_pet"] = pets

    daily = defaultdict(Counter)
    for hour, counts in hourly.items():
        daily[hour[:10]].update(counts)
    return daily, hourly


@router.get("/stats")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
def get_monitor_stats(
    request: Request,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    now = datetime.now(timezone.utc)
    queue_stats, worker_info = _queue_snapshot(redis_conn, [
        'queue_text_to_image', 'high_queue_text_to_image',
        'queue_image_edit', 'high_queue_image_edit',
        'queue_image_to_skin', 'high_queue_image_to_skin'
    ], now)
    pet_queue_available = None
    if pet_photo.enabled():
        try:
            pet_photo.require_memory_only()
            names = [pet_photo.QUEUE, pet_photo.HIGH_QUEUE]
            if settings.PET_TEXT_ENABLED:
                names.extend([pet_photo.text_worker.QUEUE, pet_photo.text_worker.HIGH_QUEUE])
            pet_queues, pet_workers = _queue_snapshot(pet_photo.connection, names, now, pet=True)
        except RedisError:
            pet_queue_available = False
        else:
            pet_queue_available = True
            queue_stats.update(pet_queues)
            worker_info.extend(pet_workers)

    active_workers = [w for w in worker_info if w["is_active"]]
    active_workers_count = len(active_workers)
    idle_workers_count = sum(w["state"] == "idle" for w in active_workers)
    processed_busy_workers = sum(w["state"] == "busy" for w in active_workers)

    # Keep database history available even when the dedicated Redis is offline.
    daily, hourly = _generation_history(db, now, include_pets=pet_queue_available is not None)
    history = []
    for i in range(6, -1, -1):
        day_date = now - timedelta(days=i)
        day_start = day_date.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_date.replace(hour=23, minute=59, second=59, microsecond=999999)
        
        # Cumulative users up to this day
        total_users_day = db.query(func.count(User.id)).filter(User.created_at <= day_end).scalar()
        
        # Pro users on this day (proxy using Order history)
        # Count unique users who had a paid subscription order before or on this day 
        # and it hasn't "expired" (assuming 31 days for simplicity)
        total_pro_day = db.query(func.count(func.distinct(Order.user_id)))\
            .filter(
                Order.order_type == 'subscription',
                Order.status == 'paid',
                Order.paid_at <= day_end,
                Order.paid_at >= (day_end - timedelta(days=31))
            ).scalar()

        # Count distinct active users from User.last_login_date plus any legacy daily_login CreditLog rows.
        daily_log_ids = {
            row[0]
            for row in db.query(CreditLog.user_id)
            .filter(
                CreditLog.action == "daily_login",
                CreditLog.created_at >= day_start,
                CreditLog.created_at <= day_end,
            )
            .distinct()
            .all()
        }
        last_login_ids = {
            row[0]
            for row in db.query(User.id)
            .filter(User.last_login_date == day_start.date())
            .all()
        }
        active_users = len(daily_log_ids | last_login_ids)

        counts = daily[day_start.date().isoformat()]
        history.append({
            "date": day_start.strftime("%m-%d"),
            "total_users": total_users_day,
            "total_pro": total_pro_day,
            "active_users": active_users,
            "gen_regular": counts["gen_regular"],
            "gen_pro": counts["gen_pro"],
            "gen_pet": counts["gen_pet"],
        })

    # 6. Get 24h Hourly Stats
    history_24h = []
    for i in range(23, -1, -1):
        hour_date = now - timedelta(hours=i)
        counts = hourly[hour_date.strftime("%Y-%m-%d %H")]
        history_24h.append({
            "time": hour_date.strftime("%H:00"),
            "gen_regular": counts["gen_regular"],
            "gen_pro": counts["gen_pro"],
            "gen_pet": counts["gen_pet"],
        })

    # 7. Get Current User Stats (for the summary)
    total_users = db.query(func.count(User.id)).scalar()
    total_members = db.query(func.count(User.id)).filter(User.pro_expires_at > now).scalar()

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "queue_stats": queue_stats,
        "pet_queue_available": pet_queue_available,
        "workers": worker_info,
        "summary": {
            "total_workers": active_workers_count,
            "idle_workers": idle_workers_count,
            "busy_workers": processed_busy_workers,
            "total_queued_tasks": sum(q["count"] for q in queue_stats.values()),
            "total_processing_tasks": sum(q["started_count"] for q in queue_stats.values()),
            "total_users": total_users,
            "total_members": total_members,
        },
        "history": history,
        "history_24h": history_24h
    }


@router.get("/growth-stats")
@limiter.limit("30/minute; 600/hour", key_func=get_authenticated_or_remote_address, override_defaults=True)
def get_growth_stats(
    request: Request,
    response: Response,
    days: int = Query(default=30, ge=1, le=365),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "private, no-store"
    return growth_stats(db, days)


@router.get("/signup-daily")
@limiter.limit("30/minute; 600/hour", key_func=get_authenticated_or_remote_address, override_defaults=True)
def get_signup_daily(
    request: Request,
    response: Response,
    days: int = Query(default=30, ge=1, le=365),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "private, no-store"
    return daily_signups(db, days)


def _clean_feedback_model_token(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    if cleaned.endswith(".safetensors"):
        cleaned = cleaned[: -len(".safetensors")].strip()
    return cleaned or None


def _format_feedback_model_label(
    model_version: Optional[str],
    aux_model_version: Optional[str],
) -> str:
    if aux_model_version and model_version:
        return f"{aux_model_version} + {model_version}"
    if model_version:
        return model_version
    if aux_model_version:
        return aux_model_version
    return "Unknown"


@router.get("/model-feedback-stats")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def get_model_feedback_stats(
    request: Request,
    response: Response,
    days: Optional[int] = Query(default=None, ge=1, le=3650),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Admin-only: Aggregate user quality feedback (satisfied vs flawed) and approval rate per model."""
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(timezone.utc)

    feedback_query = (
        db.query(
            GenerationLog.model_version,
            GenerationLog.aux_model_version,
            func.count(UserFeedback.id).label("total_count"),
            func.sum(case((UserFeedback.is_good == True, 1), else_=0)).label("good_count"),
            func.sum(case((UserFeedback.is_good == False, 1), else_=0)).label("bad_count"),
            func.count(func.distinct(UserFeedback.log_id)).label("rated_logs_count"),
        )
        .join(GenerationLog, UserFeedback.log_id == GenerationLog.id)
        .filter(GenerationLog.is_deleted == False)
    )
    if days is not None:
        cutoff = now - timedelta(days=days)
        feedback_query = feedback_query.filter(GenerationLog.created_at >= cutoff)

    raw_rows = feedback_query.group_by(
        GenerationLog.model_version,
        GenerationLog.aux_model_version,
    ).all()

    buckets: Dict[tuple[Optional[str], Optional[str]], Dict[str, int]] = {}
    for row in raw_rows:
        clean_model = _clean_feedback_model_token(row.model_version)
        clean_aux = _clean_feedback_model_token(row.aux_model_version)
        key = (clean_model, clean_aux)
        bucket = buckets.setdefault(
            key,
            {"good_count": 0, "bad_count": 0, "total_count": 0, "rated_logs_count": 0},
        )
        bucket["good_count"] += int(row.good_count or 0)
        bucket["bad_count"] += int(row.bad_count or 0)
        bucket["total_count"] += int(row.total_count or 0)
        bucket["rated_logs_count"] += int(row.rated_logs_count or 0)

    items: List[Dict[str, Any]] = []
    total_good = 0
    total_bad = 0
    total_feedback = 0
    total_rated_logs = 0

    for (clean_model, clean_aux), counts in buckets.items():
        count_all = counts["total_count"]
        if count_all <= 0:
            continue
        good = counts["good_count"]
        bad = counts["bad_count"]
        rated_logs = counts["rated_logs_count"]
        approval_rate = round((good / count_all) * 100.0, 2)
        flaw_rate = round(100.0 - approval_rate, 2)

        total_good += good
        total_bad += bad
        total_feedback += count_all
        total_rated_logs += rated_logs

        items.append({
            "model": _format_feedback_model_label(clean_model, clean_aux),
            "model_version": clean_model,
            "aux_model_version": clean_aux,
            "good_count": good,
            "bad_count": bad,
            "total_count": count_all,
            "rated_logs_count": rated_logs,
            "approval_rate": approval_rate,
            "flaw_rate": flaw_rate,
        })

    items.sort(key=lambda item: (-item["total_count"], -item["approval_rate"], item["model"]))

    if total_feedback > 0:
        overall_approval_rate: Optional[float] = round((total_good / total_feedback) * 100.0, 2)
        overall_flaw_rate: Optional[float] = round(100.0 - overall_approval_rate, 2)
    else:
        overall_approval_rate = None
        overall_flaw_rate = None

    return {
        "timestamp": now.isoformat(),
        "days": days,
        "summary": {
            "model_count": len(items),
            "total_count": total_feedback,
            "good_count": total_good,
            "bad_count": total_bad,
            "rated_logs_count": total_rated_logs,
            "overall_approval_rate": overall_approval_rate,
            "overall_flaw_rate": overall_flaw_rate,
        },
        "items": items,
    }


def _settled_pet_failure():
    return (PetPhotoJob.status == "failed") & (
        PetPhotoJob.credits_refunded.is_(True) | (PetPhotoJob.credits_charged == 0)
    )


def _unfinished_tasks():
    tasks = select(
        literal("skin").label("kind"),
        GenerationLog.id,
        GenerationLog.prompt,
        GenerationLog.mode,
        GenerationLog.status,
        GenerationLog.error_msg,
        GenerationLog.model_version,
        GenerationLog.aux_model_version,
        GenerationLog.created_at,
        GenerationLog.user_id,
        GenerationLog.provider_submission_state,
        GenerationLog.credits_charged,
        GenerationLog.credits_refunded,
        literal(None, type_=PetPhotoJob.finished_at.type).label("finished_at"),
        literal(False).label("can_clear_pet_failure"),
    ).where(
        GenerationLog.status.in_(("pending", "processing", "pending_skin", "processing_skin", "failed")),
        GenerationLog.is_deleted.is_(False),
    )
    if pet_photo.enabled():
        # Restrict private receipts to operational fields. Never load results or request IDs.
        tasks = tasks.union_all(select(
            literal("pet"),
            PetPhotoJob.id,
            literal(None),
            case((PetPhotoJob.text_species.is_not(None), "text_to_pet"), else_="image_to_pet"),
            PetPhotoJob.status,
            func.coalesce(PetPhotoJob.monitor_failure, PetPhotoJob.error,
                          case((PetPhotoJob.status == "failed", "generation_failed"))),
            literal(None),
            literal(None),
            PetPhotoJob.created_at,
            PetPhotoJob.user_id,
            literal(None),
            PetPhotoJob.credits_charged,
            PetPhotoJob.credits_refunded,
            PetPhotoJob.finished_at,
            _settled_pet_failure(),
        ).where(
            PetPhotoJob.status.in_((*pet_photo.ACTIVE, "failed")),
            PetPhotoJob.monitor_cleared_at.is_(None),
        ))
    return tasks.subquery()


@router.get("/unfinished")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
def get_unfinished_logs(
    request: Request,
    page: int = 1,
    page_size: int = 10,
    kind: Literal["all", "skin", "pet"] = "all",
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    page_size = min(100, page_size) if page_size > 0 else 10
    snapshot_time = datetime.now(timezone.utc)
    tasks = _unfinished_tasks()
    counts = {"skin": 0, "pet": 0}
    clearable_pet_failures = 0
    for task_kind, count, clearable in db.query(
        tasks.c.kind, func.count(), func.count(case((tasks.c.can_clear_pet_failure, 1)))
    ).group_by(tasks.c.kind):
        counts[task_kind] = count
        clearable_pet_failures += clearable
    total_count = sum(counts.values()) if kind == "all" else counts[kind]
    total_pages = max(1, math.ceil(total_count / page_size))
    page = min(max(1, page), total_pages)
    offset = (page - 1) * page_size

    query = db.query(tasks, User.email, User.username).outerjoin(User, tasks.c.user_id == User.id)
    if kind != "all":
        query = query.filter(tasks.c.kind == kind)
    results = query.order_by(
        tasks.c.created_at.desc(), tasks.c.kind, tasks.c.id.desc()
    ).offset(offset).limit(page_size).all()

    items = []
    for r in results:
        # Mask email: u***e@domain.com
        masked_email = None
        if r.email:
            parts = r.email.split("@")
            if len(parts) == 2:
                name, domain = parts
                if len(name) <= 2:
                    masked_name = name[0] + "*" * (len(name) - 1)
                else:
                    masked_name = name[0] + "*" * (len(name) - 2) + name[-1]
                masked_email = f"{masked_name}@{domain}"
            else:
                masked_email = r.email[:2] + "***"

        # Mask username: J***e
        masked_username = None
        if r.username:
            if len(r.username) <= 2:
                masked_username = r.username[0] + "*"
            else:
                masked_username = r.username[0] + "*" * (len(r.username) - 2) + r.username[-1]

        # Mask User ID: u_12***
        masked_user_id = None
        if r.user_id:
            if len(r.user_id) <= 4:
                masked_user_id = r.user_id[:2] + "**"
            else:
                masked_user_id = r.user_id[:4] + "***"

        items.append({
            "id": r.id,
            "kind": r.kind,
            "prompt": r.prompt,
            "mode": r.mode,
            "status": r.status,
            "error_msg": r.error_msg,
            "model_version": r.model_version,
            "aux_model_version": r.aux_model_version,
            "created_at": utc(r.created_at).isoformat() if r.created_at else None,
            "finished_at": utc(r.finished_at).isoformat() if r.finished_at else None,
            "credits_charged": r.credits_charged,
            "credits_refunded": r.credits_refunded,
            "can_clear_pet_failure": r.can_clear_pet_failure,
            "user_id": masked_user_id,
            "user_email": masked_email,
            "user_username": masked_username,
            "provider_submission_state": r.provider_submission_state,
        })

    return {
        "items": items,
        "counts": counts,
        "clearable_pet_failures": clearable_pet_failures,
        "snapshot_time": snapshot_time.isoformat(),
        "total_count": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }


class ClearPetFailure(BaseModel, extra="forbid"):
    job_id: str = Field(min_length=1, max_length=16)


class ClearPetFailureBatch(BaseModel, extra="forbid"):
    through: AwareDatetime


@router.post("/pet-failures/clear")
@limiter.limit(MONITOR_WRITE_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
def clear_pet_failures(
    request: Request,
    target: ClearPetFailure | ClearPetFailureBatch,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Dismiss settled failures from Monitor only. Keep receipts for retries and refunds."""
    if not pet_photo.enabled():
        raise HTTPException(status_code=404, detail="Photo to Pet is disabled")
    now = datetime.now(timezone.utc)
    jobs = db.query(PetPhotoJob).filter(_settled_pet_failure(), PetPhotoJob.monitor_cleared_at.is_(None))
    if isinstance(target, ClearPetFailure):
        jobs = jobs.filter(PetPhotoJob.id == target.job_id)
    else:
        # A failure that arrived while the confirmation was open still needs review.
        cutoff = min(utc(target.through), now)
        jobs = jobs.filter(func.coalesce(PetPhotoJob.finished_at, PetPhotoJob.created_at) <= cutoff)
    count = jobs.update({PetPhotoJob.monitor_cleared_at: now}, synchronize_session=False)
    db.commit()
    return {"cleared_count": count}


@router.delete("/logs/{id}")
@limiter.limit(MONITOR_WRITE_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
def admin_delete_log(
    request: Request,
    id: str,
    background_tasks: BackgroundTasks,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Admin-only: Delete any skin generation record and associated data (soft delete + S3 cleaning)"""
    log = db.query(GenerationLog).filter(GenerationLog.id == id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
        
    from sqlalchemy import or_
    from routers.generate import cancel_generation_jobs, invalidate_discovery_cache
    from skin_withdrawal import begin, resume, ASSET_FIELDS

    # Check and reset any user who used this skin as their personal character
    candidate_keys = [getattr(log, field) for field in ASSET_FIELDS if getattr(log, field)]
    filters = []
    for key in candidate_keys:
        escaped = key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(User.skin_url.like(f"%{escaped}%", escape="\\"))
        filters.append(User.skin_url == key)
    if log.id:
        escaped_id = log.id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(User.skin_url.like(f"%{escaped_id}%", escape="\\"))

    users_with_this_skin = db.query(User).filter(or_(*filters)).all() if filters else []
    reset_users_count = len(users_with_this_skin)
    for u in users_with_this_skin:
        u.skin_url = None
        u.skin_type = "strong"
    if reset_users_count > 0:
        db.flush()

    was_public = bool(log.is_public)
    begin(db, log)
    if was_public:
        invalidate_discovery_cache()
    cancel_generation_jobs(log.id)
    resume(db, log, allow_pending_cdn=True)

    return {
        "message": f"Creation {id} deleted and public files withdrawn by admin",
        "character_reset": reset_users_count > 0,
        "reset_users_count": reset_users_count
    }


@router.delete("/failed-tasks")
@limiter.limit("10/minute; 60/hour", key_func=get_authenticated_or_remote_address, override_defaults=True)
def admin_delete_all_failed_tasks(
    request: Request,
    background_tasks: BackgroundTasks,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Admin-only: Soft-delete all failed generation tasks and clean their associated files and data"""
    failed_logs = db.query(GenerationLog).filter(
        GenerationLog.status == "failed",
        GenerationLog.is_deleted == False
    ).all()
    
    if not failed_logs:
        return {"message": "No failed tasks to delete", "deleted_count": 0}
        
    from routers.generate import cancel_generation_jobs, invalidate_discovery_cache
    from skin_withdrawal import begin, resume
    count = 0
    had_public = False
    for log in failed_logs:
        had_public = had_public or bool(log.is_public)
        begin(db, log)
        cancel_generation_jobs(log.id)
        resume(db, log, allow_pending_cdn=True)
        count += 1
    if had_public:
        invalidate_discovery_cache()
    return {"message": "Failed tasks deleted and public files withdrawn", "deleted_count": count}


class ModeMaintenanceToggleRequest(BaseModel):
    enabled: bool


@router.get("/mode_status")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def get_modes_status(
    request: Request,
    admin: User = Depends(get_current_admin)
):
    from backend_utils import is_text_to_skin_enabled, is_image_to_skin_enabled, is_image_edit_to_skin_enabled, is_payment_enabled
    return {
        "text_to_skin_enabled": is_text_to_skin_enabled(),
        "image_to_skin_enabled": is_image_to_skin_enabled(),
        "image_edit_to_skin_enabled": is_image_edit_to_skin_enabled(),
        "payment_enabled": is_payment_enabled(),
    }

@router.post("/mode_status/{mode_name}")
@limiter.limit(MONITOR_CONFIG_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def toggle_mode_status(
    request: Request,
    mode_name: str,
    req: ModeMaintenanceToggleRequest,
    admin: User = Depends(get_current_admin)
):
    if mode_name not in ("text_to_skin", "image_to_skin", "image_edit_to_skin", "payment"):
        raise HTTPException(status_code=400, detail="Invalid mode name")
    if req.enabled and mode_name in ("text_to_skin", "image_edit_to_skin") and not settings.SKIN_Q8_ENABLED:
        raise HTTPException(status_code=409, detail="The Q8 skin worker integration is disabled in this deployment.")
    try:
        redis_conn.set(f"config:{mode_name}_enabled", "1" if req.enabled else "0")
        return {"mode": mode_name, "enabled": req.enabled}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update Redis settings: {e}")





class SetModelPriceRequest(BaseModel):
    model_name: str
    # Keep the existing field/key as the Pro price for backward compatibility.
    credits: int
    free_credits: int | None = None
    is_pro: bool = False
    under_maintenance: bool = False
    display_priority: int | None = Field(default=None, ge=0)


@router.get("/model_prices")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def get_model_prices_endpoint(
    request: Request,
    admin: User = Depends(get_current_admin)
):
    from routers.generate import (
        AVAILABLE_IMAGE_TO_SKIN_MODELS,
        AVAILABlE_TEXT_TO_IMAGE_MODELS,
        AVAILABLE_IMAGE_EDIT_MODELS,
        get_model_pricing_tiers,
    )
    from backend_utils import get_model_credit_cost, get_model_display_priority, is_model_pro_exclusive, is_model_under_maintenance
    
    all_models = (
        [m.replace(".safetensors", "") for m in AVAILABLE_IMAGE_TO_SKIN_MODELS] +
        AVAILABlE_TEXT_TO_IMAGE_MODELS +
        AVAILABLE_IMAGE_EDIT_MODELS
    )
    prices = {}
    for m in all_models:
        prices[m] = {
            "credits": get_model_credit_cost(m, is_pro=True),
            "free_credits": get_model_credit_cost(m, is_pro=False),
            "pricing_tiers": get_model_pricing_tiers(m),
            "is_pro": is_model_pro_exclusive(m),
            "under_maintenance": is_model_under_maintenance(m),
            "display_priority": get_model_display_priority(m),
        }
    return prices


@router.post("/model_prices")
@limiter.limit(MONITOR_CONFIG_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def set_model_price_endpoint(
    request: Request,
    req: SetModelPriceRequest,
    admin: User = Depends(get_current_admin)
):
    if req.credits < 0 or (req.free_credits is not None and req.free_credits < 0):
        raise HTTPException(status_code=400, detail="Credits cannot be negative")
    try:
        values = {
            f"config:model_price:{req.model_name}": str(req.credits),
            f"config:model_pro:{req.model_name}": "1" if req.is_pro else "0",
            f"config:model_maintenance:{req.model_name}": "1" if req.under_maintenance else "0",
        }
        # Older clients can still update the shared price without erasing an override.
        if req.free_credits is not None:
            values[f"config:model_free_price:{req.model_name}"] = str(req.free_credits)
        # Older clients must preserve an administrator's configured ordering.
        if req.display_priority is not None:
            values[f"config:model_display_priority:{req.model_name}"] = str(req.display_priority)
        redis_conn.mset(values)
        from backend_utils import get_model_credit_cost, get_model_display_priority
        from routers.generate import get_model_pricing_tiers
        return {
            "model_name": req.model_name,
            "credits": req.credits,
            "free_credits": get_model_credit_cost(req.model_name, is_pro=False),
            "pricing_tiers": get_model_pricing_tiers(req.model_name),
            "is_pro": req.is_pro,
            "under_maintenance": req.under_maintenance,
            "display_priority": get_model_display_priority(req.model_name),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update Redis settings: {e}")




class MonitorAccountRequest(BaseModel):
    email: str


class SetMembershipRequest(MonitorAccountRequest):
    pro_level: Literal["free", "pro-plus", "pro-max"] = "pro-plus"
    expires_at: Optional[AwareDatetime] = None
    clear_pending_grants: bool = False


def _serialize_monitor_account(user: User) -> dict:
    is_active = bool(user.is_pro)
    return {
        "email": user.email,
        "username": user.username,
        "pro_level": user.pro_level if is_active else "free",
        "is_pro": is_active,
        "pro_expires_at": utc(user.pro_expires_at).isoformat() if (is_active and user.pro_expires_at) else None,
        "pro_credit_grants_remaining": int(user.pro_credit_grants_remaining or 0),
        "credits": int(user.credits or 0),
    }


def _get_monitor_account(db: Session, email: str, *, lock: bool = False) -> User:
    target_email = email.strip().lower()
    if not target_email:
        raise HTTPException(status_code=400, detail="Email is required")

    query = db.query(User).filter(func.lower(User.email) == target_email)
    if lock:
        query = query.with_for_update().populate_existing()
    users = query.limit(2).all()
    if not users:
        raise HTTPException(status_code=404, detail="User not found")
    if len(users) > 1:
        raise HTTPException(
            status_code=409,
            detail={"code": "ambiguous_email", "message": "Multiple users match this email"},
        )
    return users[0]


@router.post("/users/lookup")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
def lookup_account_by_email(
    request: Request,
    response: Response,
    req: MonitorAccountRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    user = _get_monitor_account(db, req.email)
    response.headers["Cache-Control"] = "no-store"
    return _serialize_monitor_account(user)


@router.post("/users/membership")
@limiter.limit(MONITOR_WRITE_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
def set_user_membership_by_email(
    request: Request,
    req: SetMembershipRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    user = _get_monitor_account(db, req.email, lock=True)
    ensure_user_writable(user)
    now = datetime.now(timezone.utc)

    if req.pro_level == "free":
        user.pro_level = "free"
        user.pro_expires_at = None
        user.pro_credit_schedule = None
        user.pro_credit_grants_remaining = 0
        user.pro_credit_next_grant_at = None
    else:
        if req.expires_at is None:
            raise HTTPException(
                status_code=422,
                detail={"code": "expiry_required", "message": "Expiration date and time is required for Pro membership"},
            )
        expiry = req.expires_at.astimezone(timezone.utc)
        if expiry <= now:
            raise HTTPException(
                status_code=422,
                detail={"code": "expiry_in_past", "message": "Expiry must be in the future"},
            )
        user.pro_level = req.pro_level
        user.pro_expires_at = expiry
        if req.clear_pending_grants or (
            user.pro_credit_next_grant_at is not None and utc(user.pro_credit_next_grant_at) >= expiry
        ):
            user.pro_credit_schedule = None
            user.pro_credit_grants_remaining = 0
            user.pro_credit_next_grant_at = None

    db.commit()
    db.refresh(user)
    return _serialize_monitor_account(user)


@router.post("/users/freeze")
@limiter.limit("10/minute; 60/hour", key_func=get_authenticated_or_remote_address, override_defaults=True)
def admin_freeze_user_by_email(
    request: Request,
    req: MonitorAccountRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    """Admin-only: Verify no active tasks/dependencies exist, then freeze user writes before deletion."""
    user = _get_monitor_account(db, req.email, lock=True)
    ensure_deletable_target(user, acting_admin=admin)

    if user.is_deletion_frozen:
        return {
            "email": user.email,
            "username": user.username,
            "frozen": True,
            "already_frozen": True,
            "deletion_frozen_at": utc(user.deletion_frozen_at).isoformat(),
            "message": f"User {user.email} is already frozen for deletion.",
        }

    blockers = get_user_deletion_blockers(db, user, redis_conn=redis_conn)
    if blockers:
        db.rollback()
        raise_if_deletion_blocked(blockers, action="freeze")

    frozen_at = freeze_user_for_deletion(db, user)
    db.commit()
    return {
        "email": user.email,
        "username": user.username,
        "frozen": True,
        "already_frozen": False,
        "deletion_frozen_at": utc(frozen_at).isoformat(),
        "message": f"User {user.email} has been frozen for deletion (all writes disabled).",
    }


@router.post("/users/unfreeze")
@limiter.limit("10/minute; 60/hour", key_func=get_authenticated_or_remote_address, override_defaults=True)
def admin_unfreeze_user_by_email(
    request: Request,
    req: MonitorAccountRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    """Admin-only: Lift the pre-deletion write freeze on a user account."""
    user = _get_monitor_account(db, req.email, lock=True)
    user.deletion_frozen_at = None
    db.commit()
    return {
        "email": user.email,
        "username": user.username,
        "frozen": False,
        "deletion_frozen_at": None,
        "message": f"User {user.email} has been unfrozen.",
    }


@router.delete("/users/by-email")
@limiter.limit("10/minute; 60/hour", key_func=get_authenticated_or_remote_address, override_defaults=True)
def admin_delete_user_by_email(
    request: Request,
    email: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin)
):
    """Admin-only: Permanently delete a frozen user account and all their associated data (S3 and DB cleanup)"""
    user = _get_monitor_account(db, email, lock=True)
    ensure_deletable_target(user, acting_admin=admin)

    if not user.is_deletion_frozen:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "freeze_required",
                "message": "User must be frozen (write-disabled) before permanent deletion.",
            },
        )

    blockers = get_user_deletion_blockers(db, user, redis_conn=redis_conn)
    if blockers:
        db.rollback()
        raise_if_deletion_blocked(blockers, action="delete")

    user_id = user.id
    user_email = user.email

    # 1. Collect S3 files of all generation logs belonging to this user for deletion
    logs = db.query(GenerationLog).filter(GenerationLog.user_id == user_id).all()
    had_public_skins = any(log.is_public and not log.is_deleted for log in logs)
    log_ids = [log.id for log in logs]

    from routers.generate import cancel_generation_jobs, DISCOVERY_CACHE_KEY, set_local_discovery_cache
    from skin_withdrawal import begin, resume
    for log in logs:
        begin(db, log)
        cancel_generation_jobs(log.id)
        resume(db, log, allow_pending_cdn=True)

    # Re-lock user after withdrawal commits and verify no concurrent blockers/logs appeared.
    user = db.query(User).filter(User.id == user_id).with_for_update().populate_existing().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if not user.is_deletion_frozen:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "freeze_required",
                "message": "User was unfrozen during deletion; aborting.",
            },
        )
    post_blockers = get_user_deletion_blockers(db, user, redis_conn=redis_conn)
    if post_blockers:
        db.rollback()
        raise_if_deletion_blocked(post_blockers, action="delete")

    # 2. Delete Collection Items and Collections
    collections = db.query(Collection).filter(Collection.user_id == user_id).all()
    col_ids = [c.id for c in collections]
    if col_ids:
        db.query(CollectionItem).filter(CollectionItem.collection_id.in_(col_ids)).delete(synchronize_session=False)
    db.query(Collection).filter(Collection.user_id == user_id).delete(synchronize_session=False)

    # 3. Clean up references to user's generation logs in CollectionItem, UserLike, UserFeedback
    if log_ids:
        db.query(CollectionItem).filter(CollectionItem.log_id.in_(log_ids)).delete(synchronize_session=False)
        db.query(UserLike).filter(UserLike.log_id.in_(log_ids)).delete(synchronize_session=False)
        db.query(UserFeedback).filter(UserFeedback.log_id.in_(log_ids)).delete(synchronize_session=False)

    # 4. Delete the generation logs
    db.query(GenerationLog).filter(GenerationLog.user_id == user_id).delete(synchronize_session=False)

    # 5. Decrement likes_count on other users' logs liked by this user, then delete Likes/Feedbacks
    liked_log_ids = [
        row[0]
        for row in db.query(UserLike.log_id).filter(UserLike.user_id == user_id).all()
    ]
    if liked_log_ids:
        liked_logs = db.query(GenerationLog).filter(GenerationLog.id.in_(liked_log_ids)).all()
        for liked_log in liked_logs:
            liked_log.likes_count = max(0, int(liked_log.likes_count or 0) - 1)
    db.query(UserLike).filter(UserLike.user_id == user_id).delete(synchronize_session=False)
    db.query(UserFeedback).filter(UserFeedback.user_id == user_id).delete(synchronize_session=False)

    # 6. Delete Orders, Order Items, and Credit Logs
    orders = db.query(Order).filter(Order.user_id == user_id).all()
    order_ids = [o.id for o in orders]
    if order_ids:
        db.query(OrderItem).filter(OrderItem.order_id.in_(order_ids)).delete(synchronize_session=False)
    db.query(Order).filter(Order.user_id == user_id).delete(synchronize_session=False)
    db.query(DigitalCheckout).filter(DigitalCheckout.user_id == user_id).delete(synchronize_session=False)
    db.query(CreditLog).filter(CreditLog.user_id == user_id).delete(synchronize_session=False)

    # 7. Delete Forum Posts, Forum Comments, Forum Post Likes, and Notifications
    posts = db.query(ForumPost).filter(ForumPost.user_id == user_id).all()
    post_ids = [p.id for p in posts]
    if post_ids:
        db.query(ForumComment).filter(ForumComment.post_id.in_(post_ids)).delete(synchronize_session=False)
        db.query(ForumPostLike).filter(ForumPostLike.post_id.in_(post_ids)).delete(synchronize_session=False)
        db.query(ForumNotification).filter(ForumNotification.post_id.in_(post_ids)).delete(synchronize_session=False)

    db.query(ForumPost).filter(ForumPost.user_id == user_id).delete(synchronize_session=False)

    # Clear parent_id on replies to comments authored by this user before deleting those comments
    user_comment_ids = [
        row[0]
        for row in db.query(ForumComment.id).filter(ForumComment.user_id == user_id).all()
    ]
    if user_comment_ids:
        db.query(ForumComment).filter(ForumComment.parent_id.in_(user_comment_ids)).update(
            {"parent_id": None}, synchronize_session=False
        )
    db.query(ForumComment).filter(ForumComment.user_id == user_id).delete(synchronize_session=False)

    liked_post_ids = [
        row[0]
        for row in db.query(ForumPostLike.post_id).filter(ForumPostLike.user_id == user_id).all()
    ]
    if liked_post_ids:
        liked_posts = db.query(ForumPost).filter(ForumPost.id.in_(liked_post_ids)).all()
        for liked_post in liked_posts:
            liked_post.likes_count = max(0, int(liked_post.likes_count or 0) - 1)
    db.query(ForumPostLike).filter(ForumPostLike.user_id == user_id).delete(synchronize_session=False)

    db.query(ForumNotification).filter(
        (ForumNotification.user_id == user_id) | (ForumNotification.sender_id == user_id)
    ).delete(synchronize_session=False)

    # 8. Delete auth sessions / Space API keys / Space agent grants and finally the user
    db.query(AccountGrowth).filter(AccountGrowth.user_id == user_id).delete(synchronize_session=False)
    db.query(AuthSession).filter(AuthSession.user_id == user_id).delete(synchronize_session=False)
    db.query(SpaceApiKey).filter(SpaceApiKey.user_id == user_id).delete(synchronize_session=False)
    db.query(SpaceAgentAuthorization).filter(SpaceAgentAuthorization.user_id == user_id).delete(synchronize_session=False)

    db.delete(user)
    db.commit()

    if had_public_skins:
        try:
            set_local_discovery_cache([])
            redis_conn.delete(DISCOVERY_CACHE_KEY)
        except Exception as exc:
            print(f"[!] Failed to invalidate discovery cache after deleting {user_email}: {exc}")

    return {"message": f"User with email {email} and all associated data have been permanently deleted."}


class GiftCreditsRequest(BaseModel):
    amount: int
    message: str


class GiftActiveUsersRequest(GiftCreditsRequest):
    action_url: Optional[HttpUrl] = None

    @field_validator("action_url", mode="before")
    @classmethod
    def normalize_action_url(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value


@router.post("/gift_active_users")
@limiter.limit(MONITOR_BULK_GIFT_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def gift_credits_to_seven_day_active_users(
    request: Request,
    req: GiftActiveUsersRequest,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message is required")
        
    try:
        now_utc = datetime.now(timezone.utc)
        active_since = now_utc.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)
        legacy_active_ids = {
            row[0]
            for row in db.query(CreditLog.user_id)
            .filter(
                CreditLog.action == "daily_login",
                CreditLog.created_at >= active_since,
                CreditLog.created_at <= now_utc,
            )
            .distinct()
            .all()
        }
        recent_login_ids = {
            row[0]
            for row in db.query(User.id)
            .filter(
                User.last_login_date.isnot(None),
                User.last_login_date >= active_since.date(),
            )
            .all()
        }
        active_user_ids = legacy_active_ids | recent_login_ids
        users = (
            db.query(User).filter(User.id.in_(active_user_ids), User.deletion_frozen_at.is_(None)).all()
            if active_user_ids
            else []
        )
        print(f"Admin gifting {req.amount} credits to {len(users)} seven-day active users...")
        
        for u in sorted(users, key=lambda item: item.id):
            lock_balance(db, u)
            u.credits = (u.credits or 0) + req.amount
            
            # Generate a new CreditLog
            gift_log = CreditLog(
                user_id=u.id,
                amount=req.amount,
                action="system_gift",
                source=req.message.strip()
            )
            db.add(gift_log)
            db.flush() # Flush to get gift_log.id
            
            # Create system_gift ForumNotification
            notif = ForumNotification(
                user_id=u.id,
                sender_id=None,
                type="system_gift",
                post_id=gift_log.id,
                comment_id=str(req.amount),
                action_url=str(req.action_url) if req.action_url else None,
                is_read=False
            )
            db.add(notif)
            
        db.commit()
        return {
            "status": "success",
            "gifted_users": len(users),
            "message": f"Successfully gifted {req.amount} credits to {len(users)} seven-day active users"
        }
        
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Database error during gifting: {e}")


@router.post("/gift_pro_users")
@limiter.limit(MONITOR_BULK_GIFT_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def gift_credits_to_pro_users(
    request: Request,
    req: GiftCreditsRequest,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message is required")
        
    try:
        all_users = db.query(User).filter(
            User.pro_level != "free",
            User.pro_expires_at.isnot(None),
            User.deletion_frozen_at.is_(None),
        ).all()
        users = [u for u in all_users if u.is_pro]
        print(f"Admin gifting {req.amount} credits to {len(users)} Pro users...")
        
        for u in sorted(users, key=lambda item: item.id):
            lock_balance(db, u)
            u.credits = (u.credits or 0) + req.amount
            
            # Generate a new CreditLog
            gift_log = CreditLog(
                user_id=u.id,
                amount=req.amount,
                action="system_gift",
                source=req.message.strip()
            )
            db.add(gift_log)
            db.flush() # Flush to get gift_log.id
            
            # Create system_gift ForumNotification
            notif = ForumNotification(
                user_id=u.id,
                sender_id=None,
                type="system_gift",
                post_id=gift_log.id,
                comment_id=str(req.amount),
                is_read=False
            )
            db.add(notif)
            
        db.commit()
        return {
            "status": "success",
            "gifted_users": len(users),
            "message": f"Successfully gifted {req.amount} credits to {len(users)} Pro users"
        }
        
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Database error during gifting: {e}")


class GiftSpecificUserRequest(BaseModel):
    email: str
    amount: int
    message: str


@router.post("/gift_specific_user")
@limiter.limit(MONITOR_BULK_GIFT_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def gift_credits_to_specific_user(
    request: Request,
    req: GiftSpecificUserRequest,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message is required")
    if not req.email.strip():
        raise HTTPException(status_code=400, detail="Email is required")

    target_email = req.email.strip().lower()
    user = db.query(User).filter(func.lower(User.email) == target_email).first()
    if not user:
        raise HTTPException(status_code=404, detail=f"User with email {req.email} not found")

    try:
        lock_balance(db, user)
        user.credits = (user.credits or 0) + req.amount

        # Generate a new CreditLog
        gift_log = CreditLog(
            user_id=user.id,
            amount=req.amount,
            action="system_gift",
            source=req.message.strip()
        )
        db.add(gift_log)
        db.flush() # Flush to get gift_log.id

        # Create system_gift ForumNotification
        notif = ForumNotification(
            user_id=user.id,
            sender_id=None,
            type="system_gift",
            post_id=gift_log.id,
            comment_id=str(req.amount),
            is_read=False
        )
        db.add(notif)
        
        db.commit()
        return {
            "status": "success",
            "user_id": user.id,
            "username": user.username,
            "email": user.email,
            "new_credits": user.credits,
            "message": f"Successfully gifted {req.amount} credits to user {user.username} ({user.email})"
        }
        
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Database error during gifting: {e}")



@router.get("/sking_ddj_generations")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def get_sking_ddj_generations(
    request: Request,
    page: int = 1,
    page_size: int = 10,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    if page < 1:
        page = 1
    if page_size < 1:
        page_size = 10
    elif page_size > 100:
        page_size = 100

    offset = (page - 1) * page_size

    # Query logs where model_version starts with "SKING_DDJ" and is_deleted is False
    query = db.query(GenerationLog).filter(
        GenerationLog.model_version.like("SKING_DDJ%"),
        GenerationLog.is_deleted == False
    )

    total_count = query.count()

    results = query.order_by(
        GenerationLog.created_at.desc()
    ).offset(offset).limit(page_size).all()

    items = []
    for log in results:
        items.append({
            "id": log.id,
            "prompt": log.prompt,
            "mode": log.mode,
            "status": log.status,
            "model_version": log.model_version,
            "provider_task_id": log.provider_task_id,
            "provider_submission_state": log.provider_submission_state,
            "error_msg": log.error_msg,
            "created_at": log.created_at.isoformat() if log.created_at else None,
            "source_url": log.source_url if log.source else None,
            "edited_image_url": log.edited_image_url if log.edited_result else None,
            "image_to_skin_edited_image_url": (
                log.image_to_skin_edited_image_url
                if log.image_to_skin_edited_result
                else None
            ),
            "result_url": log.result_url if log.result else None,
        })

    total_pages = math.ceil(total_count / page_size) if total_count > 0 else 1

    return {
        "items": items,
        "total_count": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }


@router.get("/digital-checkouts")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
def list_unsettled_digital_checkouts(
    request: Request,
    state: Literal["manual_review", "pending", "creating", "overdue"] = "manual_review",
    page: int = 1,
    page_size: int = 50,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Read-only work list. Never return the stored provider request."""
    page, page_size = max(1, page), min(100, max(1, page_size))
    overdue = overdue_checkouts(db, datetime.now(timezone.utc))
    query = overdue if state == "overdue" else db.query(DigitalCheckout).filter_by(state=state)
    rows = query.order_by(DigitalCheckout.created_at, DigitalCheckout.id).offset(
        (page - 1) * page_size
    ).limit(page_size).all()
    return {
        "page": page, "page_size": page_size, "total_count": query.count(), "overdue_count": overdue.count(),
        "items": [{
            "purchase_id": row.id, "user_id": row.user_id,
            "stripe_checkout_session_id": row.stripe_checkout_session_id,
            "kind": row.product["kind"], "amount_cents": int(row.product["amount_cents"]),
            "state": row.state, "reason": row.last_error, "created_at": row.created_at,
            "paid_observed_at": row.paid_observed_at,
            "next_check_at": row.next_check_at if row.state != "manual_review" else None,
            "attempts": row.attempts, "review_history": row.review_history or [],
        } for row in rows],
    }


@router.post("/digital-checkouts/{purchase_id}/resolve")
@limiter.limit(MONITOR_WRITE_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
def resolve_digital_checkout(
    request: Request,
    purchase_id: str,
    decision: ReviewDecision,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    return resolve_checkout(db, purchase_id, decision, admin.id)


def _ambiguous_payment_times(db, user_ids):
    # Pre-pass invoices only recorded the subscription ID and exact payment
    # timestamp. Check uniqueness across the whole account, even during search.
    return set(db.query(Order.user_id, Order.paid_at).filter(
        Order.user_id.in_(user_ids), Order.order_type == "subscription",
        Order.paid_at.isnot(None),
    ).group_by(Order.user_id, Order.paid_at).having(func.count() > 1).all())


def _subscription_grant_audit(order, item, logs, ambiguous_times):
    """Reconcile only the immediate grant. Future cycles use independent keys."""
    model = (item.model_type or "") if item else ""
    legacy = model in ("pro-plus", "pro-max")
    sid = order.stripe_checkout_session_id
    snapshot = order.pro_grant_snapshot or {}
    paid_at = utc(order.paid_at)
    originals, supplements, historical = [], [], []
    for log in logs:
        key = log.idempotency_key or ""
        source = log.source or ""
        if key.startswith(f"compensation:{order.id}:") or (
            not key and source.partition(":")[0] == f"Admin Compensation for Order {order.id}"
        ):
            supplements.append(log)
        elif sid and (key.startswith(f"subscription:{sid}:") or key == f"pro_upgrade:{sid}" or (
            not key and source.endswith(f": {sid}")
        )):
            originals.append(log)
        elif (legacy and paid_at and key.startswith(("subscription:SUB-", "subscription:sub_"))
              and key.endswith(f":{paid_at.isoformat()}")):
            historical.append(log)

    ambiguous = legacy and not originals and (order.user_id, order.paid_at) in ambiguous_times
    if historical:
        if len(historical) == 1 and not originals and (order.user_id, order.paid_at) not in ambiguous_times:
            originals.extend(historical)
        else:
            ambiguous = True

    expected = snapshot.get("immediate_credits")
    if expected is None and not ambiguous:
        # Without a snapshot, a modern pass with no initial grant may be
        # an extension. Never infer an upgrade quote from the current tier.
        if legacy:
            expected = PRO_CYCLE_CREDITS[model]
        elif originals:
            expected = PASS_CREDITS.get(model)
    granted = sum(log.amount for log in originals + supplements)
    if expected is None or ambiguous:
        status, message = "manual_review", "Historical grant cannot be determined. Manual review required."
    elif granted == expected:
        status = "success"
        message = "Scheduled for future cycles" if snapshot.get("kind") == "extension" else "Credits match"
    elif not originals and not supplements:
        status, message = "missing", "No immediate grant found"
    else:
        status, message = "mismatch", f"Expected {expected} credits, found {granted}"

    return {
        "expected_credits": expected,
        "granted_credits": granted,
        "grant_status": status,
        "status_message": message,
        "can_compensate": status in ("missing", "mismatch") and granted < expected,
    }, next(iter(supplements or originals), None)


@router.get("/subscription-credit-audits")
@limiter.limit(MONITOR_READ_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def get_subscription_credit_audits(
    request: Request,
    page: int = 1,
    page_size: int = 15,
    status_filter: str = "all",
    search: Optional[str] = None,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    if page < 1:
        page = 1
    if page_size < 1:
        page_size = 15
    elif page_size > 100:
        page_size = 100

    query = db.query(Order).filter(
        Order.order_type == "subscription",
        Order.status == "paid"
    )

    if search and search.strip():
        search_term = search.strip()
        query = query.outerjoin(User, User.id == Order.user_id).filter(
            (Order.id.ilike(f"%{search_term}%")) |
            (Order.stripe_checkout_session_id.ilike(f"%{search_term}%")) |
            (Order.stripe_payment_intent_id.ilike(f"%{search_term}%")) |
            (Order.user_id == search_term) |
            (User.email.ilike(f"%{search_term}%")) |
            (User.username.ilike(f"%{search_term}%"))
        )

    # Sort descending by payment time
    query = query.order_by(func.coalesce(Order.paid_at, Order.created_at).desc())
    matched_orders = query.all()

    if not matched_orders:
        return {
            "summary": {
                "total_orders": 0,
                "success_count": 0,
                "anomaly_count": 0,
                "total_credits_granted": 0,
                "total_revenue": 0.0,
            },
            "items": [],
            "total_count": 0,
            "page": page,
            "page_size": page_size,
            "total_pages": 1,
        }

    # Batch fetch related users, order items, and credit logs
    order_ids = [o.id for o in matched_orders]
    user_ids = list({o.user_id for o in matched_orders})

    users = db.query(User).filter(User.id.in_(user_ids)).all()
    user_map = {u.id: u for u in users}

    order_items = db.query(OrderItem).filter(OrderItem.order_id.in_(order_ids)).all()
    order_item_map = {item.order_id: item for item in order_items}

    credit_logs = db.query(CreditLog).filter(
        CreditLog.user_id.in_(user_ids),
        CreditLog.action == "subscription_grant"
    ).order_by(CreditLog.created_at.desc()).all()

    logs_by_user: Dict[str, List[CreditLog]] = {}
    for log in credit_logs:
        logs_by_user.setdefault(log.user_id, []).append(log)

    ambiguous_times = _ambiguous_payment_times(db, user_ids)
    all_audited_items = []
    total_orders = len(matched_orders)
    success_count = 0
    anomaly_count = 0
    total_credits_granted = 0
    total_revenue = 0.0

    for order in matched_orders:
        user = user_map.get(order.user_id)
        item = order_item_map.get(order.id)

        item_model = (item.model_type or "") if item else ""
        is_pro_max = item_model.startswith("pro-max")
        plan_type = "pro-max" if is_pro_max else "pro-plus"
        plan_name = "Pro Max" if is_pro_max else "Pro Plus"
        audit, matched_log = _subscription_grant_audit(
            order, item, logs_by_user.get(order.user_id, []), ambiguous_times
        )
        total_revenue += float(order.price or 0.0)
        total_credits_granted += audit["granted_credits"]
        if audit["grant_status"] == "success":
            success_count += 1
        else:
            anomaly_count += 1

        audit_record = {
            "order_id": order.id,
            "user_id": order.user_id,
            "user_email": user.email if user else "Unknown/Deleted User",
            "user_username": user.username if user else None,
            "user_current_credits": user.credits if user else 0,
            "user_pro_level": user.pro_level if user else None,
            "stripe_checkout_session_id": order.stripe_checkout_session_id,
            "stripe_payment_intent_id": order.stripe_payment_intent_id,
            "plan_type": plan_type,
            "plan_name": plan_name,
            "price": float(order.price or 0.0),
            "paid_at": order.paid_at.isoformat() if order.paid_at else None,
            "created_at": order.created_at.isoformat() if order.created_at else None,
            **audit,
            "grant_snapshot": order.pro_grant_snapshot,
            "credit_log": {
                "id": matched_log.id,
                "amount": matched_log.amount,
                "action": matched_log.action,
                "source": matched_log.source,
                "idempotency_key": matched_log.idempotency_key,
                "created_at": matched_log.created_at.isoformat() if matched_log.created_at else None,
            } if matched_log else None,
        }
        all_audited_items.append(audit_record)

    # Filter by status
    if status_filter == "anomaly":
        filtered_items = [item for item in all_audited_items if item["grant_status"] != "success"]
    elif status_filter == "success":
        filtered_items = [item for item in all_audited_items if item["grant_status"] == "success"]
    else:
        filtered_items = all_audited_items

    total_filtered_count = len(filtered_items)
    total_pages = math.ceil(total_filtered_count / page_size) if total_filtered_count > 0 else 1
    offset = (page - 1) * page_size
    paged_items = filtered_items[offset : offset + page_size]

    return {
        "summary": {
            "total_orders": total_orders,
            "success_count": success_count,
            "anomaly_count": anomaly_count,
            "total_credits_granted": total_credits_granted,
            "total_revenue": round(total_revenue, 2),
        },
        "items": paged_items,
        "total_count": total_filtered_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@router.post("/subscription-credit-audits/{order_id}/compensate")
@limiter.limit(MONITOR_WRITE_RATE_LIMIT, key_func=get_authenticated_or_remote_address, override_defaults=True)
async def compensate_subscription_credits(
    request: Request,
    order_id: str,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    order = db.query(Order).filter(Order.id == order_id).with_for_update().populate_existing().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.order_type != "subscription":
        raise HTTPException(status_code=400, detail="Order is not a subscription order")
    if order.status != "paid":
        raise HTTPException(status_code=400, detail=f"Order status is '{order.status}', cannot compensate unpaid order")

    user = db.query(User).filter(User.id == order.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Associated user not found")

    lock_balance(db, user)
    item = db.query(OrderItem).filter(OrderItem.order_id == order.id).first()
    user_logs = db.query(CreditLog).filter(
        CreditLog.user_id == user.id,
        CreditLog.action == "subscription_grant",
    ).all()
    audit, _ = _subscription_grant_audit(order, item, user_logs, _ambiguous_payment_times(db, [user.id]))
    if not audit["can_compensate"]:
        raise HTTPException(status_code=400, detail=audit["status_message"])

    missing_credits = audit["expected_credits"] - audit["granted_credits"]
    try:
        user.credits = (user.credits or 0) + missing_credits
        comp_log = CreditLog(
            user_id=user.id,
            amount=missing_credits,
            action="subscription_grant",
            source=f"Admin Compensation for Order {order.id}",
            idempotency_key=f"compensation:{order.id}:initial",
        )
        db.add(comp_log)
        db.flush()

        notif = ForumNotification(
            user_id=user.id,
            sender_id=None,
            type="subscription_grant",
            post_id=None,
            comment_id=str(missing_credits),
            is_read=False,
        )
        db.add(notif)
        db.commit()

        return {
            "status": "success",
            "order_id": order.id,
            "user_id": user.id,
            "user_email": user.email,
            "compensated_credits": missing_credits,
            "new_user_credits": user.credits,
            "credit_log_id": comp_log.id,
            "message": f"Successfully compensated {missing_credits} credits to {user.email} for order {order.id}",
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to compensate credits: {e}")
