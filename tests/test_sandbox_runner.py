"""Check the smoke test's safety gates and assertions without requiring credentials."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import sessionmaker
import stripe

import backend_utils
from config import settings
import database
import models
import payment_utils
from scripts import stripe_sandbox as runner
from stripe_fixtures import paid_intent


@pytest.mark.parametrize("key", ["sk_live_fake", "rk_live_fake", "sk_test_", "not-a-key"])
def test_sandbox_never_accepts_non_test_credentials(monkeypatch, key):
    monkeypatch.setenv("STRIPE_TEST_SECRET_KEY", key)
    with pytest.raises(runner.CheckFailed, match="sandbox key"):
        runner.test_key()


def test_sandbox_preserves_checkout_request_and_limits_transport():
    request = Mock(return_value=Mock(status_code=200))
    guarded = runner.sandbox_transport(request, "sk_test_fixture")
    args = dict(method="post", url="https://api.stripe.com/v1/checkout/sessions",
                headers={"Authorization": "Bearer sk_test_fixture"}, data=[("mode", "payment")])
    guarded(None, **args)
    request.assert_called_once_with(None, args["method"], args["url"], headers=args["headers"],
                                    data=[("mode", "payment")], allow_redirects=False)
    for change in [{"headers": {}}, {"headers": {"Authorization": "Bearer sk_live_fake"}},
                   {"url": "https://example.com/v1/checkout/sessions"}, {"url": "https://api.stripe.com/v1/refunds"}]:
        with pytest.raises(runner.CheckFailed, match="Unexpected network"):
            guarded(None, **(args | change))
    assert request.call_count == 1


@pytest.mark.parametrize("product,first", [("credits", "return"), ("pro", "webhook")])
@pytest.mark.parametrize("scenario", ["auto", "return", "worker"])
def test_sandbox_requires_both_real_entry_points_and_checks_grant_once(
    client, db, monkeypatch, product, first, scenario,
):
    # This fixture tests the runner only. It cannot satisfy the hosted sandbox gate.
    monkeypatch.setattr(runner, "report", Mock())
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "sandbox-runner-fixture")
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db.bind, autoflush=False))
    case = runner.Checkout(SimpleNamespace(product=product, method="wechat_pay", first=scenario), db, client)
    assert not backend_utils.is_figure_ordering_enabled()
    data = {"id": "sandbox_simulated", "object": "checkout.session", "livemode": False, "mode": "payment",
            "currency": "usd", "amount_total": case.amount, "payment_status": "unpaid", "status": "open",
            "url": "https://checkout.stripe.com/c/pay/fixture", "payment_method_types": ["card", "wechat_pay"]}

    def checkout(**params):
        data["metadata"] = params["metadata"]
        return data

    for module in ("payment_utils", "routers.credit", "routers.order"):
        monkeypatch.setattr(module + ".get_stripe_checkout_session_api", Mock(return_value=data))
    for module in ("payment_utils", "routers.credit"):
        monkeypatch.setattr(module + ".create_stripe_checkout_session_api", checkout)
    monkeypatch.setattr(payment_utils, "get_stripe_charge_items_api", Mock(return_value={"has_more": False, "data": []}))
    case.create("http://localhost:5173/return")
    data.update(status="complete", payment_status="paid", payment_intent=paid_intent("pi_sandbox", "py_sandbox", case.amount))
    data["payment_intent"]["latest_charge"]["payment_method_details"] = {"type": "wechat_pay"}

    def deliver(live=False, sid=case.sid, invalid=False):
        snapshot = dict(data, payment_intent="pi_sandbox", id=sid)
        body = json.dumps({"id": "evt_test", "livemode": live, "type": "checkout.session.completed",
                           "data": {"object": snapshot}})
        signature = stripe.WebhookSignature.generate_signature_header(body, settings.STRIPE_WEBHOOK_SECRET)
        return case.event(body.encode(), "bad" if invalid else signature)

    assert deliver(live=True) == deliver(sid="other") == 204
    assert deliver(invalid=True) == 400
    assert not db.query(models.Order).count()
    if first == "return":
        case.returned_to_app()
    elif scenario == "return":
        assert deliver() == 202
        assert not db.query(models.Order).count()
    else:
        assert deliver() == 200
    with pytest.raises(runner.CheckFailed, match="both required"):
        case.verify()
    if first == "return":
        assert deliver() == 200
    else:
        case.returned_to_app()
    case.verify()
    assert case.first == (first if scenario == "auto" else scenario)
    case.args.method = "card"
    with pytest.raises(runner.CheckFailed, match="Different payment method"):
        case.verify()
    case.close()
    assert db.query(models.Order).count() == db.query(models.CreditLog).count() == 1
