"""Registration counters only. No durable account, network or client identifiers."""
import hmac
import ipaddress
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Request
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from models import SignupDaily, SignupDayKey, SignupIPBucket, User
from rate_limit import _forwarded_client_ip, _is_trusted_proxy

logger = logging.getLogger(__name__)
BEIJING = timezone(timedelta(hours=8))
_daily = SignupDaily.__table__
_keys = SignupDayKey.__table__
_buckets = SignupIPBucket.__table__


def _day(instant: datetime):
    # SQLite returns naive UTC timestamps for the account's created_at.
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(BEIJING).date()


def _public_address(request: Request) -> bytes | None:
    """An unusable address contributes to missing coverage, never a shared proxy bucket."""
    if not request.client or any(request.headers.get(k) == "1" for k in ("DNT", "Sec-GPC")):
        return None
    host = request.client.host
    if _is_trusted_proxy(host):
        # Production ALB appends the peer to XFF. X-Real-IP can be supplied by
        # the caller and must not rescue a malformed or missing proxy chain.
        chain = request.headers.getlist("X-Forwarded-For")
        if len(chain) != 1:
            return None
        host = _forwarded_client_ip(chain[0])
    if not host or "%" in host:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if not address.is_global or address.is_multicast or address.is_reserved or _is_trusted_proxy(str(address)):
        return None
    return address.packed


def cleanup_signup_ips(db: Session, now: datetime | None = None) -> None:
    """Call periodically even on quiet days. The caller owns the transaction."""
    today = _day(now or datetime.now(timezone.utc))
    db.execute(delete(_buckets).where(_buckets.c.day < today))
    db.execute(delete(_keys).where(_keys.c.day < today))


def _bucket_hits(db: Session, insert, request: Request, created: datetime, new_day: bool) -> int | None:
    day = _day(created)
    if new_day:
        cleanup_signup_ips(db, created)
        secret = secrets.token_bytes(32)
        db.execute(_keys.insert().values(day=day, secret=secret))
    else:
        secret = db.scalar(select(_keys.c.secret).where(_keys.c.day == day))
        if not secret:
            # Never re-key an open day after losing the UNLOGGED tables.
            return None

    address = _public_address(request)
    if not address:
        return 0
    digest = hmac.digest(secret, address, "sha256")
    return db.scalar(
        insert(_buckets).values(day=day, digest=digest, hits=1)
        .on_conflict_do_update(
            index_elements=[_buckets.c.day, _buckets.c.digest],
            set_={"hits": _buckets.c.hits + 1},
        )
        .returning(_buckets.c.hits)
    )


def _count(db: Session, created: datetime, request: Request) -> None:
    day = _day(created)
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    if insert is pg_insert:
        # Bound any contention on the daily row. The outer transaction commits
        # immediately after this savepoint, with no other business writes.
        db.execute(text("SET LOCAL lock_timeout = '500ms'"))

    # Serialise daily updates, including the first two signups of a new day.
    new_day = db.scalar(
        insert(_daily).values(day=day)
        .on_conflict_do_nothing(index_elements=[_daily.c.day])
        .returning(_daily.c.day)
    )
    row = db.execute(select(_daily).where(_daily.c.day == day).with_for_update()).one()
    partial = db.scalar(select(func.min(_daily.c.day))) == day if new_day else row.partial
    # Keep one durable signup even if an ephemeral write fails. Rolling back
    # this inner savepoint also undoes any already-incremented IP bucket.
    try:
        with db.begin_nested():
            hits = _bucket_hits(db, insert, request, created, bool(new_day))
    except Exception:
        logger.warning("Signup IP coverage unavailable")
        hits = None
    if hits is None:
        partial = True
        hits = 0

    db.execute(update(_daily).where(_daily.c.day == day).values(
        signups=row.signups + 1,
        covered=row.covered + int(hits > 0),
        unique_ips=row.unique_ips + int(hits == 1),
        ips_3plus=row.ips_3plus + int(hits == 3),
        ips_5plus=row.ips_5plus + int(hits == 5),
        max_per_ip=max(row.max_per_ip, hits),
        partial=partial,
    ))


def record_signup(db: Session, user: User, request: Request) -> None:
    """Call only after inserting a new user, before committing the transaction."""
    if user.is_admin:
        return
    try:
        with db.begin_nested():
            _count(db, user.created_at, request)
    except Exception:
        # Never include SQL parameters, the request or its exception in the log.
        logger.warning("Signup counters unavailable")


def daily_signups(db: Session, days: int, now: datetime | None = None) -> dict:
    """Read aggregate columns only. Days without observations are omitted."""
    now = now or datetime.now(timezone.utc)
    today = _day(now)
    first = today - timedelta(days=days - 1)
    result = db.execute(
        select(_daily).where(_daily.c.day.between(first, today)).order_by(_daily.c.day.desc())
    )
    rows = [
        dict(
            date=row.day.isoformat(), signups=row.signups, covered=row.covered,
            unique_ips=row.unique_ips, unknown=row.signups - row.covered,
            duplicates=row.covered - row.unique_ips, ips_3plus=row.ips_3plus,
            ips_5plus=row.ips_5plus, max_per_ip=row.max_per_ip,
            partial=row.partial or row.day == today,
        )
        for row in result
    ]
    return dict(as_of=now.isoformat(), timezone="Asia/Shanghai", days=days, rows=rows)
