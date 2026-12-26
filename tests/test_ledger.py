import datetime
import json

import pytest

import models
from routers import ledger


def add_external_entry(db, **overrides):
    now = datetime.datetime(2026, 5, 24, 8, 30, tzinfo=datetime.timezone.utc)
    provider = overrides.get("provider", "stripe")
    ext_id = overrides.get("external_id", "2026-05:payment")
    values = {
        "id": overrides.get("id", ledger.external_ledger_id(provider, ext_id)),
        "provider": provider,
        "provider_account": None,
        "external_id": ext_id,
        "entry_type": "revenue",
        "category": "payment",
        "amount": 19.01,
        "gross_amount": 20.00,
        "fee_amount": -0.99,
        "net_amount": 19.01,
        "currency": "USD",
        "description": "Stripe Monthly Net Settlement",
        "public_description": "Stripe Monthly Net Settlement",
        "status": "posted",
        "source": "Stripe Balance Summary",
        "posted_at": now,
        "period_start": None,
        "period_end": None,
        "synced_at": now,
        "raw_payload": {},
    }
    values.update(overrides)
    entry = models.ExternalLedgerEntry(**values)
    db.add(entry)
    return entry


def test_filter_applies_before_pagination_and_keeps_global_summaries(client, db):
    for day, provider in enumerate(("stripe", "stripe", "aws", "aws"), start=1):
        add_external_entry(
            db, provider=provider, external_id=f"day-{day}",
            posted_at=datetime.datetime(2026, 5, day, tzinfo=datetime.timezone.utc),
            amount=10.0 if provider == "stripe" else -1.0,
        )
    db.commit()
    initial = client.get("/api/public/ledger?limit=2").json()
    assert [row["provider"] for row in initial["entries"]] == ["aws", "aws"]
    page = client.get("/api/public/ledger?limit=1&offset=1&provider=stripe").json()
    assert len(page["entries"]) == 1
    assert page["entries"][0]["date"].startswith("2026-05-01")
    assert page["summaries"] == initial["summaries"]
    assert page["summaries"]["all"]["by_currency"]["USD"]["total_value"] == 18.0
    assert client.get("/api/public/ledger?provider=unknown").status_code == 422


def test_get_public_ledger_endpoint_aggregates_stripe_and_aws(client, db):
    now = datetime.datetime(2026, 5, 24, 8, 30, tzinfo=datetime.timezone.utc)
    add_external_entry(db)
    add_external_entry(
        db,
        id=ledger.external_ledger_id("aws", "2026-05-24:UnblendedCost"),
        provider="aws",
        external_id="2026-05-24:UnblendedCost",
        entry_type="expense",
        category="cloud",
        amount=-3.42,
        gross_amount=None,
        fee_amount=None,
        net_amount=-3.42,
        description="AWS Cloud Services",
        public_description="AWS Cloud Services",
        source=ledger.AWS_SOURCE,
        posted_at=datetime.datetime(2026, 5, 24, 0, 0, tzinfo=datetime.timezone.utc),
        period_start=datetime.datetime(2026, 5, 24, 0, 0, tzinfo=datetime.timezone.utc),
        period_end=datetime.datetime(2026, 5, 25, 0, 0, tzinfo=datetime.timezone.utc),
    )
    db.add(
        models.LedgerSyncRun(
            provider="aws",
            source=ledger.AWS_SOURCE,
            status="ok",
            started_at=now,
            finished_at=now,
            records_inserted=1,
            records_updated=0,
        )
    )
    db.commit()

    response = client.get("/skin/api/public/ledger")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()

    assert set(data.keys()) == {"entries", "summaries", "sync"}
    assert data["summaries"]["stripe"]["total"] == "+$19.01"
    assert data["summaries"]["aws"]["total"] == "-$3.42"
    assert data["summaries"]["all"]["total"] == "+$15.59"
    assert data["sync"]["mode"] == "daily_api_snapshot"
    assert data["sync"]["aws"]["last_synced_at"] == "2026-05-24T08:30:00Z"

    providers = {item["provider"] for item in data["entries"]}
    assert providers == {"stripe", "aws"}
    for item in data["entries"]:
        assert {"id", "date", "type", "provider", "source", "desc", "amount", "amount_value"} <= set(item.keys())
        assert item["type"] in ["revenue", "expense"]


@pytest.mark.parametrize(
    "route",
    [
        "/api/public/ledger",
        "/skin/api/public/ledger",
        "/api/open/ledger",
        "/skin/api/open/ledger",
    ],
)
def test_legacy_and_public_ledger_routes_work(client, route):
    response = client.get(route)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


def test_ledger_sync_once_pulls_aws(monkeypatch):
    calls = []
    monkeypatch.setattr(ledger, "sync_aws_billing_job", lambda: calls.append("aws"))

    ledger.sync_ledger_sources_once()

    assert calls == ["aws"]


def test_public_ledger_ignores_local_paid_orders_and_unsupported_providers(client, db):
    db.add(
        models.Order(
            id="LOCALPAIDORDER01",
            user_id="USER000000000001",
            order_type="print",
            status="paid",
            total_price=45.00,
            paid_at=datetime.datetime(2026, 5, 24, 9, 0, tzinfo=datetime.timezone.utc),
            stripe_checkout_session_id="cs_live_local_01",
        )
    )
    add_external_entry(
        db,
        id=ledger.external_ledger_id("platform", "MANUAL-1"),
        provider="platform",
        external_id="MANUAL-1",
        entry_type="expense",
        category="operations",
        amount=-1240.00,
        gross_amount=None,
        fee_amount=None,
        net_amount=-1240.00,
        description="Manual expense ledger",
        public_description="Manual expense ledger",
        source="Manual expense ledger",
    )
    db.commit()

    response = client.get("/skin/api/public/ledger")
    assert response.status_code == 200
    data = response.json()

    assert data["entries"] == []
    assert data["summaries"]["all"]["count"] == 0
    assert data["summaries"]["all"]["total"] == "+$0.00"


def test_public_sync_does_not_expose_fallback_errors(client, monkeypatch):
    monkeypatch.setattr(
        ledger,
        "_aws_sync_state",
        {
            "status": "error",
            "message": "PRIVATE-AWS-ACCOUNT",
            "raw_payload": {"name": "Private"},
        },
    )
    data = client.get("/api/public/ledger").json()
    assert data["sync"]["aws"]["status"] == "error"
    assert "PRIVATE" not in json.dumps(data)
    assert "message" not in data["sync"]["aws"]
