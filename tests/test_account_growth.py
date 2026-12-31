from datetime import datetime, timedelta, timezone

from account_growth import AccountActivity, growth_stats, observe_activity
from auth import create_access_token, get_current_admin
from config import settings
from main import app
from models import AccountGrowth, GenerationLog, Order, PetPhotoJob, User


def account(db, identity, created):
    user = User(id=identity, email=f"{identity}@example.test", created_at=created)
    db.add(user)
    db.commit()
    return user


def auth_header(user):
    return {"Authorization": f'Bearer {create_access_token({"sub": user.id})}'}


def test_activity_is_private_authenticated_and_never_grants_credits(client, db, monkeypatch):
    url = "/api/users/me/activity"
    now = datetime.now(timezone.utc)
    user = account(db, "original", now)
    headers = auth_header(user)
    body = {"source": "youtube"}
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, headers=headers, json={"source": user.email}).status_code == 422
    assert client.post(url, headers=headers, json={**body, "user_id": "override"}).status_code == 422
    assert client.post(url, headers={**headers, "Origin": "https://example.test"}, json=body).status_code == 403
    for name in ("DNT", "Sec-GPC"):
        assert client.post(url, headers={**headers, name: "1"}, json=body).status_code == 204
    monkeypatch.setattr(settings, "ADMIN_EMAILS", user.email.upper())
    assert client.post(url, headers=headers, json=body).status_code == 204
    assert db.query(AccountGrowth).count() == 0
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "")
    response = client.post(url, headers=headers, json=body)
    assert response.status_code == 204 and not response.content
    assert "no-store" in response.headers["cache-control"]
    first_seen = db.get(AccountGrowth, user.id).first_seen_at
    assert client.post("/skin" + url, headers=headers, json={"source": "direct"}).status_code == 204
    observation = db.query(AccountGrowth).one()
    assert (observation.source, observation.first_seen_at) == ("youtube", first_seen)
    assert not observation.returned_d1 and not observation.returned_d7
    db.refresh(user)
    assert user.last_login_date is None and user.credits == 0
    user.deletion_frozen_at = now
    db.commit()
    assert client.post(url, headers=headers, json=body).status_code == 403


def test_monitor_requires_admin_validates_window_and_omits_identifiers(client, db):
    user = account(db, "private-id", datetime.now(timezone.utc))
    url = "/api/monitor/growth-stats"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=auth_header(user)).status_code == 403
    app.dependency_overrides[get_current_admin] = lambda: user
    for days in (0, 366):
        assert client.get(url, params={"days": days}).status_code == 422
    response = client.get(url)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert response.json()["days"] == 30
    assert response.json()["totals"]["signups"] == 1
    assert response.json()["channels"][0]["source"] == "unattributed"
    assert user.id not in response.text and user.email not in response.text


def test_cohorts_no_backfill_and_full_utc_day_denominators(db, monkeypatch):
    joined = datetime(2026, 5, 10, 23, 59, tzinfo=timezone.utc)
    start = joined.replace(hour=0, minute=0)
    source = AccountActivity(source="tiktok")
    direct = AccountActivity(source="direct")
    admin = account(db, "admin", joined)
    monkeypatch.setattr(settings, "ADMIN_EMAILS", admin.email.upper())
    observed = account(db, "observed", joined)
    absent = account(db, "absent", joined)
    legacy = account(db, "legacy", joined)
    for user in (observed, absent, admin):
        observe_activity(db, user, source, joined)
    for day in (1, 1, 2, 7, 8):
        for user in (observed, legacy):
            observe_activity(db, user, direct, start + timedelta(days=day))
    assert db.get(AccountGrowth, legacy.id) is None
    assert db.query(AccountGrowth).count() == 2
    assert db.get(AccountGrowth, observed.id).source == "tiktok"
    for day, eligible, retained in ((1, 0, 0), (2, 2, 1), (7, 2, 1), (8, 2, 1)):
        totals = growth_stats(db, 30, start + timedelta(days=day))["totals"]
        assert totals["signups"] == 3
        assert (totals["d1_eligible"], totals["d1_retained"]) == (eligible, retained)
        assert (totals["d7_eligible"], totals["d7_retained"]) == ((2, 1) if day == 8 else (0, 0))
    assert not growth_stats(db, 7, start + timedelta(days=7))["channels"]


def test_generated_counts_unique_accounts_and_only_real_successes(db):
    now = datetime.now(timezone.utc)
    earlier = now - timedelta(hours=1)
    for name in ("both", "none", "pet"):
        account(db, name, earlier)
    for name, mode, status in [
        ("both", "aigc_image_to_skin", "success"),
        ("both", "aigc_text_to_skin", "success"),
        ("none", "human_edit", "success"),
        ("none", "human_upload", "success"),
        ("none", "aigc_image_edit_to_skin", "failed"),
    ]:
        db.add(GenerationLog(user_id=name, mode=mode, status=status, created_at=now))
    for name in ("both", "pet", "none"):
        db.add(PetPhotoJob(
            user_id=name, request_id=name, license="private", pro_priority=False, credits_charged=5,
            status="failed" if name == "none" else "completed", created_at=now,
        ))
    db.commit()
    totals = growth_stats(db, 7, now)["totals"]
    assert totals["generated"] == 2 and totals["signups"] == 3


def test_order_cohort_counts_amounts_once_and_never_exports_payment_data(db, monkeypatch):
    now = datetime(2026, 5, 21, 12, tzinfo=timezone.utc)
    recent = now - timedelta(days=2)
    admin = account(db, "operator", recent)
    monkeypatch.setattr(settings, "ADMIN_EMAILS", admin.email)
    buyer = account(db, "buyer", recent)
    legacy = account(db, "older", now - timedelta(days=90))
    observe_activity(db, buyer, AccountActivity(source="reddit"), recent)
    observe_activity(db, buyer, AccountActivity(source="direct"), now)

    def purchase(user, key, **changes):
        fields = dict(user_id=user.id, order_type="credits", status="paid", total_price=5.05,
                      stripe_checkout_session_id=f"checkout-{key}", paid_at=now)
        db.add(Order(**{**fields, **changes}))

    purchase(admin, "admin")
    purchase(buyer, "valid")
    purchase(buyer, "refunded", status="refunded", total_price=7.99)
    purchase(buyer, "partial", status="partially_refunded", order_type="subscription",
             payment_review_state={"refunds": {
                 "first": {"amount": 100, "status": "succeeded"},
                 "second": {"amount": 20, "status": "succeeded"},
                 "future": {"amount": 40, "status": "pending"},
                 "declined": {"amount": 50, "status": "failed"},
             }})
    purchase(buyer, "print", order_type="print")
    purchase(buyer, "pending", status="pending_payment")
    purchase(buyer, "not-cash", payment_method="credits")
    purchase(buyer, "no-checkout", stripe_checkout_session_id=None)
    purchase(legacy, "dispute", status="disputed")
    purchase(legacy, "before", paid_at=now - timedelta(days=7))
    purchase(legacy, "unknown", status="partially_refunded")
    db.commit()
    data = growth_stats(db, 7, now)
    assert "checkout-" not in str(data) and "first" not in str(data)
    channels = {row["source"]: row for row in data["channels"]}
    assert set(channels) == {"reddit", "unattributed"}
    assert channels["reddit"]["orders"] == 3 and channels["reddit"]["payers"] == 1
    assert channels["reddit"]["gross_cents"] == 1809 and channels["reddit"]["refund_cents"] == 919
    assert channels["unattributed"]["paid_signups"] == 0
    assert data["totals"] == {
        "signups": 1, "paid_signups": 1, "generated": 0, "orders": 5, "payers": 2,
        "gross_cents": 2819, "refund_cents": 919, "disputed_orders": 1, "unknown_refund_orders": 1,
        "d1_eligible": 1, "d1_retained": 0, "d7_eligible": 0, "d7_retained": 0,
    }
