from pathlib import Path
import importlib.util
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

import models
from config import settings
from figure_discounts import discount_amount, money
from test_order import mock_auth, quantity_order

pytestmark = pytest.mark.usefixtures("mock_auth")


def create_print_order(client, base_payload, **overrides):
    response = client.post("/api/orders", json={**base_payload, **overrides})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def promotion(db):
    value = models.FigureDiscount(id=1, discount_bps=5000, version=1)
    db.add(value)
    db.commit()
    return value


def test_admin_discount_configuration_auth_validation_and_conflicts(client, db, monkeypatch, promotion):
    endpoint = "/api/figure/models/discount"
    payload = {"discount_bps": 2500, "expected_version": 1}
    assert client.get(endpoint).status_code == 403
    assert client.patch(endpoint, json=payload).status_code == 403
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "test_order@example.com")
    assert client.get(endpoint).json() == {"discount_bps": 5000, "version": 1}
    for invalid in [-1, 10000, 12.5, True, "5000"]:
        assert client.patch(endpoint, json={**payload, "discount_bps": invalid}).status_code == 422
    saved = client.patch(endpoint, json=payload)
    assert saved.status_code == 200 and saved.json() == {"discount_bps": 2500, "version": 2}
    assert client.patch(endpoint, json=payload).status_code == 409
    assert client.patch(endpoint, json={"discount_bps": 0, "expected_version": 2}).json() == {"discount_bps": 0, "version": 3}


def test_public_catalog_discounts_print_only(client, db, promotion, quantity_order):
    db.add(models.ModelSalesLimit(model_type="pro-test", order_type="subscription", price=100, stock=10))
    db.commit()
    result = client.get("/api/orders/model-stock").json()
    kit = next(row for row in result if row["model_type"] == "Cute DIY Kit")
    assert kit["price"] == 30 and kit["discounted_price"] == 15 and kit["global_discount_bps"] == 5000
    subscription = next(row for row in result if row["model_type"] == "pro-test")
    assert subscription["price"] == subscription["discounted_price"] == 100 and subscription["global_discount_bps"] == 0


def test_order_applies_global_discount_and_keeps_shipping_unreduced(client, db, promotion, quantity_order):
    order = create_print_order(
        client,
        quantity_order,
        quantity=2,
        global_discount_version=1,
        global_discount_bps=0,
        discount_amount=0,
        total_price=1,
    )
    assert order["price"] == 60
    assert order["global_discount_amount"] == 30
    assert order["discount_amount"] == 30
    assert order["shipping_fee"] == 10
    assert order["total_price"] == 40


def test_snapshot_survives_admin_changes_merges_removal_and_stripe_checkout(client, db, promotion, quantity_order, monkeypatch):
    monkeypatch.setattr("routers.order.s3_client.delete_object", Mock())
    order = create_print_order(client, quantity_order, quantity=2, global_discount_version=1)
    merged = create_print_order(client, quantity_order, global_discount_version=1)
    assert merged["id"] == order["id"] and merged["total_price"] == 55
    promotion.discount_bps = 2000
    promotion.version = 2
    db.commit()
    assert client.post("/api/orders", json={**quantity_order, "global_discount_version": 1}).status_code == 409
    fresh = create_print_order(client, quantity_order, global_discount_version=2)
    assert fresh["id"] != order["id"] and fresh["total_price"] == 34
    assert client.delete(f"/api/orders/items/{merged['items'][0]['id']}").status_code == 200
    reduced = client.get(f"/api/orders/{order['id']}").json()
    assert reduced["price"] == 60 and reduced["global_discount_amount"] == 30
    assert reduced["total_price"] == 40
    checkout = Mock(return_value={"id": "cs_test_global_disc", "status": "open", "url": "https://checkout.stripe.com/c/pay/cs_test_global_disc"})
    monkeypatch.setattr("routers.order.create_stripe_checkout_session_api", checkout)
    assert client.post(f"/api/orders/{order['id']}/create-checkout-session").status_code == 200
    line_items = checkout.call_args.kwargs["line_items"]
    assert sum(li["price_data"]["unit_amount"] for li in line_items) == 4000
    assert client.delete(f"/api/orders/items/{reduced['items'][0]['id']}").status_code == 409


def test_global_discount_session_is_immutable_and_does_not_merge(client, db, promotion, quantity_order, monkeypatch):
    order = create_print_order(client, quantity_order)
    checkout = Mock(return_value={"id": "cs_test_locked", "status": "open", "url": "https://checkout.stripe.com/c/pay/cs_test_locked"})
    monkeypatch.setattr("routers.order.create_stripe_checkout_session_api", checkout)
    assert client.post(f"/api/orders/{order['id']}/create-checkout-session").status_code == 200
    line_items = checkout.call_args.kwargs["line_items"]
    assert sum(li["price_data"]["unit_amount"] for li in line_items) == 2500
    assert client.delete(f"/api/orders/items/{order['items'][0]['id']}").status_code == 409
    fresh = create_print_order(client, quantity_order)
    assert fresh["id"] != order["id"]


def test_cent_rounding_and_zero_discount():
    assert float(discount_amount(30.01, 5000)) == 15.01
    assert float(money(30.01) - discount_amount(30.01, 5000)) == 15.00
    assert float(discount_amount(100, 0)) == 0.0


def test_migration_enables_half_off_only_for_new_orders(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/b8e17d930a42_add_global_figure_discount.py"
    spec = importlib.util.spec_from_file_location("figure_discount_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE orders (id VARCHAR(16), total_price FLOAT)"))
        connection.execute(sa.text("INSERT INTO orders VALUES ('existing', 40)"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        assert tuple(connection.execute(sa.text("SELECT total_price, global_discount_bps, global_discount_version FROM orders")).one()) == (40, 0, 0)
        assert tuple(connection.execute(sa.text("SELECT discount_bps, version FROM figure_discounts")).one()) == (5000, 1)
        migration.downgrade()
        assert "global_discount_bps" not in {column["name"] for column in sa.inspect(connection).get_columns("orders")}
    engine.dispose()
