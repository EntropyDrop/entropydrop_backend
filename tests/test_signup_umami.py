from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
import signup_umami as report


def example(**kwargs):
    return {**dict(date="2026-12-31", signups=11, covered=9, unknown=2, unique_ips=5,
                   duplicates=4, ips_3plus=1, ips_5plus=1, max_per_ip=5, partial=True), **kwargs}


def test_allowlist_and_zero_denominator():
    data = report.properties(example(user_id="ignored", address="ignored", extra="ignored"))
    assert set(data) == set(report.FIELDS) | {"report_day", "period", "duplicate_pct"}
    assert data["duplicate_pct"] == Decimal("44.44") and data["period"] == "partial"
    unknown = report.properties(example(covered=0, unknown=11, unique_ips=0, duplicates=0,
                                        max_per_ip=0, ips_3plus=0, ips_5plus=0, partial=False))
    assert "duplicate_pct" not in unknown
    assert unknown["period"] == "complete"


@pytest.mark.parametrize("item", [dict(unknown=3), dict(duplicates=0), dict(ips_5plus=3),
                                  dict(max_per_ip=-1), dict(covered="9"), dict(partial=1)])
def test_invalid_totals(item):
    with pytest.raises(ValueError):
        report.properties(example(**item))


def test_isolated_site_identity_and_target(monkeypatch):
    source = uuid4()
    assert source != report.target_id(source) == report.target_id(source)
    monkeypatch.setenv("SIGNUP_UMAMI_DATABASE", "https://example.test")
    monkeypatch.setenv("SIGNUP_UMAMI_SOURCE", str(source))
    with pytest.raises(ValueError):
        report.destination()


def test_maintenance_without_export(db, monkeypatch):
    import database
    from models import SignupDayKey, SignupIPBucket
    from sqlalchemy.orm import sessionmaker
    from datetime import timedelta
    old = datetime.now(timezone.utc).date() - timedelta(days=3)
    db.add(SignupDayKey(day=old, secret=b"s" * 32))
    db.add(SignupIPBucket(day=old, digest=b"h" * 32, hits=1))
    db.commit()
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db.get_bind()))
    assert report.collect(2) == []
    assert not db.query(SignupDayKey).count()
    assert not db.query(SignupIPBucket).count()
