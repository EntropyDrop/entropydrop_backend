"""Real checkout and profile paths against a frozen membership clock and fake payments."""
import datetime as dt
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import auth
import backend_utils
import digital_checkout
import models
import payment_utils
from routers.monitor import _subscription_grant_audit
import subscription_billing as billing
from test_digital_checkout import paid_session
from test_pro_pass_and_risk_webhooks import _paid_pro_pass_session


START = datetime(2027, 1, 1, 10, tzinfo=timezone.utc)
CYCLE = timedelta(days=31)
SECOND = timedelta(seconds=1)


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        at = START

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz) if tz else cls.at.replace(tzinfo=None)

    # Freeze membership and ledger timestamps without affecting auth token validation.
    module = SimpleNamespace(**vars(dt))
    module.datetime = Clock
    monkeypatch.setattr(models, "datetime", module)
    monkeypatch.setattr(backend_utils, "datetime", module)
    monkeypatch.setattr(billing, "datetime", Clock)
    return Clock


@pytest.fixture
def user(client, db, clock, monkeypatch):
    account = models.User(id="pro-pricing", email="member@example.test", credits=0)
    db.add(account)
    db.commit()
    token = auth.create_access_token({"sub": account.id})
    client.headers["Authorization"] = f"Bearer {token}"
    monkeypatch.setattr(billing.generation_priority, "sync_after_payment", Mock())
    monkeypatch.setattr(payment_utils, "create_stripe_checkout_session_api",
                        Mock(return_value={"id": "cs_recovery", "url": "https://checkout.example.test"}))
    return account


@pytest.fixture
def buy(db, user, clock):
    def purchase(days, tier="pro_plus", ref="initial"):
        billing.fulfill_stripe_pro_session(db, _paid_pro_pass_session(
            f"cs_{ref}", user_id=user.id, tier=tier, duration_days=days,
            pi_id=f"pi_{ref}", charge_id=f"ch_{ref}", paid_at=clock.at,
        ))
        return db.query(models.Order).filter_by(stripe_checkout_session_id=f"cs_{ref}").one()
    return purchase


def upgrade(client):
    quote = client.get("/api/orders/pro/upgrade-quote").json()
    response = client.post("/api/orders/subscription/create", json={
        "tier": "pro_max", "action": "upgrade", "expected_amount_cents": quote["amount_cents"],
        "expected_credits": quote["immediate_bonus_credits"],
    })
    assert response.status_code == 200, response.text
    payload = payment_utils.create_stripe_checkout_session_api.call_args.kwargs
    assert payload["line_items"][0]["price_data"]["unit_amount"] == quote["amount_cents"]
    return quote, paid_session(payload["metadata"])


@pytest.mark.parametrize("term,remaining,cents,credits", [
    (31, 31, 1200, 200), (31, 15.5, 600, 100), (93, 93, 3300, 200),
    (93, 62, 2200, 200), (93, 31, 1100, 200), (372, 372, 11600, 200),
    (372, 186, 5800, 200), (372, 93, 2900, 200), (372, 31, 967, 200),
    (372, 15.5, 483, 100),
])
def test_original_price_through_last_cycle_and_checkout(db, client, user, clock, buy, term, remaining, cents, credits):
    buy(term)
    original_expiry = user.pro_expires_at
    clock.at += timedelta(days=term - remaining)
    quote, session = upgrade(client)
    assert quote["amount_cents"] == cents and quote["immediate_bonus_credits"] == credits
    assert billing.fulfill_stripe_pro_session(db, session)["credits_awarded"] == credits
    assert user.pro_level == "pro-max" and user.pro_expires_at == original_expiry
    assert db.query(models.Order).filter_by(stripe_checkout_session_id=session["id"]).one().price == cents / 100


@pytest.mark.parametrize("legacy", [False, True])
def test_prepaid_terms_keep_their_own_discounts(db, client, user, clock, buy, legacy):
    annual = buy(372)
    clock.at += timedelta(days=7)
    month = buy(31, ref="month")
    clock.at += timedelta(days=1)
    quarter = buy(93, ref="quarter")
    if legacy:
        for order in (annual, month, quarter):
            order.pro_grant_snapshot = {k: v for k, v in order.pro_grant_snapshot.items()
                                        if k in ("kind", "immediate_credits", "scheduled_cycles")}
        db.commit()
    else:
        assert month.pro_grant_snapshot["term_start"] == annual.pro_grant_snapshot["term_end"]
        assert quarter.pro_grant_snapshot["term_start"] == month.pro_grant_snapshot["term_end"]
        assert annual.pro_grant_snapshot["upgrade_spread_cents"] == 11600

    for days_elapsed, expected in [(279, 2900 + 1200 + 3300), (372, 1200 + 3300),
                                   (387.5, 600 + 3300), (403, 3300), (465, 1100)]:
        clock.at = START + timedelta(days=days_elapsed)
        assert client.get("/api/orders/pro/upgrade-quote").json()["amount_cents"] == expected


def test_equal_time_renewals_and_price_change_keep_original_spreads(client, clock, buy, monkeypatch):
    buy(31)
    buy(93, ref="quarter")
    buy(31, ref="month")
    monkeypatch.setitem(billing.PRO_PASS_CATALOG["pro_max", 93], "amount_cents", 6000)
    clock.at += timedelta(days=31 + 62)
    assert client.get("/api/orders/pro/upgrade-quote").json()["amount_cents"] == 1100 + 1200


def test_equal_time_legacy_extension_follows_initial_order(db, client, clock, buy):
    annual = buy(372)
    month = buy(31, ref="month")
    for order in (annual, month):
        order.pro_grant_snapshot = {"kind": order.pro_grant_snapshot["kind"]}
    db.commit()
    clock.at += timedelta(days=279)
    assert client.get("/api/orders/pro/upgrade-quote").json()["amount_cents"] == 2900 + 1200


def test_half_cent_rounding_before_minimum_and_normal_fallback(client, clock, buy):
    buy(31)
    # 5d 3h 41m 24s is exactly 199.5 cents at the monthly rate.
    clock.at = START + CYCLE - timedelta(seconds=445284)
    assert client.get("/api/orders/pro/upgrade-quote").json()["amount_cents"] == 200
    clock.at += timedelta(microseconds=1)
    assert client.get("/api/orders/pro/upgrade-quote").json()["fallback_to_new_pass"]


def test_low_annual_difference_extends_max_from_original_expiry(db, client, user, clock, buy):
    buy(372)
    clock.at += timedelta(days=366)
    response = client.post("/api/orders/subscription/create", json={
        "action": "purchase", "tier": "pro_max", "duration_days": 31,
        "expected_amount_cents": 2000, "expected_credits": 300,
    })
    assert response.status_code == 200
    session = paid_session(payment_utils.create_stripe_checkout_session_api.call_args.kwargs["metadata"])
    result = billing.fulfill_stripe_pro_session(db, session)
    assert result["credits_awarded"] == 300 and user.pro_level == "pro-max"
    assert billing.utc(user.pro_expires_at) == START + timedelta(days=403)


def test_old_remaining_time_quote_needs_reconfirmation(client, clock, buy):
    buy(372)
    clock.at += timedelta(days=279)
    response = client.post("/api/orders/subscription/create", json={
        "action": "upgrade", "tier": "pro_max", "expected_amount_cents": 3300, "expected_credits": 200,
    })
    assert response.status_code == 409
    assert response.json()["detail"]["amount_cents"] == 2900
    payment_utils.create_stripe_checkout_session_api.assert_not_called()


def test_minimum_uses_full_quote_including_prepaid_time(db, client, user, clock, buy):
    buy(372)
    clock.at += timedelta(days=366)
    # Six annual days are $1.87, six monthly days would have been $2.32.
    assert client.get("/api/orders/pro/upgrade-quote").json()["fallback_to_new_pass"]
    response = client.post("/api/orders/subscription/create", json={"action": "upgrade", "tier": "pro_max"})
    assert response.status_code == 409
    buy(31, ref="month")
    quote, _ = upgrade(client)
    assert quote["amount_cents"] == 187 + 1200
    assert quote["immediate_bonus_credits"] == 39 and quote["future_cycles"] == 1
    response = client.post("/api/orders/subscription/create", json={"action": "purchase", "tier": "pro_max"})
    assert response.status_code == 409


@pytest.mark.parametrize("already_granted", [False, True])
@pytest.mark.parametrize("elapsed", [1, 2])
def test_checkout_crossing_grants_only_tops_up_each_plus_cycle_once(
    client, db, user, clock, buy, already_granted, elapsed,
):
    buy(93)
    clock.at = START + CYCLE - SECOND
    quote, session = upgrade(client)
    assert quote["immediate_bonus_credits"] == 1 and quote["amount_cents"] == 2200
    clock.at = START + elapsed * CYCLE
    if already_granted:
        assert client.get("/api/users/me").json()["credits"] == 100 + elapsed * 100
    expected = 1 + elapsed * 200
    result = billing.fulfill_stripe_pro_session(db, session)
    assert result["credits_awarded"] == expected
    assert billing.fulfill_stripe_pro_session(db, session, is_webhook=True)["duplicate"]
    assert user.pro_level == "pro-max" and user.credits == 101 + elapsed * 300
    assert user.pro_credit_grants_remaining == 2 - elapsed
    order = db.query(models.Order).filter_by(stripe_checkout_session_id=session["id"]).one()
    item = db.query(models.OrderItem).filter_by(order_id=order.id).one()
    audit, _ = _subscription_grant_audit(order, item, db.query(models.CreditLog).all(), set())
    assert audit["grant_status"] == "success" and audit["expected_credits"] == expected
    clock.at = START + 3 * CYCLE - SECOND
    assert client.get("/api/users/me").json()["credits"] == 701


@pytest.mark.parametrize("conflict", ["missing", "wrong_amount", "later_date", "expired"])
def test_upgrade_rejects_non_payment_schedule_changes(db, client, user, clock, buy, conflict):
    buy(93)
    _, session = upgrade(client)
    clock.at = START + CYCLE
    if conflict == "expired":
        clock.at = START + 3 * CYCLE
    elif conflict == "missing":
        billing._save_cycles(user, user.pro_credit_schedule[1:])
    elif conflict == "wrong_amount":
        db.add(models.CreditLog(user_id=user.id, action="subscription_grant", amount=10,
                                idempotency_key=f"pro_cycle:{user.id}:{clock.at.isoformat()}"))
    else:
        user.pro_credit_next_grant_at += SECOND
    db.commit()
    with pytest.raises(digital_checkout.ReviewRecorded):
        billing.fulfill_stripe_pro_session(db, session)
    assert db.query(models.DigitalCheckout).one().last_error == "upgrade_quote_changed"
    assert user.pro_level == "pro-plus"
    assert db.query(models.Order).count() == 1


@pytest.mark.parametrize("tier,amount", [("pro_plus", 100), ("pro_max", 300)])
@pytest.mark.parametrize("initial_bonus", [False, True])
def test_free_countdown_begins_at_expiry_and_rechecks_same_day(
    client, user, db, clock, buy, tier, amount, initial_bonus,
):
    def profile():
        return client.get("/api/users/me").json()

    if initial_bonus:
        assert profile()["credits"] == 10
    buy(31, tier)
    balance = amount + (10 if initial_bonus else 0)
    expiry = START + CYCLE
    clock.at = expiry - SECOND
    assert profile()["is_pro"] and profile()["next_monthly_login_at"] is None
    for offset, days in [(timedelta(), 31), (SECOND, 31), (timedelta(days=9), 22), (CYCLE - SECOND, 1)]:
        clock.at = expiry + offset
        me = profile()
        assert not me["is_pro"] and me["credits"] == balance
        assert me["next_monthly_login_days"] == days
        assert datetime.fromisoformat(me["next_monthly_login_at"]) == expiry + CYCLE
    clock.at = expiry + CYCLE
    assert profile()["credits"] == profile()["credits"] == balance + 10
    assert profile()["next_monthly_login_days"] == 31
    clock.at += CYCLE - SECOND
    assert profile()["credits"] == balance + 10
    clock.at += SECOND
    assert profile()["credits"] == balance + 20
    assert db.query(models.CreditLog).filter_by(action="monthly_login").count() == 2 + initial_bonus


def test_delayed_return_does_not_stack_free_bonuses(client, clock, buy):
    buy(93)
    clock.at += timedelta(days=93 + 95)
    # Two earned paid grants are settled, the missed sign-in rewards do not accrue.
    me = client.get("/api/users/me").json()
    assert me["credits"] == 310 and not me["is_pro"]
    assert datetime.fromisoformat(me["next_monthly_login_at"]) == clock.at + CYCLE
    assert client.get("/api/users/me").json()["credits"] == 310


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("tier,amount", [("pro_plus", 100), ("pro_max", 300)])
def test_renewal_near_expiry_does_not_collect_a_free_bonus(
    client, db, user, clock, buy, offset, tier, amount,
):
    assert client.get("/api/users/me").json()["credits"] == 10
    buy(31, tier)
    clock.at = START + CYCLE + offset * SECOND
    checkout = client.post("/api/orders/subscription/create", json={
        "tier": tier, "action": "purchase", "duration_days": 31,
    })
    assert checkout.status_code == 200
    assert checkout.json()["credits"] == (0 if offset < 0 else amount)
    assert user.credits == 10 + amount
    session = paid_session(payment_utils.create_stripe_checkout_session_api.call_args.kwargs["metadata"])
    billing.fulfill_stripe_pro_session(db, session)
    clock.at = START + CYCLE + 2 * SECOND
    assert client.get("/api/users/me").json()["credits"] == 10 + 2 * amount
    assert db.query(models.CreditLog).filter_by(action="monthly_login").count() == 1
    expiry = START + 2 * CYCLE + max(offset, 0) * SECOND
    clock.at = expiry
    me = client.get("/api/users/me").json()
    assert not me["is_pro"] and me["credits"] == 10 + 2 * amount
    assert datetime.fromisoformat(me["next_monthly_login_at"]) == expiry + CYCLE
