from datetime import datetime, timedelta, timezone

import pytest

from auth import get_current_admin, get_current_user
from main import app
from models import CreditLog, User
from stripe_fixtures import paid_intent

LOOKUP = "/api/monitor/users/lookup"
MEMBERSHIP = "/api/monitor/users/membership"


@pytest.fixture
def target(db):
    user = User(email="target@example.com", username="Target Player", credits=12)
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def admin():
    app.dependency_overrides[get_current_admin] = lambda: User(email="admin@example.com")


def test_monitor_account_tools_require_admin(client, target):
    expiry = datetime.now(timezone.utc) + timedelta(days=1)
    payload = {"email": target.email, "pro_level": "pro-plus", "expires_at": expiry.isoformat()}

    assert client.post(LOOKUP, json={"email": target.email}).status_code == 401
    assert client.post(MEMBERSHIP, json=payload).status_code == 401

    app.dependency_overrides[get_current_user] = lambda: target
    assert client.post(LOOKUP, json={"email": target.email}).status_code == 403
    assert client.post(MEMBERSHIP, json=payload).status_code == 403


def test_lookup_account_by_email(client, db, admin, target):
    response = client.post(LOOKUP, json={"email": " TARGET@example.com "})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "email": target.email,
        "username": "Target Player",
        "pro_level": "free",
        "is_pro": False,
        "pro_expires_at": None,
        "pro_credit_grants_remaining": 0,
        "credits": 12,
    }

    target.username = None
    db.commit()
    assert client.post(LOOKUP, json={"email": target.email}).json()["username"] is None
    assert client.post(LOOKUP, json={"email": "missing@example.com"}).status_code == 404

    db.add(User(email="TARGET@example.com"))
    db.commit()
    response = client.post(LOOKUP, json={"email": target.email})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "ambiguous_email"


def test_set_membership_level_extend_shorten_and_clear(client, db, admin, target):
    local_zone = timezone(timedelta(hours=8))
    expiry_plus = datetime.now(local_zone) + timedelta(days=60)

    # 1. Grant Pro-Plus with future expiry
    for _ in range(2):
        response = client.post(
            MEMBERSHIP,
            json={"email": "TARGET@example.com", "pro_level": "pro-plus", "expires_at": expiry_plus.isoformat()},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["email"] == target.email
        assert body["pro_level"] == "pro-plus"
        assert body["is_pro"] is True
        assert datetime.fromisoformat(body["pro_expires_at"].replace("Z", "+00:00")) == expiry_plus

    db.refresh(target)
    assert target.is_pro
    assert target.pro_level == "pro-plus"
    assert target.credits == 12
    assert db.query(CreditLog).filter_by(user_id=target.id).count() == 0

    # 2. Switch to Pro-Max and shorten expiry; clears pending grant if next_grant_at >= new expiry
    now = datetime.now(timezone.utc)
    target.pro_credit_grants_remaining = 3
    target.pro_credit_next_grant_at = now + timedelta(days=25)
    db.commit()

    shorter_expiry = now + timedelta(days=15)
    response = client.post(
        MEMBERSHIP,
        json={"email": target.email, "pro_level": "pro-max", "expires_at": shorter_expiry.isoformat()},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["pro_level"] == "pro-max"
    assert body["pro_credit_grants_remaining"] == 0
    db.refresh(target)
    assert target.pro_level == "pro-max"
    assert target.pro_expires_at.replace(tzinfo=timezone.utc) == shorter_expiry
    assert target.pro_credit_grants_remaining == 0
    assert target.pro_credit_next_grant_at is None

    # 3. Explicitly clear pending grants while keeping Pro active
    target.pro_credit_grants_remaining = 2
    target.pro_credit_next_grant_at = now + timedelta(days=5)
    db.commit()
    response = client.post(
        MEMBERSHIP,
        json={
            "email": target.email,
            "pro_level": "pro-plus",
            "expires_at": (now + timedelta(days=40)).isoformat(),
            "clear_pending_grants": True,
        },
    )
    assert response.status_code == 200
    db.refresh(target)
    assert target.pro_level == "pro-plus"
    assert target.pro_credit_grants_remaining == 0
    assert target.pro_credit_next_grant_at is None

    # 4. Reset to Free -> clears expiry and any remaining scheduled grants
    target.pro_credit_grants_remaining = 1
    target.pro_credit_next_grant_at = now + timedelta(days=10)
    db.commit()
    response = client.post(MEMBERSHIP, json={"email": target.email, "pro_level": "free"})
    assert response.status_code == 200
    body = response.json()
    assert body["pro_level"] == "free"
    assert body["is_pro"] is False
    assert body["pro_expires_at"] is None
    assert body["pro_credit_grants_remaining"] == 0
    db.refresh(target)
    assert not target.is_pro
    assert target.pro_level == "free"
    assert target.pro_expires_at is None
    assert target.pro_credit_grants_remaining == 0
    assert target.pro_credit_next_grant_at is None


def test_set_membership_rejects_invalid_expiry_for_pro(client, db, admin, target):
    now = datetime.now(timezone.utc)
    future = now + timedelta(days=30)

    assert client.post(
        MEMBERSHIP,
        json={"email": target.email, "pro_level": "pro-plus", "expires_at": (now - timedelta(minutes=1)).isoformat()},
    ).status_code == 422
    assert client.post(
        MEMBERSHIP,
        json={"email": target.email, "pro_level": "pro-plus", "expires_at": future.replace(tzinfo=None).isoformat()},
    ).status_code == 422
    assert client.post(
        MEMBERSHIP,
        json={"email": target.email, "pro_level": "pro-max"},
    ).status_code == 422
    assert client.post(
        MEMBERSHIP,
        json={"email": "missing@example.com", "pro_level": "pro-plus", "expires_at": future.isoformat()},
    ).status_code == 404


def test_paid_pro_plus_extension_stacks_beyond_admin_expiry(client, db, admin, target, monkeypatch):
    app.dependency_overrides[get_current_user] = lambda: target
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(days=90)
    response = client.post(
        MEMBERSHIP,
        json={"email": target.email, "pro_level": "pro-plus", "expires_at": expiry.isoformat()},
    )
    assert response.status_code == 200

    now_ts = int(now.timestamp())
    monkeypatch.setattr("routers.order.get_stripe_checkout_session_api", lambda *_a, **_kw: {
        "id": "cs_gift_ext",
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "currency": "usd",
        "amount_total": 800,
        "created": now_ts,
        "customer": "cus_gift",
        "metadata": {
            "kind": "pro_pass",
            "user_id": target.id,
            "tier": "pro_plus",
            "pro_level": "pro-plus",
            "duration_days": "31",
            "cycles": "1",
            "amount_cents": "800",
        },
        "payment_intent": paid_intent("pi_gift_ext", "ch_gift_ext", 800, created=now_ts),
    })
    response = client.post("/api/orders/subscription/activate", json={"session_id": "cs_gift_ext"})
    assert response.status_code == 200
    db.refresh(target)
    assert target.pro_expires_at.replace(tzinfo=timezone.utc) == expiry + timedelta(days=31)
    assert target.pro_credit_grants_remaining == 1
    assert target.pro_credit_next_grant_at.replace(tzinfo=timezone.utc) == expiry
