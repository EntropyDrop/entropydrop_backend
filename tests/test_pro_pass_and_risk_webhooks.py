"""Tests for 1m/3m/1y (31/93/372d) manual Pro passes, prorated upgrade, rolling credit grants, risk webhooks, and migration."""
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import Mock

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

import auth
import backend_utils
from main import app
import models
import payment_utils
from routers import order as order_router, webhooks
import subscription_billing


@pytest.fixture
def pro_user(db, monkeypatch):
    user = models.User(id="PROPASSUSER00001", email="buyer@example.test", username="Buyer", credits=10)
    admin = models.User(id="ADMINALERT000001", email="admin@entropydrop.com", username="Admin", credits=0)
    db.add_all([user, admin])
    db.commit()
    app.dependency_overrides[auth.get_current_user] = lambda: user
    monkeypatch.setattr(order_router.backend_utils, "is_payment_enabled", lambda: True)
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", "whsec_risk_test")
    monkeypatch.setattr("routers.webhooks.settings.ADMIN_EMAILS", "admin@entropydrop.com")
    monkeypatch.setattr(payment_utils, "verify_stripe_webhook_signature", lambda *args: True)
    yield user, admin
    app.dependency_overrides.pop(auth.get_current_user, None)


def _paid_pro_pass_session(
    session_id: str,
    *,
    user_id: str,
    tier: str = "pro_plus",
    duration_days: int = 31,
    pi_id: str = "pi_pass_1",
    charge_id: str = "ch_pass_1",
    paid_at: datetime | None = None,
):
    plan = subscription_billing.PRO_PASS_CATALOG[(tier, duration_days)]
    paid_ts = int((paid_at or datetime.now(timezone.utc)).timestamp())
    return {
        "id": session_id,
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "currency": "usd",
        "amount_total": plan["amount_cents"],
        "created": paid_ts,
        "customer": "cus_pro_buyer",
        "metadata": {
            "kind": "pro_pass",
            "user_id": user_id,
            "tier": tier,
            "pro_level": plan["pro_level"],
            "duration_days": str(plan["duration_days"]),
            "cycles": str(plan["cycles"]),
            "amount_cents": str(plan["amount_cents"]),
        },
        "payment_intent": {
            "id": pi_id,
            "created": paid_ts,
            "latest_charge": {"id": charge_id},
        },
    }


def _paid_upgrade_session(
    session_id: str,
    *,
    user_id: str,
    amount_cents: int,
    upgrade_credits: int,
    remaining_days: int,
    pi_id: str = "pi_upg_1",
    charge_id: str = "ch_upg_1",
):
    now_ts = int(datetime.now(timezone.utc).timestamp())
    return {
        "id": session_id,
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "currency": "usd",
        "amount_total": amount_cents,
        "created": now_ts,
        "customer": "cus_pro_buyer",
        "metadata": {
            "kind": "pro_upgrade",
            "user_id": user_id,
            "from_level": "pro-plus",
            "to_level": "pro-max",
            "amount_cents": str(amount_cents),
            "upgrade_credits": str(upgrade_credits),
            "remaining_days": str(remaining_days),
        },
        "payment_intent": {
            "id": pi_id,
            "created": now_ts,
            "latest_charge": {"id": charge_id},
        },
    }


def _buy_pass(db, user, name, days=93, tier="pro_plus"):
    payment = _paid_pro_pass_session(
        f"cs_{name}", user_id=user.id, tier=tier, duration_days=days,
        pi_id=f"pi_{name}", charge_id=f"ch_{name}",
    )
    subscription_billing.fulfill_stripe_pro_session(db, payment)
    return db.query(models.Order).filter_by(stripe_checkout_session_id=f"cs_{name}").one()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("outcome", ["refund", "lost"])
def test_delayed_reversal_keeps_extension_dates_and_credit_grants(db, pro_user, monkeypatch, legacy, outcome):
    user, _ = pro_user
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", Mock())
    first = _buy_pass(db, user, "first")
    extension = _buy_pass(db, user, "extension")
    expiry = user.pro_expires_at
    balance = user.credits
    assert user.pro_credit_grants_remaining == 5
    surviving = user.pro_credit_schedule[2:]
    if legacy:
        user.pro_credit_schedule = None
        db.commit()
    for _ in range(2):
        if outcome == "refund":
            webhooks._handle_charge_refunded(db, {"id": first.stripe_charge_id, "refunded": True})
        else:
            webhooks._handle_dispute_event(db, "charge.dispute.closed", {
                "id": "dp_lost", "charge": first.stripe_charge_id, "status": "lost",
            })
        assert user.pro_credit_schedule == surviving
        assert user.pro_credit_grants_remaining == 3
        assert user.pro_expires_at == expiry and user.credits == balance
        assert all(grant["order_id"] == extension.id for grant in surviving)
    first_due = datetime.fromisoformat(surviving[0]["at"])
    assert subscription_billing.award_due_pro_cycle_credits(db, user, now=first_due - timedelta(seconds=1)) == 0
    assert subscription_billing.award_due_pro_cycle_credits(db, user, now=first_due) == 100
    assert subscription_billing.award_due_pro_cycle_credits(db, user, now=first_due) == 0
    assert user.credits == balance + 100
    assert user.pro_credit_schedule == surviving[1:]


def test_refunded_extension_leaves_a_gap_and_does_not_advance_later_credits(db, pro_user, monkeypatch):
    user, _ = pro_user
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", Mock())
    base = _buy_pass(db, user, "base")
    middle = _buy_pass(db, user, "middle", days=31)
    last = _buy_pass(db, user, "last", days=31)
    before = user.pro_credit_schedule
    webhooks._handle_charge_refunded(db, {"id": middle.stripe_charge_id, "refunded": True})
    assert [g["order_id"] for g in user.pro_credit_schedule] == [base.id, base.id, last.id]
    assert user.pro_credit_schedule[-1]["at"] == before[-1]["at"]
    due = datetime.fromisoformat(before[-2]["at"])
    assert subscription_billing.award_due_pro_cycle_credits(db, user, now=due) == 200
    assert user.pro_credit_schedule == [before[-1]]
    assert subscription_billing.award_due_pro_cycle_credits(db, user, now=due + timedelta(days=31)) == 100


def test_refunded_upgrade_restores_plus_amount_without_removing_new_max_pass(db, pro_user, monkeypatch):
    user, _ = pro_user
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", Mock())
    _buy_pass(db, user, "base")
    quote = subscription_billing.compute_pro_upgrade_quote(user)
    upgrade = _paid_upgrade_session(
        "cs_upgrade", user_id=user.id, amount_cents=quote["amount_cents"],
        upgrade_credits=quote["immediate_bonus_credits"], remaining_days=quote["remaining_days"],
    )
    subscription_billing.fulfill_stripe_pro_session(db, upgrade)
    _buy_pass(db, user, "max", days=372, tier="pro_max")
    expiry = user.pro_expires_at
    webhooks._handle_charge_refunded(db, {"id": "ch_upg_1", "refunded": True})
    assert user.pro_credit_grants_remaining == 14 and user.pro_expires_at == expiry
    due = datetime.fromisoformat(user.pro_credit_schedule[-1]["at"])
    assert subscription_billing.award_due_pro_cycle_credits(db, user, now=due) == 100 + 100 + 12 * 300
    assert user.pro_credit_schedule is None


def test_old_refund_replay_after_new_max_annual_purchase(db, pro_user, monkeypatch):
    user, _ = pro_user
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", Mock())
    first = _buy_pass(db, user, "month", days=31)
    reversal = {"id": first.stripe_charge_id, "refunded": True}
    webhooks._handle_charge_refunded(db, reversal)
    _buy_pass(db, user, "annual", days=372, tier="pro_max")
    schedule, expires = user.pro_credit_schedule, user.pro_expires_at
    webhooks._handle_charge_refunded(db, reversal)
    assert len(schedule) == 11 and user.pro_credit_schedule == schedule
    assert user.pro_expires_at == expires


def test_unknown_historical_grant_ownership_is_retained_for_review(db, pro_user, monkeypatch):
    user, _ = pro_user
    monkeypatch.setattr(subscription_billing.generation_priority, "sync_after_payment", Mock())
    first = _buy_pass(db, user, "older")
    second = _buy_pass(db, user, "newer")
    user.pro_credit_schedule = None
    first.pro_grant_snapshot = second.pro_grant_snapshot = None
    db.commit()
    next_grant = user.pro_credit_next_grant_at
    webhooks._handle_charge_refunded(db, {"id": first.stripe_charge_id, "refunded": True})
    assert user.pro_credit_grants_remaining == 5
    assert user.pro_credit_next_grant_at == next_grant
    assert all(g["order_id"] is None for g in user.pro_credit_schedule)
    assert first.payment_review_state["pro_schedule_review"] is True


def test_pro_pass_catalog_and_cancel_endpoint_removed(client):
    res = client.get("/api/orders/pro/plans")
    assert res.status_code == 200
    plans = {(p["tier"], p["duration_days"]): p["amount_cents"] for p in res.json()}
    assert plans == {
        ("pro_plus", 31): 800,
        ("pro_plus", 93): 2100,
        ("pro_plus", 372): 7600,
        ("pro_max", 31): 2000,
        ("pro_max", 93): 5400,
        ("pro_max", 372): 19200,
    }
    for plan in res.json():
        credits = {"pro_plus": 100, "pro_max": 300}[plan["tier"]]
        assert plan["bonus_credits_per_cycle"] == credits
        assert plan["total_bonus_credits"] == credits * (plan["duration_days"] // 31)
    # Auto-renewal cancel endpoint is completely removed
    assert client.post("/api/users/me/cancel_subscription").status_code == 404


def test_pro_pass_90d_checkout_uses_one_time_payment_and_billing_address(client, db, pro_user, monkeypatch):
    captured = {}

    def fake_post(url, headers=None, data=None, timeout=None):
        captured["form"] = dict(data)
        resp = Mock()
        resp.raise_for_status = Mock()
        resp.json = Mock(return_value={"id": "cs_pass_90", "url": "https://checkout.stripe.com/c/pay/cs_pass_90"})
        return resp

    monkeypatch.setattr(payment_utils.settings, "STRIPE_SECRET_KEY", "sk_test_fake")
    monkeypatch.setattr(payment_utils.settings, "STRIPE_REQUIRE_TOS_CONSENT", True)
    monkeypatch.setattr(payment_utils.requests, "post", fake_post)

    res = client.post(
        "/api/orders/subscription/create",
        json={"tier": "pro_plus", "duration_days": 93, "return_url": "https://entropydrop.com/pro"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["session_id"] == "cs_pass_90"
    assert body["duration_days"] == 93
    assert body["cycles"] == 3
    assert captured["form"]["mode"] == "payment"
    assert captured["form"]["billing_address_collection"] == "required"
    assert captured["form"]["consent_collection[terms_of_service]"] == "required"
    assert captured["form"]["line_items[0][price_data][unit_amount]"] == "2100"
    assert captured["form"]["metadata[cycles]"] == "3"
    assert captured["form"]["payment_intent_data[statement_descriptor_suffix]"] == "PRO"


def test_90d_staggered_rolling_grants_and_prorated_upgrade_to_pro_max(client, db, pro_user, monkeypatch):
    user, _ = pro_user
    base_time = datetime.now(timezone.utc)
    s_90d = _paid_pro_pass_session(
        "cs_plus_90d",
        user_id=user.id,
        tier="pro_plus",
        duration_days=93,
        paid_at=base_time,
    )
    monkeypatch.setattr(order_router, "get_stripe_checkout_session_api", lambda sid, **kw: {"cs_plus_90d": s_90d}[sid])

    # 1. Activate 3-month (93-day) Pro-Plus -> Cycle 1 (+100) immediate, 2 cycles scheduled at +31d anchor
    r1 = client.post("/api/orders/subscription/activate", json={"session_id": "cs_plus_90d"})
    assert r1.status_code == 200
    db.refresh(user)
    assert user.pro_level == "pro-plus"
    assert user.credits == 10 + 100  # Existing balance plus first Pro grant
    assert user.pro_credit_grants_remaining == 2
    assert user.pro_credit_next_grant_at is not None
    orig_exp = subscription_billing.utc(user.pro_expires_at)

    # 2. Direct Pro-Max purchase is blocked while >= $2 prorated upgrade applies (anti-arbitrage)
    r_direct = client.post(
        "/api/orders/subscription/create",
        json={"tier": "pro_max", "duration_days": 31, "action": "purchase"},
    )
    assert r_direct.status_code == 409

    # 3. Get prorated upgrade quote for ~93 remaining days -> exact $33.00 (54 - 21) & +200 immediate delta
    quote_res = client.get("/api/orders/pro/upgrade-quote")
    assert quote_res.status_code == 200
    quote = quote_res.json()
    assert quote["eligible"] is True
    assert 3200 <= quote["amount_cents"] <= 3400
    assert quote["immediate_bonus_credits"] == 200
    assert quote["future_cycles"] == 2
    halfway = subscription_billing.utc(user.pro_credit_next_grant_at) - timedelta(days=15, hours=12)
    assert subscription_billing.compute_pro_upgrade_quote(user, now=halfway)["immediate_bonus_credits"] == 100

    # 4. Fulfill prorated upgrade -> expiration unchanged, immediately Pro-Max, +delta credits granted
    upg_session = _paid_upgrade_session(
        "cs_upg_max",
        user_id=user.id,
        amount_cents=quote["amount_cents"],
        upgrade_credits=quote["immediate_bonus_credits"],
        remaining_days=quote["remaining_days"],
    )
    monkeypatch.setattr(order_router, "get_stripe_checkout_session_api", lambda sid, **kw: upg_session)
    r_upg = client.post("/api/orders/subscription/activate", json={"session_id": "cs_upg_max"})
    assert r_upg.status_code == 200
    db.refresh(user)
    assert user.pro_level == "pro-max"
    assert subscription_billing.utc(user.pro_expires_at) == orig_exp
    assert user.credits == 10 + 100 + quote["immediate_bonus_credits"]
    assert user.pro_credit_grants_remaining == 2

    # 5. Downgrading back to Pro-Plus is blocked (409)
    r_down = client.post(
        "/api/orders/subscription/create",
        json={"tier": "pro_plus", "duration_days": 31, "action": "purchase"},
    )
    assert r_down.status_code == 409

    # 6. Simulate personal 31-day cycle anchor arriving -> Cycle 2 grants +300 (Pro-Max rate!), 1 cycle left
    credits_before_cycle2 = user.credits
    granted_c2 = subscription_billing.award_due_pro_cycle_credits(
        db,
        user,
        now=subscription_billing.utc(user.pro_credit_next_grant_at) + timedelta(seconds=5),
    )
    db.commit()
    db.refresh(user)
    assert granted_c2 == 300
    assert user.credits == credits_before_cycle2 + 300
    assert user.pro_credit_grants_remaining == 1

    # 7. Simulate Cycle 3 anchor arriving -> grants +300, schedule cleared
    granted_c3 = subscription_billing.award_due_pro_cycle_credits(
        db,
        user,
        now=subscription_billing.utc(user.pro_credit_next_grant_at) + timedelta(seconds=5),
    )
    db.commit()
    db.refresh(user)
    assert granted_c3 == 300
    assert user.credits == credits_before_cycle2 + 600
    assert user.pro_credit_grants_remaining == 0
    assert user.pro_credit_next_grant_at is None


def test_short_remaining_pro_plus_falls_back_to_new_pro_max_pass(client, db, pro_user, monkeypatch):
    user, _ = pro_user
    user.pro_level = "pro-plus"
    user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=3)
    db.commit()

    quote = client.get("/api/orders/pro/upgrade-quote").json()
    assert quote["eligible"] is False
    assert quote["fallback_to_new_pass"] is True

    # Direct purchase of 1-month (31d) Pro-Max is allowed and upgrades remaining 3 days for free + stacks 31 days
    s_max = _paid_pro_pass_session("cs_max_fallback", user_id=user.id, tier="pro_max", duration_days=31)
    monkeypatch.setattr(order_router, "get_stripe_checkout_session_api", lambda sid, **kw: s_max)
    res = client.post("/api/orders/subscription/activate", json={"session_id": "cs_max_fallback"})
    assert res.status_code == 200
    db.refresh(user)
    assert user.pro_level == "pro-max"
    assert user.credits == 10 + 300  # Existing balance plus first Pro grant
    remaining = subscription_billing.utc(user.pro_expires_at) - datetime.now(timezone.utc)
    assert timedelta(days=33, hours=20) <= remaining <= timedelta(days=34, hours=1)


@pytest.mark.parametrize("level,credits", [("pro-plus", 100), ("pro-max", 300)])
def test_active_pro_login_processes_due_grant_without_free_reward(client, db, pro_user, level, credits):
    user, _ = pro_user
    now = datetime.now(timezone.utc)
    user.pro_level = level
    user.pro_expires_at = now + timedelta(days=30)
    user.pro_credit_next_grant_at = now - timedelta(days=1)
    user.pro_credit_grants_remaining = 1
    prior_reward = models.CreditLog(
        user_id=user.id, action="monthly_login", amount=10, created_at=now - timedelta(days=32),
    )
    db.add(prior_reward)
    db.commit()

    backend_utils.award_daily_login_credits(db, user)
    backend_utils.award_daily_login_credits(db, user)
    me = client.get("/api/users/me").json()
    assert me["credits"] == 10 + credits
    assert me["pro_credit_grants_remaining"] == 0
    assert me["next_monthly_login_at"] is None
    assert me["next_monthly_login_days"] == 0
    logs = db.query(models.CreditLog).filter_by(user_id=user.id)
    assert logs.filter_by(action="subscription_grant").one().amount == credits
    assert logs.filter_by(action="monthly_login").one() == prior_reward

    # Expiry restarts the Free clock, even if the previous Free claim is old.
    assert user.last_login_date == now.date()
    user.pro_expires_at = now
    db.commit()
    backend_utils.award_daily_login_credits(db, user)
    backend_utils.award_daily_login_credits(db, user)
    me = client.get("/api/users/me").json()
    assert me["is_pro"] is False
    assert me["credits"] == 10 + credits
    assert me["next_monthly_login_days"] == 31
    assert datetime.fromisoformat(me["next_monthly_login_at"]) == now + timedelta(days=31)
    assert logs.filter_by(action="monthly_login").one() == prior_reward


def test_free_login_on_same_day_after_rolling_deadline(db, pro_user, monkeypatch):
    """An early visit cannot block the reward when 31 full days elapse later that day."""
    user, _ = pro_user
    noon = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)

    class Clock(datetime):
        when = noon - timedelta(minutes=1)

        @classmethod
        def now(cls, tz=None):
            return cls.when.astimezone(tz) if tz else cls.when.replace(tzinfo=None)

    monkeypatch.setattr(backend_utils, "datetime", Mock(datetime=Clock))
    db.add(models.CreditLog(
        user_id=user.id, action="monthly_login", amount=10, created_at=noon - timedelta(days=31),
    ))
    db.commit()
    assert backend_utils.get_next_monthly_login_info(db, user)[1] == 1
    backend_utils.award_daily_login_credits(db, user)
    assert user.last_login_date == noon.date() and user.credits == 10

    Clock.when = noon
    backend_utils.award_daily_login_credits(db, user, recheck_monthly=False)
    assert user.credits == 10
    backend_utils.award_daily_login_credits(db, user)
    backend_utils.award_daily_login_credits(db, user)
    assert user.credits == 20
    assert db.query(models.CreditLog).filter_by(user_id=user.id, action="monthly_login").count() == 2
    assert db.query(models.ForumNotification).filter_by(user_id=user.id, type="monthly_login").count() == 1


def test_rolling_31_day_monthly_login_countdown_in_profile(client, db, pro_user):
    user, _ = pro_user
    now = datetime.now(timezone.utc)
    # Claimed 12 days ago -> 19 days remaining (rolling 31-day cycle)
    db.add(
        models.CreditLog(
            user_id=user.id,
            amount=10,
            action="monthly_login",
            source="31-Day Login Reward",
            created_at=now - timedelta(days=12),
        )
    )
    user.last_login_date = now.date()
    db.commit()

    me = client.get("/api/users/me").json()
    assert me["next_monthly_login_days"] == 19
    assert me["next_monthly_login_at"] is not None

    # At 30 days elapsed -> still 1 day remaining (not yet eligible)
    db.query(models.CreditLog).filter_by(user_id=user.id, action="monthly_login").update(
        {models.CreditLog.created_at: now - timedelta(days=30)}
    )
    user.last_login_date = (now - timedelta(days=1)).date()
    db.commit()
    backend_utils.award_daily_login_credits(db, user)
    db.refresh(user)
    assert user.credits == 10
    assert db.query(models.CreditLog).filter_by(user_id=user.id, action="monthly_login").count() == 1

    # Once 31 days have elapsed, next login grants +10 credits
    db.query(models.CreditLog).filter_by(user_id=user.id, action="monthly_login").update(
        {models.CreditLog.created_at: now - timedelta(days=31, minutes=1)}
    )
    user.last_login_date = (now - timedelta(days=1)).date()
    db.commit()
    backend_utils.award_daily_login_credits(db, user)
    db.refresh(user)
    assert user.credits == 10 + 10  # starting 10 + rolling 10 (no daily login credit)
    assert db.query(models.CreditLog).filter_by(user_id=user.id, action="monthly_login").count() == 2
    assert db.query(models.CreditLog).filter_by(user_id=user.id, action="daily_login").count() == 0
    assert backend_utils.get_generation_credit_cost() == 3


def test_webhook_handles_dispute_and_refund_events_while_ignoring_radar_warnings(client, db, pro_user):
    user, _ = pro_user
    user.pro_level = "pro-plus"
    user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=85)
    user.pro_credit_grants_remaining = 2
    user.pro_credit_next_grant_at = datetime.now(timezone.utc) + timedelta(days=25)
    user.credits = 150

    pro_order = models.Order(
        id="ORDPRO0000000001",
        user_id=user.id,
        order_type="subscription",
        status="paid",
        price=21.0,
        shipping_fee=0.0,
        total_price=21.0,
        stripe_checkout_session_id="cs_pro_noop",
        stripe_payment_intent_id="pi_pro_noop",
        stripe_charge_id="ch_pro_noop",
    )
    print_order = models.Order(
        id="ORDPRINT00000001",
        user_id=user.id,
        order_type="print",
        status="paid",
        goods_status="preparing",
        figure_review_status="approved",
        price=15.0,
        shipping_fee=12.9,
        total_price=27.9,
        inventory_consumed=True,
        stripe_payment_intent_id="pi_print_noop",
        stripe_charge_id="ch_print_noop",
    )
    db.add_all([pro_order, print_order])
    db.commit()

    # Radar early fraud warning remains a no-op
    res_efw = client.post(
        "/api/webhooks/stripe",
        json={
            "id": "evt_efw_1",
            "type": "radar.early_fraud_warning.created",
            "data": {"object": {"id": "issfr_1", "payment_intent": "pi_print_noop", "charge": "ch_print_noop"}},
        },
    )
    assert res_efw.status_code == 200 and res_efw.json() == {"status": "success"}
    db.refresh(print_order)
    assert print_order.status == "paid" and print_order.goods_status == "preparing"

    # Open dispute marks order disputed without wiping remaining cycles yet; won dispute restores paid status
    res_dp_open = client.post(
        "/api/webhooks/stripe",
        json={
            "id": "evt_dp_1",
            "type": "charge.dispute.created",
            "data": {"object": {"id": "dp_1", "payment_intent": "pi_pro_noop", "charge": "ch_pro_noop", "status": "needs_response"}},
        },
    )
    assert res_dp_open.status_code == 200
    db.refresh(pro_order)
    db.refresh(user)
    assert pro_order.status == "disputed"
    assert user.pro_credit_grants_remaining == 2

    res_dp_won = client.post(
        "/api/webhooks/stripe",
        json={
            "id": "evt_dp_2",
            "type": "charge.dispute.closed",
            "data": {"object": {"id": "dp_1", "payment_intent": "pi_pro_noop", "charge": "ch_pro_noop", "status": "won"}},
        },
    )
    assert res_dp_won.status_code == 200
    db.refresh(pro_order)
    db.refresh(user)
    assert pro_order.status == "paid"
    assert user.pro_credit_grants_remaining == 2

    # Full refund marks Pro pass refunded and clears remaining scheduled credit cycles (no negative balance clawback)
    res_ref = client.post(
        "/api/webhooks/stripe",
        json={
            "id": "evt_ref_1",
            "type": "charge.refunded",
            "data": {"object": {"id": "ch_pro_noop", "payment_intent": "pi_pro_noop", "amount": 2100, "amount_refunded": 2100, "refunded": True}},
        },
    )
    assert res_ref.status_code == 200
    db.refresh(user)
    db.refresh(pro_order)
    db.refresh(print_order)
    assert user.pro_level == "pro-plus"
    assert user.credits == 150
    assert user.pro_credit_grants_remaining == 0
    assert user.pro_credit_next_grant_at is None
    assert pro_order.status == "refunded"
    assert print_order.status == "paid"
    assert print_order.goods_status == "preparing"
    assert db.query(models.CreditLog).filter_by(user_id=user.id).count() == 0


def test_alembic_migration_9b4e1f7c2a80_drops_auto_sub_and_adds_rolling_credit_columns(monkeypatch):
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/9b4e1f7c2a80_manual_pro_passes_and_rolling_credits.py"
    )
    spec = spec_from_file_location("manual_pro_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE users (
                id VARCHAR(16) PRIMARY KEY,
                email VARCHAR(100),
                credits INTEGER NOT NULL DEFAULT 0,
                stripe_customer_id VARCHAR(100),
                stripe_subscription_id VARCHAR(100),
                stripe_subscription_status VARCHAR(50),
                subscription_cancel_requested_at TIMESTAMP
            )
            """
        )
        conn.exec_driver_sql("CREATE UNIQUE INDEX ix_users_stripe_subscription_id ON users (stripe_subscription_id)")
        conn.exec_driver_sql("CREATE TABLE stripe_subscriptions (id VARCHAR(100) PRIMARY KEY, user_id VARCHAR(16))")
        conn.exec_driver_sql("INSERT INTO users (id, email, credits, stripe_customer_id) VALUES ('u1', 'a@b.c', 42, 'cus_1')")

        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()

        inspector = sa.inspect(conn)
        assert "stripe_subscriptions" not in set(inspector.get_table_names())
        cols = {c["name"] for c in inspector.get_columns("users")}
        assert {"pro_credit_next_grant_at", "pro_credit_grants_remaining", "stripe_customer_id"} <= cols
        assert cols.isdisjoint({"stripe_subscription_id", "stripe_subscription_status", "subscription_cancel_requested_at"})
        assert conn.exec_driver_sql("SELECT credits, pro_credit_grants_remaining FROM users WHERE id = 'u1'").one() == (42, 0)
    engine.dispose()


def test_pro_only_figure_credit_redemption_cancel_and_rejection_refund(client, db, pro_user, monkeypatch):
    import figure_orders
    from routers import figure_admin

    user, admin = pro_user
    kit = models.ModelSalesLimit(
        model_type="Cute DIY Kit",
        order_type="print",
        stock=10,
        price=15.0,
        kit_specifications={
            "product_name": "CUTE-10cm Articulated DIY Kit",
            "dimensions": "10 cm",
            "materials": [{"name": "White resin parts", "quantity": 1}],
            "assembly_note": "Test kit",
        },
    )
    skin_log = models.GenerationLog(
        id="FIGSKIN000000001",
        user_id=user.id,
        mode="edit",
        status="success",
        is_public=True,
        result="generations/fig.png",
        prompt="Hero",
    )
    address = models.ShippingAddress(
        recipient_name="Alex Buyer",
        user_id=user.id,
        country="US",
        phone="+14155550100",
        zip_code="94107",
        state="CA",
        city="San Francisco",
        detail_address="100 Main St",
        is_default=True,
    )
    db.add_all([kit, skin_log, address])
    db.commit()

    monkeypatch.setattr(order_router, "clone_skin_for_order", lambda *a, **kw: "orders/fig/skin.png")
    monkeypatch.setattr(order_router, "sticker_snapshot", lambda *a, **kw: None)

    base_payload = {
        "order_type": "print",
        "payment_method": "credits",
        "checkout_mode": "buy_now",
        "model_type": "Cute DIY Kit",
        "log_id": skin_log.id,
        "address_id": address.id,
        "quantity": 1,
    }

    # 1. New figure credit redemptions are disabled for both Free and active Pro users (400, zero credits deducted)
    user.credits = 500
    user.pro_level = "free"
    user.pro_expires_at = None
    db.commit()
    r_free = client.post("/api/orders", json=base_payload)
    assert r_free.status_code == 400
    db.refresh(user)
    assert user.credits == 500

    user.pro_level = "pro-plus"
    user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    user.credits = 650
    db.commit()
    r_pro_disabled = client.post("/api/orders", json=base_payload)
    assert r_pro_disabled.status_code == 400
    assert "eligible EntropyDrop digital features" in r_pro_disabled.json()["detail"]
    assert "cannot be redeemed for physical products" in r_pro_disabled.json()["detail"]
    db.refresh(user)
    assert user.credits == 650

    # 2. Legacy credits-redeemed orders already in DB still support cancellation & admin-rejection refund idempotently
    legacy_unpaid = models.Order(
        user_id=user.id,
        address_id=address.id,
        shipping_source="address_book",
        checkout_mode="buy_now",
        order_type="print",
        payment_method="credits",
        credits_charged=300,
        credits_refunded=False,
        status="pending_payment",
        price=0.0,
        shipping_fee=12.9,
        total_price=12.9,
        address_snapshot={"country": "US", "state": "CA", "city": "San Francisco", "detail_address": "100 Main St", "zip_code": "94107", "phone": "+14155550100", "recipient_name": "Alex Buyer"},
    )
    user.credits = 350
    db.add(legacy_unpaid)
    db.commit()

    assert client.put(f"/api/orders/{legacy_unpaid.id}/cancel").status_code == 200
    assert client.put(f"/api/orders/{legacy_unpaid.id}/cancel").status_code == 200
    db.refresh(user)
    assert user.credits == 650

    order2 = models.Order(
        user_id=user.id,
        address_id=address.id,
        shipping_source="address_book",
        checkout_mode="buy_now",
        order_type="print",
        payment_method="credits",
        credits_charged=300,
        credits_refunded=False,
        status="paid",
        paid_at=datetime.now(timezone.utc),
        figure_review_status="pending",
        goods_status="awaiting_review",
        inventory_consumed=True,
        stripe_payment_intent_id="pi_fig_ship_2",
        price=0.0,
        shipping_fee=12.9,
        total_price=12.9,
        address_snapshot={"country": "US", "state": "CA", "city": "San Francisco", "detail_address": "100 Main St", "zip_code": "94107", "phone": "+14155550100", "recipient_name": "Alex Buyer"},
    )
    user.credits = 350
    kit.stock = 9
    db.add(order2)
    db.flush()
    db.add(
        models.OrderItem(
            order_id=order2.id,
            model_type="Cute DIY Kit",
            price=0.0,
            skin_url="orders/fig/skin.png",
            refer_log_id=skin_log.id,
        )
    )
    db.commit()
    order2_id = order2.id

    monkeypatch.setattr(
        figure_orders,
        "get_stripe_payment_intent_api",
        lambda pi_id, **kw: {
            "id": pi_id,
            "status": "succeeded",
            "currency": "usd",
            "amount": 1290,
            "amount_received": 1290,
            "metadata": {"order_id": order2_id},
            "latest_charge": {"id": "ch_fig_ship_2", "refunds": {"data": []}},
        },
    )
    monkeypatch.setattr(
        figure_orders,
        "create_stripe_refund_api",
        lambda **kw: {
            "id": "re_fig_ship_2",
            "status": "succeeded",
            "currency": "usd",
            "amount": 1290,
            "payment_intent": "pi_fig_ship_2",
        },
    )
    app.dependency_overrides[auth.get_current_admin] = lambda: admin
    try:
        rej = client.post(
            f"/api/figure/orders/{order2_id}/review",
            json={"decision": "reject", "reason": "Test rejection"},
        )
        assert rej.status_code == 200
    finally:
        app.dependency_overrides.pop(auth.get_current_admin, None)

    db.refresh(user)
    db.refresh(order2)
    db.refresh(kit)
    assert order2.status == "refunded"
    assert order2.credits_refunded is True
    assert user.credits == 650
    assert kit.stock == 10


def test_alembic_migration_c7a2d9e41b05_adds_order_credit_cols_and_sets_kit_price_15(monkeypatch):
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/c7a2d9e41b05_figure_credit_redemption_and_price.py"
    )
    spec = spec_from_file_location("figure_credit_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE orders (id VARCHAR(16) PRIMARY KEY, price FLOAT)")
        conn.exec_driver_sql(
            "CREATE TABLE model_sales_limits (id INTEGER PRIMARY KEY, model_type VARCHAR(100), order_type VARCHAR(20), price FLOAT)"
        )
        conn.exec_driver_sql(
            "INSERT INTO model_sales_limits (id, model_type, order_type, price) VALUES (1, 'Cute DIY Kit', 'print', 30.0)"
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()

        inspector = sa.inspect(conn)
        cols = {c["name"] for c in inspector.get_columns("orders")}
        assert {"payment_method", "credits_charged", "credits_refunded"} <= cols
        assert (
            conn.exec_driver_sql(
                "SELECT price FROM model_sales_limits WHERE model_type = 'Cute DIY Kit'"
            ).scalar_one()
            == 15.0
        )
    engine.dispose()
