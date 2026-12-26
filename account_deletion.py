"""Pre-freeze deletion blocker checks and write-freeze enforcement for user accounts."""
from datetime import datetime, timezone

from fastapi import HTTPException
import sqlalchemy as sa
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

import models

USER_FROZEN_DETAIL = {
    "code": "ACCOUNT_DELETION_FROZEN",
    "message": "This account is frozen for deletion and cannot perform write operations.",
}

RUNNING_GENERATION_STATUSES = ("processing", "processing_skin")
QUEUED_GENERATION_STATUSES = ("pending", "pending_skin")
ACTIVE_GENERATION_STATUSES = RUNNING_GENERATION_STATUSES + QUEUED_GENERATION_STATUSES
UNSETTLED_REFUND_STATUSES = ("pending", "requested", "manual_review")


def ensure_user_writable(user: models.User | None) -> None:
    if user is not None and user.is_deletion_frozen:
        raise HTTPException(status_code=403, detail=USER_FROZEN_DETAIL)


def ensure_deletable_target(user: models.User, acting_admin: models.User | None = None) -> None:
    if acting_admin is not None and user.id == acting_admin.id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "cannot_delete_self",
                "message": "Cannot freeze or delete the currently signed-in admin account.",
            },
        )
    if user.is_admin:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "cannot_delete_admin",
                "message": "Cannot freeze or delete an administrator account.",
            },
        )


def _count_table_rows_if_exists(db: Session, table_name: str, column_name: str, user_id: str) -> int:
    bind = db.get_bind()
    if bind is None:
        return 0
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return 0
    result = db.execute(
        sa.text(f"SELECT COUNT(*) FROM {table_name} WHERE {column_name} = :uid"),
        {"uid": user_id},
    ).scalar()
    return int(result or 0)


def _count_active_redis_jobs_for_user(db: Session, user_id: str, redis_conn) -> int:
    """Detect any user generation jobs still present in RQ queues or registries."""
    if redis_conn is None:
        return 0
    user_log_ids = {
        row[0]
        for row in db.query(models.GenerationLog.id)
        .filter(models.GenerationLog.user_id == user_id)
        .all()
    }
    if not user_log_ids:
        return 0

    try:
        from rq import Queue
        from rq.job import Job
        from rq.registry import DeferredJobRegistry, ScheduledJobRegistry, StartedJobRegistry
        from routers.generate import collect_active_generation_log_ids

        queue_names = (
            "queue_text_to_image",
            "high_queue_text_to_image",
            "queue_image_edit",
            "high_queue_image_edit",
            "queue_image_to_skin",
            "high_queue_image_to_skin",
            "queue_real_to_render",
            "high_queue_real_to_render",
            "queue_render_to_uv",
            "high_queue_render_to_uv",
        )
        queues = [Queue(name, connection=redis_conn) for name in queue_names]
        active_log_ids = collect_active_generation_log_ids(
            queues,
            [StartedJobRegistry, DeferredJobRegistry, ScheduledJobRegistry],
            Job,
        )
        active_str_ids = {item for item in active_log_ids if isinstance(item, str)}
        return len(user_log_ids & active_str_ids)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "redis_unavailable",
                "message": "Unable to verify active generation jobs in Redis. Please retry shortly.",
            },
        ) from exc


def get_user_deletion_blockers(
    db: Session,
    user: models.User,
    *,
    redis_conn=None,
) -> list[dict]:
    """Return every active task, withdrawal, unsettled order, or Space RESTRICT dependency."""
    blockers: list[dict] = []

    running_tasks = (
        db.query(models.GenerationLog)
        .filter(
            models.GenerationLog.user_id == user.id,
            models.GenerationLog.status.in_(RUNNING_GENERATION_STATUSES),
        )
        .count()
    )
    if running_tasks > 0:
        blockers.append(
            {
                "code": "running_tasks",
                "count": running_tasks,
                "message": f"{running_tasks} running generation task(s)",
            }
        )

    queued_tasks = (
        db.query(models.GenerationLog)
        .filter(
            models.GenerationLog.user_id == user.id,
            models.GenerationLog.status.in_(QUEUED_GENERATION_STATUSES),
        )
        .count()
    )
    if queued_tasks > 0:
        blockers.append(
            {
                "code": "queued_tasks",
                "count": queued_tasks,
                "message": f"{queued_tasks} queued generation task(s)",
            }
        )

    # Also catch jobs still draining in Redis after a single-log soft delete.
    if running_tasks == 0 and queued_tasks == 0:
        redis_active_jobs = _count_active_redis_jobs_for_user(db, user.id, redis_conn)
        if redis_active_jobs > 0:
            blockers.append(
                {
                    "code": "redis_active_jobs",
                    "count": redis_active_jobs,
                    "message": f"{redis_active_jobs} active worker/queue job(s) in Redis",
                }
            )

    withdrawing_assets = (
        db.query(models.GenerationLog)
        .filter(
            models.GenerationLog.user_id == user.id,
            models.GenerationLog.withdrawal.isnot(None),
        )
        .count()
    )
    if withdrawing_assets > 0:
        blockers.append(
            {
                "code": "withdrawing_assets",
                "count": withdrawing_assets,
                "message": f"{withdrawing_assets} asset withdrawal(s) still in progress",
            }
        )

    unsettled_orders = (
        db.query(models.Order)
        .filter(
            models.Order.user_id == user.id,
            or_(
                models.Order.inventory_reserved == True,
                models.Order.capture_started == True,
                and_(
                    models.Order.status == "pending_payment",
                    models.Order.stripe_checkout_session_id.isnot(None),
                ),
                models.Order.status == "refund_pending",
                models.Order.refund_status.in_(UNSETTLED_REFUND_STATUSES),
                and_(
                    models.Order.order_type == "print",
                    models.Order.status.in_(("paid", "shipping")),
                ),
            ),
        )
        .count()
    )
    unsettled_orders += db.query(models.DigitalCheckout).filter(
        models.DigitalCheckout.user_id == user.id,
        models.DigitalCheckout.state.in_(("creating", "pending", "manual_review")),
    ).count()
    if unsettled_orders > 0:
        blockers.append(
            {
                "code": "unsettled_orders",
                "count": unsettled_orders,
                "message": f"{unsettled_orders} unsettled or active order(s)",
            }
        )

    space_auths = (
        db.query(models.SpaceCreditAuthorization)
        .filter(models.SpaceCreditAuthorization.user_id == user.id)
        .count()
    )
    if space_auths > 0:
        blockers.append(
            {
                "code": "space_credit_authorizations",
                "count": space_auths,
                "message": f"{space_auths} Space credit authorization record(s) (RESTRICT FK)",
            }
        )

    space_reservations = (
        db.query(models.SpaceCreditReservation)
        .filter(models.SpaceCreditReservation.user_id == user.id)
        .count()
    )
    if space_reservations > 0:
        blockers.append(
            {
                "code": "space_credit_reservations",
                "count": space_reservations,
                "message": f"{space_reservations} Space credit reservation record(s) (RESTRICT FK)",
            }
        )

    space_worlds = _count_table_rows_if_exists(db, "worlds", "owner_user_id", user.id)
    if space_worlds > 0:
        blockers.append(
            {
                "code": "space_worlds",
                "count": space_worlds,
                "message": f"{space_worlds} owned Space world(s) (RESTRICT FK)",
            }
        )

    space_entities = _count_table_rows_if_exists(db, "space_world_entities", "owner_user_id", user.id)
    if space_entities > 0:
        blockers.append(
            {
                "code": "space_world_entities",
                "count": space_entities,
                "message": f"{space_entities} owned Space entity record(s) (RESTRICT FK)",
            }
        )

    return blockers


def raise_if_deletion_blocked(blockers: list[dict], *, action: str = "freeze") -> None:
    if not blockers:
        return
    summary = "; ".join(item["message"] for item in blockers)
    verb = "freeze" if action == "freeze" else "delete"
    raise HTTPException(
        status_code=409,
        detail={
            "code": "deletion_blocked",
            "message": f"Cannot {verb} account due to blocking dependencies: {summary}",
            "blockers": blockers,
        },
    )


def freeze_user_for_deletion(
    db: Session,
    user: models.User,
    *,
    now: datetime | None = None,
) -> datetime:
    """Mark user write-frozen and revoke active sessions/API keys in the caller's transaction."""
    frozen_at = now or datetime.now(timezone.utc)
    user.deletion_frozen_at = frozen_at

    db.query(models.AuthSession).filter(
        models.AuthSession.user_id == user.id,
        models.AuthSession.revoked_at.is_(None),
    ).update({"revoked_at": frozen_at}, synchronize_session=False)

    db.query(models.SpaceApiKey).filter(
        models.SpaceApiKey.user_id == user.id,
    ).delete(synchronize_session=False)

    db.query(models.SpaceAgentAuthorization).filter(
        models.SpaceAgentAuthorization.user_id == user.id,
    ).delete(synchronize_session=False)

    db.query(models.SpaceCreditAuthorization).filter(
        models.SpaceCreditAuthorization.user_id == user.id,
        models.SpaceCreditAuthorization.enabled == True,
    ).update({"enabled": False}, synchronize_session=False)

    return frozen_at
