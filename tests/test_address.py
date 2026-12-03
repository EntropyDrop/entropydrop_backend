import pytest
from models import User, ShippingAddress
from auth import get_current_user

@pytest.fixture(autouse=True)
def mock_auth(db):
    user = User(
        id="1",
        email="test_addr@example.com",
        username="Addr User"
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    from main import app
    def mock_get_current_user():
        return user
    app.dependency_overrides[get_current_user] = mock_get_current_user
    yield
    app.dependency_overrides.clear()

def test_get_addresses_empty(client):
    response = client.get("/skin/api/addresses")
    assert response.status_code == 200
    assert response.json() == []

def test_create_address(client, db):
    payload = {
        "recipient_name": "Test Recipient",
        "country": "US",
        "phone": "+1 4085550100",
        "zip_code": "95131",
        "state": "CA",
        "city": "San Jose",
        "detail_address": "100 Market St",
        "is_default": True
    }
    response = client.post("/skin/api/addresses", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["country"] == "US"
    assert data["state"] == "CA"
    assert data["phone"] == "+1 4085550100"
    assert data["is_default"] is True

    # Non-US destinations are rejected under US-only DDP launch rules
    non_us_payload = {**payload, "country": "CN", "state": "Beijing", "city": "Beijing", "zip_code": "100000"}
    assert client.post("/skin/api/addresses", json=non_us_payload).status_code == 422

    # Verify in DB
    addr = db.query(ShippingAddress).filter(ShippingAddress.user_id == "1").first()
    assert addr is not None
    assert addr.city == "San Jose"

def test_create_address_limit(client, db):
    # Add 10 addresses first
    for i in range(10):
        addr = ShippingAddress(
            recipient_name="Test Recipient",
            user_id="1",
            country="US",
            phone=f"+1 408555010{i}",
            zip_code="95131",
            state="CA",
            city="San Jose",
            detail_address=f"10{i} Market St"
        )
        db.add(addr)
    db.commit()

    # Try creating the 11th
    payload = {
        "recipient_name": "Test Recipient",
        "country": "US",
        "phone": "+1 4085550199",
        "zip_code": "95131",
        "state": "CA",
        "city": "San Jose",
        "detail_address": "111 Market St"
    }
    response = client.post("/skin/api/addresses", json=payload)
    assert response.status_code == 400
    assert "Maximum of 10 shipping addresses can be stored" in response.json()["detail"]

def test_update_address(client, db):
    addr = ShippingAddress(
        recipient_name="Test Recipient",
        user_id="1",
        country="US",
        phone="+1 4085550100",
        zip_code="95131",
        state="CA",
        city="San Jose",
        detail_address="Old Street"
    )
    db.add(addr)
    db.commit()
    db.refresh(addr)

    payload = {
        "detail_address": "New Street",
        "is_default": True
    }
    response = client.put(f"/skin/api/addresses/{addr.id}", json=payload)
    assert response.status_code == 200
    
    db.refresh(addr)
    assert addr.detail_address == "New Street"
    assert addr.is_default is True

def test_delete_address(client, db):
    addr = ShippingAddress(
        recipient_name="Test Recipient",
        user_id="1",
        country="US",
        phone="+1 4085550100",
        zip_code="95131",
        state="CA",
        city="San Jose",
        detail_address="To Delete"
    )
    db.add(addr)
    db.commit()
    db.refresh(addr)

    response = client.delete(f"/skin/api/addresses/{addr.id}")
    assert response.status_code == 200
    
    deleted = db.query(ShippingAddress).filter(ShippingAddress.id == addr.id).first()
    assert deleted is None

def test_update_address_not_found(client):
    payload = {"detail_address": "New Street"}
    response = client.put("/skin/api/addresses/invalid_id", json=payload)
    assert response.status_code == 404

def test_delete_address_not_found(client):
    response = client.delete("/skin/api/addresses/invalid_id")
    assert response.status_code == 404
