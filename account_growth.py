"""First-party registration cohorts. No analytics identifiers leave the account service."""
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict
from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from config import settings
from models import AccountGrowth, GenerationLog, Order, PetPhotoJob, User
from subscription_billing import utc

Source = Literal[
    "direct", "google", "bing", "youtube", "tiktok", "reddit", "x", "facebook",
    "instagram", "discord", "github", "bilibili", "xiaohongshu", "chatgpt",
    "baidu", "douyin", "pinterest", "yahoo", "other",
]


class AccountActivity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Source


def observe_activity(db: Session, user: User, activity: AccountActivity, now: datetime):
    """Insert once during registration day, then update only the two return flags."""
    created = utc(user.created_at)
    if user.is_admin or not created or created > now:
        return
    age = (now.date() - created.date()).days
    if age == 0:
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        # A second tab, login or refresh must never overwrite the original channel.
        statement = insert(AccountGrowth).values(
            user_id=user.id, source=activity.source, first_seen_at=now,
        ).on_conflict_do_nothing(index_elements=[AccountGrowth.user_id])
    elif age in (1, 7):
        # For existing accounts without a registration-day observation, this is a no-op.
        flag = AccountGrowth.returned_d1 if age == 1 else AccountGrowth.returned_d7
        statement = update(AccountGrowth).where(
            AccountGrowth.user_id == user.id, flag.is_(False),
        ).values({flag: True})
    else:
        return
    db.execute(statement)
    db.commit()


@dataclass
class Counts:
    signups: int = 0
    generated: int = 0
    paid_signups: int = 0
    d1_eligible: int = 0
    d1_retained: int = 0
    d7_eligible: int = 0
    d7_retained: int = 0
    payers: int = 0
    orders: int = 0
    gross_cents: int = 0
    refund_cents: int = 0
    disputed_orders: int = 0
    unknown_refund_orders: int = 0


def _signups(start, today, now):
    # Only count an account once even when both types of jobs succeeded repeatedly.
    skin = exists().where(
        GenerationLog.user_id == User.id,
        GenerationLog.mode.in_(("aigc_image_to_skin", "aigc_image_edit_to_skin", "aigc_text_to_skin")),
        GenerationLog.status == "success",
        GenerationLog.created_at.between(User.created_at, now),
    )
    pet = exists().where(
        PetPhotoJob.user_id == User.id,
        PetPhotoJob.status == "completed",
        PetPhotoJob.created_at.between(User.created_at, now),
    )
    # Require the full target UTC day to have elapsed. No observation is not zero retention.
    observed = AccountGrowth.user_id.is_not(None)
    d1 = observed & (User.created_at < today - timedelta(days=1))
    d7 = observed & (User.created_at < today - timedelta(days=7))
    return (
        select(
            AccountGrowth.source,
            func.count().label("signups"),
            func.count().filter(skin | pet).label("generated"),
            func.count().filter(d1).label("d1_eligible"),
            func.count().filter(d1, AccountGrowth.returned_d1).label("d1_retained"),
            func.count().filter(d7).label("d7_eligible"),
            func.count().filter(d7, AccountGrowth.returned_d7).label("d7_retained"),
        )
        .select_from(User).outerjoin(AccountGrowth)
        .where(User.created_at.between(start, now))
        .group_by(AccountGrowth.source)
    )


def _sales(start, now):
    # Each settled order has a unique Checkout session. Credit logs, attempts,
    # webhook deliveries and the browser return are not independent purchases.
    return (
        select(
            AccountGrowth.source, Order.status, Order.total_price,
            Order.payment_review_state["refunds"].label("refunds"),
            User.created_at.between(start, now).label("new_account"),
            func.row_number().over(partition_by=Order.user_id, order_by=Order.paid_at).label("payer_row"),
        )
        .select_from(Order).join(User, User.id == Order.user_id).outerjoin(AccountGrowth, AccountGrowth.user_id == User.id)
        .where(
            Order.order_type.in_(("credits", "subscription")),
            Order.payment_method == "usd", Order.total_price > 0,
            Order.stripe_checkout_session_id.is_not(None),
            Order.paid_at.between(start, now),
            Order.status.in_(("paid", "refund_pending", "partially_refunded", "refunded", "disputed")),
        )
        .execution_options(yield_per=500)
    )


def _add_sale(bucket: Counts, row):
    if row.payer_row == 1:
        bucket.payers += 1
        bucket.paid_signups += int(bool(row.new_account))
    bucket.orders += 1
    bucket.disputed_orders += int(row.status == "disputed")
    gross = int((Decimal(str(row.total_price)) * 100).to_integral_value())
    bucket.gross_cents += gross
    if row.status == "refunded":
        # Includes older verified full refunds predating itemized refund history.
        bucket.refund_cents += gross
        return
    succeeded = sum(
        item["amount"] for item in (row.refunds or {}).values()
        if item["status"] == "succeeded"
    )
    if succeeded > gross or succeeded < 0 or (row.status == "partially_refunded" and not succeeded):
        bucket.unknown_refund_orders += 1
    else:
        bucket.refund_cents += succeeded


def growth_stats(db: Session, days: int, now: datetime | None = None):
    now = now or datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=days - 1)
    admins = [email.strip().lower() for email in settings.ADMIN_EMAILS.split(",") if email.strip()]
    channels = defaultdict(Counts)

    def bucket(source):
        return channels[source if source in get_args(Source) else "unattributed"]

    def rows(query):
        if admins:
            query = query.where(func.lower(User.email).not_in(admins))
        return db.execute(query)

    for row in rows(_signups(start, today, now)):
        counts = row._asdict()
        group = bucket(counts.pop("source"))
        for field, value in counts.items():
            setattr(group, field, getattr(group, field) + value)
    for row in rows(_sales(start, now)):
        _add_sale(bucket(row.source), row)

    totals = asdict(Counts())
    detail = []
    for source, counts in sorted(channels.items()):
        values = asdict(counts)
        detail.append({"source": source, **values})
        for field, value in values.items():
            totals[field] += value
    return {"days": days, "as_of": now, "totals": totals, "channels": detail}
