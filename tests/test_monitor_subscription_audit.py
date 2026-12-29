import pytest
from datetime import datetime, timezone, timedelta
from main import app
from auth import get_current_admin
import models


@pytest.fixture
def admin_user(db):
    admin = models.User(
        id="ADMINUSER0000001",
        email="admin@entropydrop.com",
        username="admin",
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    return admin


def test_subscription_credit_audit_requires_admin(client):
    resp = client.get("/api/monitor/subscription-credit-audits")
    assert resp.status_code in (401, 403)


def test_subscription_credit_audit_success_and_anomalies(client, db, admin_user):
    app.dependency_overrides[get_current_admin] = lambda: admin_user
    try:
        now = datetime.now(timezone.utc)

        # 1. Normal Pro Plus user: paid order + 100 credit grant
        user_plus = models.User(
            id="USERPLUS00000001",
            email="plus_ok@example.com",
            username="plus_user",
            pro_level="pro-plus",
            credits=100,
        )
        # 2. Normal Pro Max user: paid order + 300 credit grant
        user_max = models.User(
            id="USERMAX000000001",
            email="max_ok@example.com",
            username="max_user",
            pro_level="pro-max",
            credits=300,
        )
        # 3. Anomaly user: paid order BUT NO credit grant
        user_missing = models.User(
            id="USERMISS00000001",
            email="missing@example.com",
            username="miss_user",
            pro_level="pro-plus",
            credits=0,
        )
        # 4. Mismatch user: paid for Pro Max (300 credits expected), but only received 100 credits
        user_mismatch = models.User(
            id="USERMISMATCH0001",
            email="mismatch@example.com",
            username="mismatch_user",
            pro_level="pro-max",
            credits=100,
        )
        db.add_all([user_plus, user_max, user_missing, user_mismatch])
        db.commit()

        # Orders
        order_plus = models.Order(
            id="ORDPLUS000000001",
            user_id=user_plus.id,
            order_type="subscription",
            status="paid",
            price=20.0,
            stripe_checkout_session_id="in_plus_01",
            paid_at=now - timedelta(days=2),
        )
        order_max = models.Order(
            id="ORDMAX0000000001",
            user_id=user_max.id,
            order_type="subscription",
            status="paid",
            price=50.0,
            stripe_checkout_session_id="in_max_01",
            paid_at=now - timedelta(days=1),
        )
        order_missing = models.Order(
            id="ORDMISS000000001",
            user_id=user_missing.id,
            order_type="subscription",
            status="paid",
            price=20.0,
            stripe_checkout_session_id="in_miss_01",
            paid_at=now - timedelta(hours=5),
        )
        order_mismatch = models.Order(
            id="ORDMISMATCH00001",
            user_id=user_mismatch.id,
            order_type="subscription",
            status="paid",
            price=50.0,
            stripe_checkout_session_id="in_mismatch_01",
            paid_at=now - timedelta(hours=2),
        )
        db.add_all([order_plus, order_max, order_missing, order_mismatch])
        db.flush()

        # Order items
        item_plus = models.OrderItem(order_id=order_plus.id, model_type="pro-plus", price=20.0)
        item_max = models.OrderItem(order_id=order_max.id, model_type="pro-max", price=50.0)
        item_missing = models.OrderItem(order_id=order_missing.id, model_type="pro-plus", price=20.0)
        item_mismatch = models.OrderItem(order_id=order_mismatch.id, model_type="pro-max", price=50.0)
        db.add_all([item_plus, item_max, item_missing, item_mismatch])

        # Credit logs
        log_plus = models.CreditLog(
            user_id=user_plus.id,
            amount=100,
            action="subscription_grant",
            source="Subscription Webhook Grant: SUB-PLUS-OK",
            idempotency_key=f"subscription:SUB-PLUS-OK:{(now - timedelta(days=2)).isoformat()}",
            created_at=now - timedelta(days=2),
        )
        log_max = models.CreditLog(
            user_id=user_max.id,
            amount=300,
            action="subscription_grant",
            source="Subscription Webhook Grant: SUB-MAX-OK",
            idempotency_key=f"subscription:SUB-MAX-OK:{(now - timedelta(days=1)).isoformat()}",
            created_at=now - timedelta(days=1),
        )
        log_mismatch = models.CreditLog(
            user_id=user_mismatch.id,
            amount=100,  # Should have been 300
            action="subscription_grant",
            source="Subscription Webhook Grant: SUB-MISMATCH",
            idempotency_key=f"subscription:SUB-MISMATCH:{(now - timedelta(hours=2)).isoformat()}",
            created_at=now - timedelta(hours=2),
        )
        db.add_all([log_plus, log_max, log_mismatch])
        db.commit()

        # 1. Query all audits on standard route
        resp = client.get("/api/monitor/subscription-credit-audits")
        assert resp.status_code == 200
        data = resp.json()

        # Check summary
        summary = data["summary"]
        assert summary["total_orders"] == 4
        assert summary["success_count"] == 2
        assert summary["anomaly_count"] == 2
        assert summary["total_credits_granted"] == 500  # 100 + 300 + 100
        assert summary["total_revenue"] == 140.0

        # Check items
        items = data["items"]
        assert len(items) == 4

        item_by_id = {item["order_id"]: item for item in items}
        assert item_by_id["ORDPLUS000000001"]["grant_status"] == "success"
        assert item_by_id["ORDPLUS000000001"]["expected_credits"] == 100
        assert item_by_id["ORDPLUS000000001"]["granted_credits"] == 100

        assert item_by_id["ORDMAX0000000001"]["grant_status"] == "success"
        assert item_by_id["ORDMAX0000000001"]["expected_credits"] == 300
        assert item_by_id["ORDMAX0000000001"]["granted_credits"] == 300

        assert item_by_id["ORDMISS000000001"]["grant_status"] == "missing"
        assert item_by_id["ORDMISS000000001"]["expected_credits"] == 100
        assert item_by_id["ORDMISS000000001"]["granted_credits"] == 0

        assert item_by_id["ORDMISMATCH00001"]["grant_status"] == "mismatch"
        assert item_by_id["ORDMISMATCH00001"]["expected_credits"] == 300
        assert item_by_id["ORDMISMATCH00001"]["granted_credits"] == 100

        # 2. Dual route verification: /skin/api/monitor/subscription-credit-audits
        legacy_resp = client.get("/skin/api/monitor/subscription-credit-audits")
        assert legacy_resp.status_code == 200
        assert legacy_resp.json()["summary"] == summary

        # 3. Filter by anomaly
        anomaly_resp = client.get("/api/monitor/subscription-credit-audits?status_filter=anomaly")
        assert anomaly_resp.status_code == 200
        anomaly_data = anomaly_resp.json()
        assert anomaly_data["total_count"] == 2
        anomaly_order_ids = [it["order_id"] for it in anomaly_data["items"]]
        assert "ORDMISS000000001" in anomaly_order_ids
        assert "ORDMISMATCH00001" in anomaly_order_ids

        # 4. Filter by success
        success_resp = client.get("/api/monitor/subscription-credit-audits?status_filter=success")
        assert success_resp.status_code == 200
        success_data = success_resp.json()
        assert success_data["total_count"] == 2
        success_order_ids = [it["order_id"] for it in success_data["items"]]
        assert "ORDPLUS000000001" in success_order_ids
        assert "ORDMAX0000000001" in success_order_ids

        # 5. Search by keyword
        search_resp = client.get("/api/monitor/subscription-credit-audits?search=missing@example.com")
        assert search_resp.status_code == 200
        search_data = search_resp.json()
        assert search_data["total_count"] == 1
        assert search_data["items"][0]["order_id"] == "ORDMISS000000001"

    finally:
        if get_current_admin in app.dependency_overrides:
            del app.dependency_overrides[get_current_admin]


def test_compensate_subscription_credits(client, db, admin_user):
    app.dependency_overrides[get_current_admin] = lambda: admin_user
    try:
        now = datetime.now(timezone.utc)
        user = models.User(
            id="COMPUSER00000001",
            email="compensate_me@example.com",
            username="comp_user",
            pro_level="pro-plus",
            credits=10,
        )
        db.add(user)
        db.commit()

        order = models.Order(
            id="ORDCOMP000000001",
            user_id=user.id,
            order_type="subscription",
            status="paid",
            price=20.0,
            stripe_checkout_session_id="in_comp_01",
            paid_at=now,
        )
        db.add(order)
        db.flush()

        item = models.OrderItem(order_id=order.id, model_type="pro-plus", price=20.0)
        db.add(item)
        db.commit()

        # Initially, audit should report missing
        audit_before = client.get(f"/api/monitor/subscription-credit-audits?search={order.id}").json()
        assert audit_before["items"][0]["grant_status"] == "missing"

        # Compensate
        comp_resp = client.post(f"/api/monitor/subscription-credit-audits/{order.id}/compensate")
        assert comp_resp.status_code == 200
        comp_data = comp_resp.json()
        assert comp_data["status"] == "success"
        assert comp_data["compensated_credits"] == 100
        assert comp_data["new_user_credits"] == 110  # 10 + 100

        db.refresh(user)
        assert user.credits == 110

        # Verified credit log was recorded
        comp_log = db.query(models.CreditLog).filter(models.CreditLog.id == comp_data["credit_log_id"]).first()
        assert comp_log is not None
        assert comp_log.amount == 100
        assert comp_log.action == "subscription_grant"
        assert f"Order {order.id}" in comp_log.source

        # Cannot compensate again (already granted)
        double_comp_resp = client.post(f"/api/monitor/subscription-credit-audits/{order.id}/compensate")
        assert double_comp_resp.status_code == 400

        # After compensation, audit reports success
        audit_after = client.get(f"/api/monitor/subscription-credit-audits?search={order.id}").json()
        assert audit_after["items"][0]["grant_status"] == "success"
        assert audit_after["items"][0]["granted_credits"] == 100

    finally:
        if get_current_admin in app.dependency_overrides:
            del app.dependency_overrides[get_current_admin]


@pytest.mark.parametrize("model", ["pro-max-upgrade", "pro-max-1m", "pro-plus-1y"])
def test_no_guess_for_historical_pass_or_upgrade(client, db, admin_user, monkeypatch, model):
    monkeypatch.setitem(app.dependency_overrides, get_current_admin, lambda: admin_user)
    paid_at = datetime.now(timezone.utc)
    order = models.Order(id="historical", user_id=admin_user.id, order_type="subscription", status="paid",
                         paid_at=paid_at, price=20, total_price=20, stripe_checkout_session_id="cs_pass")
    db.add(order)
    db.add(models.OrderItem(order_id=order.id, model_type=model, price=20))
    for key in (f"subscription:cs_pass_extra:{paid_at.isoformat()}", f"pro_cycle:{admin_user.id}:{paid_at.isoformat()}",
                "compensation:historical2:1234"):
        db.add(models.CreditLog(user_id=admin_user.id, action="subscription_grant", amount=100, idempotency_key=key))
    db.commit()
    path = "/api/monitor/subscription-credit-audits"
    row, = client.get(path + "?status_filter=anomaly").json()["items"]
    assert row["grant_status"] == "manual_review" and row["expected_credits"] is None
    assert row["granted_credits"] == 0 and not row["can_compensate"]
    assert client.post(f"{path}/{order.id}/compensate").status_code == 400
    assert db.query(models.CreditLog).count() == 3


def test_identical_legacy_payment_times_remain_ambiguous_under_search(client, db, admin_user, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_admin, lambda: admin_user)
    now = datetime.now(timezone.utc)
    for i in range(2):
        order = models.Order(id=f"old{i}", user_id=admin_user.id, order_type="subscription", status="paid",
                             paid_at=now, price=20, total_price=20, stripe_checkout_session_id=f"in_legacy_{i}")
        db.add(order)
        db.add(models.OrderItem(order_id=order.id, model_type="pro-max", price=20))
    db.add(models.CreditLog(user_id=admin_user.id, action="subscription_grant", amount=100,
                            idempotency_key=f"subscription:SUB-OLD:{now.isoformat()}"))
    db.commit()
    path = "/api/monitor/subscription-credit-audits"
    row, = client.get(path + "?search=old1").json()["items"]
    assert row["grant_status"] == "manual_review" and not row["can_compensate"]
    assert client.post(f"{path}/old1/compensate").status_code == 400
    assert admin_user.credits == 0
