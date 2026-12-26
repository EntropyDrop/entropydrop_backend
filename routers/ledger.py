"""Public financial transparency ledger (AWS cloud costs + standardized ledger entries)."""
import asyncio
import datetime
from decimal import Decimal
import hashlib
import re
from typing import Any, Literal

import boto3
from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from config import settings
from database import SessionLocal, get_db
import models

router = APIRouter(prefix="/api/public", tags=["ledger"])
legacy_open_router = APIRouter(prefix="/api/open", tags=["ledger"])

AWS_SOURCE = "AWS Cost Explorer"
PUBLIC_LEDGER_STATUSES = {"posted", "estimated"}
PUBLIC_LEDGER_PROVIDERS = {"aws", "stripe", "bank"}
DEFAULT_PUBLIC_LEDGER_LIMIT = 500
MAX_PUBLIC_LEDGER_LIMIT = 2000

_aws_sync_state: dict[str, Any] = {"status": "not_synced", "last_synced_at": None}


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def isoformat_z(value: datetime.datetime | None = None) -> str:
    dt = value or utc_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_amount_value(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if not value:
        return 0.0
    cleaned = str(value).strip().replace("$", "").replace(",", "")
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def format_money(amount: float | Decimal, currency: str = "USD") -> str:
    sign = "+" if amount >= 0 else "-"
    prefix = "$" if currency.upper() == "USD" else f"{currency.upper()} "
    return f"{sign}{prefix}{abs(amount):.2f}"


def external_ledger_id(provider: str, external_id: str) -> str:
    raw = f"{provider}:{external_id}"
    if len(raw) <= 220:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"{provider}:{digest}"


def parse_aws_date(date_str: str) -> datetime.datetime:
    try:
        parsed = datetime.date.fromisoformat(date_str)
        return datetime.datetime.combine(parsed, datetime.time.min, tzinfo=datetime.timezone.utc)
    except Exception:
        return utc_now()


def upsert_external_entry(db: Session, values: dict[str, Any]) -> str:
    provider = values["provider"]
    external_id = values["external_id"]
    entry_id = external_ledger_id(provider, external_id)
    existing = (
        db.query(models.ExternalLedgerEntry)
        .filter(
            models.ExternalLedgerEntry.provider == provider,
            models.ExternalLedgerEntry.external_id == external_id,
        )
        .first()
    )

    now = utc_now()
    values = {**values, "id": entry_id, "updated_at": now}

    if existing:
        for key, value in values.items():
            if key not in {"id", "created_at"}:
                setattr(existing, key, value)
        return "updated"

    db.add(models.ExternalLedgerEntry(**values, created_at=now))
    return "inserted"


def record_sync_run(
    db: Session,
    *,
    provider: str,
    source: str,
    status: str,
    started_at: datetime.datetime,
    range_start: datetime.datetime | None = None,
    range_end: datetime.datetime | None = None,
    records_inserted: int = 0,
    records_updated: int = 0,
    error_message: str | None = None,
    metadata_json: dict[str, Any] | None = None,
) -> models.LedgerSyncRun:
    run = models.LedgerSyncRun(
        provider=provider,
        source=source,
        status=status,
        range_start=range_start,
        range_end=range_end,
        started_at=started_at,
        finished_at=utc_now(),
        records_inserted=records_inserted,
        records_updated=records_updated,
        error_message=error_message,
        metadata_json=metadata_json,
    )
    db.add(run)
    return run


def sync_state_from_db(db: Session, provider: str, fallback: dict[str, Any]) -> dict[str, Any]:
    run = (
        db.query(models.LedgerSyncRun)
        .filter(models.LedgerSyncRun.provider == provider)
        .order_by(models.LedgerSyncRun.started_at.desc())
        .first()
    )

    status = run.status if run else fallback.get("status")
    return {
        "status": status if status in {"ok", "error", "not_synced", "not_configured", "skipped"} else "unknown",
        "last_synced_at": (
            isoformat_z(run.finished_at or run.started_at) if run else fallback.get("last_synced_at")
        )
        if status == "ok"
        else None,
    }


def public_entry_from_model(entry: models.ExternalLedgerEntry) -> dict[str, Any]:
    posted_at = entry.posted_at or entry.created_at or utc_now()
    amount = round(entry.amount or 0.0, 2)
    public_type = (
        entry.entry_type
        if entry.entry_type in {"revenue", "expense"}
        else ("revenue" if amount >= 0 else "expense")
    )

    result = {
        "id": entry.id,
        "date": posted_at.strftime("%Y-%m-%d %H:%M"),
        "type": public_type,
        "provider": entry.provider,
        "category": entry.category,
        "source": entry.source,
        "desc": entry.public_description or entry.description or entry.source,
        "amount": format_money(amount, entry.currency or "USD"),
        "amount_value": amount,
        "currency": entry.currency or "USD",
        "status": entry.status,
    }

    optional_values = {
        "period_start": isoformat_z(entry.period_start) if entry.period_start else None,
        "period_end": isoformat_z(entry.period_end) if entry.period_end else None,
        "synced_at": isoformat_z(entry.synced_at) if entry.synced_at else None,
        "gross_amount": entry.gross_amount,
        "fee_amount": entry.fee_amount,
        "net_amount": entry.net_amount,
    }
    for key, value in optional_values.items():
        if value is not None:
            result[key] = value

    return result


def public_currency(value: str | None) -> str:
    currency = (value or "USD").strip().upper()
    return currency if re.fullmatch(r"[A-Z]{3}", currency) else "XXX"


def _format_entry_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, str):
        try:
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return value[:16]
    return None


def public_external_entries(
    db: Session,
    *,
    limit: int = DEFAULT_PUBLIC_LEDGER_LIMIT,
    offset: int = 0,
    provider: str | None = None,
) -> list[dict[str, Any]]:
    query = db.query(models.ExternalLedgerEntry).filter(
        models.ExternalLedgerEntry.provider.in_(PUBLIC_LEDGER_PROVIDERS),
        models.ExternalLedgerEntry.status.in_(PUBLIC_LEDGER_STATUSES),
    )
    if provider is not None:
        query = query.filter(models.ExternalLedgerEntry.provider == provider)
    rows = (
        query.order_by(
            models.ExternalLedgerEntry.posted_at.desc(),
            models.ExternalLedgerEntry.id.desc(),
        )
        .offset(max(0, int(offset)))
        .limit(max(1, min(int(limit), MAX_PUBLIC_LEDGER_LIMIT)))
        .all()
    )
    entries = [public_entry_from_model(row) for row in rows]
    return sorted(entries, key=lambda entry: (entry["date"], entry["id"]), reverse=True)


def build_summaries_from_db(db: Session) -> dict[str, dict[str, Any]]:
    rows = (
        db.query(
            models.ExternalLedgerEntry.provider,
            models.ExternalLedgerEntry.currency,
            func.count(models.ExternalLedgerEntry.id),
            func.coalesce(
                func.sum(case((models.ExternalLedgerEntry.amount >= 0, models.ExternalLedgerEntry.amount), else_=0.0)),
                0.0,
            ),
            func.coalesce(
                func.sum(case((models.ExternalLedgerEntry.amount < 0, models.ExternalLedgerEntry.amount), else_=0.0)),
                0.0,
            ),
            func.max(func.coalesce(models.ExternalLedgerEntry.posted_at, models.ExternalLedgerEntry.created_at)),
        )
        .filter(
            models.ExternalLedgerEntry.provider.in_(PUBLIC_LEDGER_PROVIDERS),
            models.ExternalLedgerEntry.status.in_(PUBLIC_LEDGER_STATUSES),
        )
        .group_by(models.ExternalLedgerEntry.provider, models.ExternalLedgerEntry.currency)
        .all()
    )

    def _summarize(target_provider: str | None) -> dict[str, Any]:
        buckets: dict[str, dict[str, Any]] = {}
        total_count = 0
        last_entry_at: str | None = None
        for provider, raw_currency, count, rev_sum, exp_sum, max_posted in rows:
            if target_provider is not None and provider != target_provider:
                continue
            cur = public_currency(raw_currency)
            cnt = int(count or 0)
            total_count += cnt
            entry_date = _format_entry_date(max_posted)
            if entry_date and (last_entry_at is None or entry_date > last_entry_at):
                last_entry_at = entry_date
            bucket = buckets.setdefault(cur, {"count": 0, "revenue": Decimal(0), "expense": Decimal(0)})
            bucket["count"] += cnt
            bucket["revenue"] += Decimal(str(round(float(rev_sum or 0.0), 2)))
            bucket["expense"] += Decimal(str(round(float(exp_sum or 0.0), 2)))

        by_currency: dict[str, dict[str, Any]] = {}
        for cur, bucket in sorted(buckets.items()):
            revenue_value = float(round(bucket["revenue"], 2))
            expense_value = float(round(bucket["expense"], 2))
            total_value = float(round(bucket["revenue"] + bucket["expense"], 2))
            by_currency[cur] = {
                "currency": cur,
                "count": bucket["count"],
                "total": format_money(total_value, cur),
                "total_value": total_value,
                "revenue": format_money(revenue_value, cur),
                "revenue_value": revenue_value,
                "expense": format_money(expense_value, cur),
                "expense_value": expense_value,
            }
        single = next(iter(by_currency.values())) if len(by_currency) == 1 else {}
        return {
            "count": total_count,
            "by_currency": by_currency,
            "total": single.get("total", None if total_count else "+$0.00"),
            "total_value": single.get("total_value", None if total_count else 0.0),
            "revenue": single.get("revenue", None if total_count else "+$0.00"),
            "revenue_value": single.get("revenue_value", None if total_count else 0.0),
            "expense": single.get("expense", None if total_count else "+$0.00"),
            "expense_value": single.get("expense_value", None if total_count else 0.0),
            "last_entry_at": last_entry_at,
        }

    return {
        "all": _summarize(None),
        "aws": _summarize("aws"),
        "stripe": _summarize("stripe"),
    }


def build_summary(entries: list[dict[str, Any]], provider: str | None = None) -> dict[str, Any]:
    scoped = [entry for entry in entries if provider is None or entry.get("provider") == provider]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in scoped:
        grouped.setdefault(public_currency(entry.get("currency")), []).append(entry)
    by_currency = {}
    for currency, currency_entries in sorted(grouped.items()):
        revenue = Decimal(0)
        expense = Decimal(0)
        for entry in currency_entries:
            amount = Decimal(str(parse_amount_value(entry.get("amount_value", entry.get("amount")))))
            revenue += Decimal(str(entry.get("revenue_value", max(amount, 0))))
            expense += Decimal(str(entry.get("expense_value", min(amount, 0))))
        revenue_value, expense_value = float(round(revenue, 2)), float(round(expense, 2))
        total_value = float(round(revenue + expense, 2))
        by_currency[currency] = {
            "currency": currency,
            "count": len(currency_entries),
            "total": format_money(total_value, currency),
            "total_value": total_value,
            "revenue": format_money(revenue_value, currency),
            "revenue_value": revenue_value,
            "expense": format_money(expense_value, currency),
            "expense_value": expense_value,
        }
    single = next(iter(by_currency.values())) if len(by_currency) == 1 else {}
    return {
        "count": len(scoped),
        "by_currency": by_currency,
        "total": single.get("total", None if scoped else "+$0.00"),
        "total_value": single.get("total_value", None if scoped else 0.0),
        "revenue": single.get("revenue", None if scoped else "+$0.00"),
        "revenue_value": single.get("revenue_value", None if scoped else 0.0),
        "expense": single.get("expense", None if scoped else "+$0.00"),
        "expense_value": single.get("expense_value", None if scoped else 0.0),
        "last_entry_at": max((entry.get("date") for entry in scoped), default=None),
    }


def fetch_aws_cost_explorer_entries() -> tuple[
    list[dict[str, Any]], str, datetime.datetime | None, datetime.datetime | None
]:
    if not settings.AWS_ACCESS_KEY_ID or not settings.AWS_SECRET_ACCESS_KEY:
        print("[!] AWS credentials not configured. Skipping Cost Explorer query.")
        return [], "not_configured", None, None

    try:
        ce_client = boto3.client(
            "ce",
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
            region_name="us-east-1",
        )

        now = utc_now()
        lookback_days = max(1, settings.LEDGER_AWS_LOOKBACK_DAYS)
        start_date = (now.date() - datetime.timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        end_date = now.date().strftime("%Y-%m-%d")
        range_start = parse_aws_date(start_date)
        range_end = parse_aws_date(end_date)

        print(f"[*] Querying AWS Cost Explorer from {start_date} to {end_date}...")
        response = ce_client.get_cost_and_usage(
            TimePeriod={"Start": start_date, "End": end_date},
            Granularity="DAILY",
            Metrics=["UnblendedCost"],
        )

        entries: list[dict[str, Any]] = []
        synced_at = utc_now()
        for row in response.get("ResultsByTime", []):
            time_period = row.get("TimePeriod", {})
            start = time_period.get("Start", "")
            end = time_period.get("End", "")
            cost_str = row.get("Total", {}).get("UnblendedCost", {}).get("Amount", "0")
            cost = float(cost_str)

            if cost < 0.005:
                continue

            period_start = parse_aws_date(start)
            period_end = parse_aws_date(end)
            amount = -round(cost, 2)
            entries.append(
                {
                    "provider": "aws",
                    "provider_account": None,
                    "external_id": f"{start}:UnblendedCost",
                    "entry_type": "expense",
                    "category": "cloud",
                    "amount": amount,
                    "gross_amount": None,
                    "fee_amount": None,
                    "net_amount": amount,
                    "currency": "USD",
                    "description": "AWS Cloud Services",
                    "public_description": "AWS Cloud Services",
                    "status": "estimated" if row.get("Estimated") else "posted",
                    "source": AWS_SOURCE,
                    "posted_at": period_start,
                    "period_start": period_start,
                    "period_end": period_end,
                    "synced_at": synced_at,
                    "raw_payload": {
                        "metric": "UnblendedCost",
                        "amount": cost_str,
                        "estimated": bool(row.get("Estimated")),
                        "period": time_period,
                    },
                }
            )

        return entries, "ok", range_start, range_end
    except Exception as e:
        print(f"[!] Failed to fetch costs from AWS Cost Explorer: {e}")
        return [], "error", None, None


def sync_aws_billing_job() -> None:
    global _aws_sync_state

    started_at = utc_now()
    db = SessionLocal()
    try:
        entries, status, range_start, range_end = fetch_aws_cost_explorer_entries()
        inserted = 0
        updated = 0

        if status == "ok":
            for entry in entries:
                result = upsert_external_entry(db, entry)
                if result == "inserted":
                    inserted += 1
                else:
                    updated += 1

        record_sync_run(
            db,
            provider="aws",
            source=AWS_SOURCE,
            status=status,
            started_at=started_at,
            range_start=range_start,
            range_end=range_end,
            records_inserted=inserted,
            records_updated=updated,
            error_message=None if status == "ok" else "AWS billing sync skipped or failed",
            metadata_json={"lookback_days": settings.LEDGER_AWS_LOOKBACK_DAYS},
        )
        db.commit()

        _aws_sync_state = {
            "status": status,
            "last_synced_at": isoformat_z(started_at) if status == "ok" else None,
            "records_inserted": inserted,
            "records_updated": updated,
        }
        print(f"[*] AWS billing sync complete. Inserted {inserted}, updated {updated}.")
    except Exception as e:
        db.rollback()
        _aws_sync_state = {"status": "error", "last_synced_at": None, "message": str(e)}
        print(f"[!] AWS billing sync failed: {e}")
    finally:
        db.close()


def sync_ledger_sources_once() -> None:
    sync_aws_billing_job()


async def start_ledger_sync_job() -> None:
    await asyncio.sleep(5)
    while True:
        try:
            await asyncio.to_thread(sync_ledger_sources_once)
        except Exception as e:
            print("[!] Background ledger sync exception:", e)
        await asyncio.sleep(settings.LEDGER_SYNC_INTERVAL_SECONDS)


@legacy_open_router.get("/ledger", include_in_schema=False)
@router.get("/ledger")
def get_public_ledger(
    response: Response,
    limit: int = Query(default=DEFAULT_PUBLIC_LEDGER_LIMIT, ge=1, le=MAX_PUBLIC_LEDGER_LIMIT),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    provider: Literal["aws", "stripe", "bank"] | None = None,
):
    response.headers["Cache-Control"] = "no-store"
    entries = public_external_entries(db, limit=limit, offset=offset, provider=provider)

    return {
        "entries": entries,
        "summaries": build_summaries_from_db(db),
        "sync": {
            "mode": "daily_api_snapshot",
            "interval_seconds": settings.LEDGER_SYNC_INTERVAL_SECONDS,
            "generated_at": isoformat_z(),
            "aws": {
                **sync_state_from_db(db, "aws", _aws_sync_state),
                "lookback_days": settings.LEDGER_AWS_LOOKBACK_DAYS,
            },
        },
    }
