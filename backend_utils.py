from credit_balance import lock_balance
from fastapi import HTTPException
from redis import Redis
from config import settings
import datetime
from datetime import timezone, timedelta
from sqlalchemy.orm import Session
import models

# Shared Redis connection
redis_conn = Redis.from_url(
    settings.REDIS_URL,
    health_check_interval=20,
    socket_timeout=5,
    socket_connect_timeout=5,
    retry_on_timeout=True,
)



def is_text_to_skin_enabled() -> bool:
    try:
        val = redis_conn.get("config:text_to_skin_enabled")
        if val is None:
            return True
        return val == b"1"
    except Exception as e:
        print(f"Failed to check config:text_to_skin_enabled in Redis: {e}")
        return True

def is_image_to_skin_enabled() -> bool:
    try:
        val = redis_conn.get("config:image_to_skin_enabled")
        if val is None:
            return True
        return val == b"1"
    except Exception as e:
        print(f"Failed to check config:image_to_skin_enabled in Redis: {e}")
        return True

def is_image_edit_to_skin_enabled() -> bool:
    try:
        val = redis_conn.get("config:image_edit_to_skin_enabled")
        if val is None:
            return True
        return val == b"1"
    except Exception as e:
        print(f"Failed to check config:image_edit_to_skin_enabled in Redis: {e}")
        return True

def _checkout_flag(name: str) -> bool:
    """Checkout requires an explicit opt-in, including after a Redis reset."""
    try:
        return redis_conn.get(f"config:{name}") == b"1"
    except Exception as e:
        print(f"Checkout disabled: failed to read config:{name} ({type(e).__name__})")
        return False


def is_payment_enabled() -> bool:
    return _checkout_flag("payment_enabled")


def is_figure_ordering_enabled() -> bool:
    return _checkout_flag("figure_orders_enabled")



def get_daily_login_credits(user: models.User) -> int:
    """Daily login credit reward is disabled; users receive rolling 31-day login credits only."""
    return 0


def get_daily_free_credits():
    return 0



def get_generation_credit_cost():
    return 3


def get_model_credit_cost(model_name: str, *, is_pro: bool = False) -> int:
    """Free users may have an override; Pro keeps the existing model price."""
    price_keys = [f"config:model_price:{model_name}"]
    if not is_pro:
        price_keys.insert(0, f"config:model_free_price:{model_name}")
    for key in price_keys:
        try:
            val = redis_conn.get(key)
            if val is not None:
                return max(0, int(val.decode("utf-8")))
        except Exception as e:
            print(f"Failed to read {key} from redis: {e}")
    # Fallback: base models default to 0, skin models default to global cost
    from routers.generate import AVAILABlE_TEXT_TO_IMAGE_MODELS, AVAILABLE_IMAGE_EDIT_MODELS
    if model_name in AVAILABlE_TEXT_TO_IMAGE_MODELS or model_name in AVAILABLE_IMAGE_EDIT_MODELS:
        return 0
    return get_generation_credit_cost()


def get_model_display_priority(model_name: str) -> int:
    """Higher values appear first; unconfigured models keep their catalog order."""
    try:
        val = redis_conn.get(f"config:model_display_priority:{model_name}")
        if val is not None:
            return max(0, int(val))
    except Exception as e:
        print(f"Failed to read config:model_display_priority:{model_name} from Redis: {e}")
    return 0


def is_model_pro_exclusive(model_name: str) -> bool:
    try:
        val = redis_conn.get(f"config:model_pro:{model_name}")
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Model configuration service is temporarily unavailable.",
        ) from exc
    if val is not None:
        return val == b"1"
    return False


def is_model_under_maintenance(model_name: str) -> bool:
    try:
        val = redis_conn.get(f"config:model_maintenance:{model_name}")
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Model configuration service is temporarily unavailable.",
        ) from exc
    if val is not None:
        return val == b"1"
    return False





MONTHLY_LOGIN_INTERVAL_DAYS = 31


def _to_utc(dt: datetime.datetime | None) -> datetime.datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def get_next_monthly_login_info(db: Session, user: models.User) -> tuple[datetime.datetime, int]:
    """Return (next_claim_at_utc, days_remaining) for the rolling 31-day +10 credit login reward."""
    import math

    now_utc = datetime.datetime.now(timezone.utc)
    last_monthly = (
        db.query(models.CreditLog)
        .filter(
            models.CreditLog.user_id == user.id,
            models.CreditLog.action == "monthly_login",
        )
        .order_by(models.CreditLog.created_at.desc())
        .first()
    )
    if not last_monthly or not last_monthly.created_at:
        return now_utc, 0
    next_at = _to_utc(last_monthly.created_at) + timedelta(days=MONTHLY_LOGIN_INTERVAL_DAYS)
    if next_at <= now_utc:
        return now_utc, 0
    days_remaining = max(1, math.ceil((next_at - now_utc).total_seconds() / 86400.0))
    return next_at, days_remaining


def award_daily_login_credits(db: Session, user: models.User):
    import time
    from subscription_billing import award_due_pro_cycle_credits

    if user.is_deletion_frozen:
        return

    now_utc = datetime.datetime.now(timezone.utc)
    today_utc = now_utc.date()

    pro_grant_due = bool(
        (user.pro_credit_grants_remaining or 0) > 0
        and user.pro_credit_next_grant_at
        and _to_utc(user.pro_credit_next_grant_at) <= now_utc
    )

    # 1. Fast path check: if today's daily login is already granted and no Pro cycle grant is due, skip
    if user.last_login_date == today_utc and not pro_grant_due:
        return

    # 2. Acquire lock with retry (blocking lock)
    lock_key = f"lock:award_credits:{user.id}"
    acquired = False
    try:
        retries = 20  # Try for 2 seconds (20 * 0.1s)
        while retries > 0:
            if redis_conn.set(lock_key, "1", ex=10, nx=True):
                acquired = True
                break
            time.sleep(0.1)
            retries -= 1
    except Exception as e:
        print(f"Redis lock failed: {e}. Falling back to lock-free execution.")
        acquired = True

    if not acquired:
        print(f"Could not acquire lock for user {user.id} after retries")
        return

    try:
        # Refresh user from DB to get the latest state after acquiring the lock
        db.refresh(user, with_for_update=True)
        if user.is_deletion_frozen:
            return
        changed = False

        # 0. Due Pro cycle credit grant (personal 31-day rolling anchor)
        previous_remaining = user.pro_credit_grants_remaining
        award_due_pro_cycle_credits(db, user, now=now_utc)
        if user.pro_credit_grants_remaining != previous_remaining:
            changed = True

        if user.last_login_date != today_utc:
            # 1. Rolling 31-day login reward (+10 credits, aligned with 31-day Pro cycles)
            last_monthly = (
                db.query(models.CreditLog)
                .filter(
                    models.CreditLog.user_id == user.id,
                    models.CreditLog.action == "monthly_login",
                )
                .order_by(models.CreditLog.created_at.desc())
                .first()
            )
            eligible_monthly = (
                last_monthly is None
                or not last_monthly.created_at
                or now_utc >= _to_utc(last_monthly.created_at) + timedelta(days=MONTHLY_LOGIN_INTERVAL_DAYS)
            )

            if eligible_monthly:
                monthly_awarded = 10
                user.credits = (user.credits or 0) + monthly_awarded

                monthly_log = models.CreditLog(
                    user_id=user.id,
                    amount=monthly_awarded,
                    action="monthly_login",
                    source="31-Day Login Reward",
                )
                db.add(monthly_log)

                monthly_notif = models.ForumNotification(
                    user_id=user.id,
                    sender_id=None,
                    type="monthly_login",
                    post_id=None,
                    comment_id=str(monthly_awarded),
                    is_read=False,
                )
                db.add(monthly_notif)

            # 2. Record daily visit date (no daily credit reward granted)
            user.last_login_date = today_utc
            changed = True

        if changed:
            db.commit()
            db.refresh(user)
    finally:
        try:
            redis_conn.delete(lock_key)
        except Exception as e:
            print(f"Failed to release Redis lock: {e}")


def award_subscription_credits(
    db: Session,
    user: models.User,
    pro_level: str,
    subscription_id: str,
    is_webhook: bool,
    *,
    paid_at,
    custom_credits: int | None = None,
    source_label: str | None = None,
    idempotency_key: str | None = None,
):
    """Grant Pro pass / cycle / upgrade bonus credits idempotently."""
    paid_at = _to_utc(paid_at) or datetime.datetime.now(timezone.utc)
    key = idempotency_key or f"subscription:{subscription_id}:{paid_at.isoformat()}"
    lock_balance(db, user)
    if db.query(models.CreditLog).filter(models.CreditLog.idempotency_key == key).first():
        return False

    granted_credits = (
        int(custom_credits)
        if custom_credits is not None
        else (280 if pro_level == "pro-max" else 90)
    )
    if granted_credits <= 0:
        return False

    user.credits = (user.credits or 0) + granted_credits

    if source_label:
        source_str = source_label[:100]
    else:
        source_str = (
            f"Pro Membership Webhook Grant: {subscription_id}"
            if is_webhook
            else f"Pro Membership Activation Grant: {subscription_id}"
        )[:100]

    credit_log = models.CreditLog(
        user_id=user.id,
        amount=granted_credits,
        action="subscription_grant",
        source=source_str,
        idempotency_key=key,
    )
    db.add(credit_log)

    notif = models.ForumNotification(
        user_id=user.id,
        sender_id=None,
        type="subscription_grant",
        post_id=None,
        comment_id=str(granted_credits),
        is_read=False,
    )
    db.add(notif)
    # SessionLocal disables autoflush. A subsequent lock_balance() refresh
    # must see this grant and its idempotency key within the same transaction.
    db.flush()
    print(f"Awarded {granted_credits} Pro credits to user {user.id} ({pro_level}) for {subscription_id}")
    return True


def paginate_response(items: list, total: int, page: int, page_size: int, **kwargs):
    """
    Standardize pagination response structure.
    """
    res = {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size if page_size > 0 else 1
    }
    res.update(kwargs)
    return res
