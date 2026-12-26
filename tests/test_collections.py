import pytest
from models import User, Collection, CollectionItem, UserLike, GenerationLog
from auth import get_current_user
import uuid
import models

@pytest.fixture(autouse=True)
def mock_auth(db):
    user = User(
        id="1",
        email="test_col@example.com",
        username="Col User",
        terms_agreed=True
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

def test_create_collection(client, db):
    response = client.post("/skin/api/collections", json={
        "name": "My New Collection",
        "is_public": True
    })
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "My New Collection"
    assert data["is_public"] is True

    col = db.query(Collection).filter(Collection.name == "My New Collection").first()
    assert col is not None

def test_get_collections(client, db):
    col_pub = Collection(user_id="1", name="Collection A", is_public=True)
    col_priv = Collection(user_id="1", name="Collection B", is_public=False)
    db.add_all([col_pub, col_priv])
    db.commit()

    # Test default (all)
    response = client.get("/skin/api/collections")
    assert response.status_code == 200
    data = response.json()
    assert len(data["items"]) >= 2

    # Test is_public=true
    response = client.get("/skin/api/collections", params={"is_public": True})
    assert response.status_code == 200
    data = response.json()
    assert all(c["is_public"] for c in data["items"])
    assert any(c["name"] == "Collection A" for c in data["items"])
    assert not any(c["name"] == "Collection B" for c in data["items"])

    # Test is_public=false
    response = client.get("/skin/api/collections", params={"is_public": False})
    assert response.status_code == 200
    data = response.json()
    assert all(not c["is_public"] for c in data["items"])
    assert any(c["name"] == "Collection B" for c in data["items"])
    assert not any(c["name"] == "Collection A" for c in data["items"])

def test_update_collection(client, db):
    col = Collection(user_id="1", name="Old Name", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    response = client.put(f"/skin/api/collections/{col.id}", json={
        "name": "New Name",
        "is_public": False
    })
    assert response.status_code == 200
    
    db.refresh(col)
    assert col.name == "New Name"
    assert col.is_public is True

def test_update_collection_ignores_visibility_changes(client, db):
    col = Collection(user_id="1", name="Private Collection", is_public=False)
    db.add(col)
    db.commit()
    db.refresh(col)

    response = client.put(f"/skin/api/collections/{col.id}", json={
        "name": "Try Public",
        "is_public": True,
    })

    assert response.status_code == 200
    db.refresh(col)
    assert col.is_public is False
    assert col.name == "Try Public"

def test_delete_collection(client, db):
    col = Collection(user_id="1", name="To Delete", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    response = client.delete(f"/skin/api/collections/{col.id}")
    assert response.status_code == 200

    deleted_col = db.query(Collection).filter(Collection.id == col.id).first()
    assert deleted_col is None

def test_get_collection_items_empty(client, db):
    col = Collection(user_id="1", name="Collection Items", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    response = client.get(f"/skin/api/collections/items?collection_id={col.id}&user_id=1")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 0
    assert len(data["items"]) == 0

def test_add_collection_item(client, db):
    col = Collection(user_id="1", name="Add Item Collection", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    log = GenerationLog(user_id="1", mode="human_upload", is_public=True, status="success", result="generations/owned.png")
    db.add(log)
    db.commit()
    payload = {
        "log_id": log.id,
        "collection_id": col.id,
        "name": "Item 1",
        "type": "image",
        "data": {"url": "http://example.com/1.png"}
    }
    response = client.post("/skin/api/collections/items", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Item 1"

    # Verify in DB
    item = db.query(CollectionItem).filter(CollectionItem.collection_id == col.id).first()
    assert item is not None

def test_delete_collection_item(client, db):
    col = Collection(user_id="1", name="Del Item Collection", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    item = CollectionItem(
        collection_id=col.id,
        type="image",
        data={"url": "http://example.com/2.png"}
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    response = client.delete(f"/skin/api/collections/items/{item.id}")
    assert response.status_code == 200
    
    deleted = db.query(CollectionItem).filter(CollectionItem.id == item.id).first()
    assert deleted is None

def test_move_collection_item(client, db):
    col1 = Collection(user_id="1", name="Collection 1", is_public=True)
    col2 = Collection(user_id="1", name="Collection 2", is_public=True)
    db.add_all([col1, col2])
    db.commit()
    db.refresh(col1)
    db.refresh(col2)

    log = GenerationLog(user_id="1", mode="human_upload", is_public=True, status="success")
    db.add(log)
    db.flush()
    item = CollectionItem(
        collection_id=col1.id,
        type="image",
        log_id=log.id,
        data={"url": "http://example.com/3.png"}
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    payload = {"target_collection_id": col2.id}
    response = client.post(f"/skin/api/collections/items/{item.id}/move", json=payload)
    assert response.status_code == 200
    
    db.refresh(item)
    assert item.collection_id == col2.id

def test_get_log_collections(client, db):
    col = Collection(user_id="1", name="Log Collection", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    log_id = models.generate_base58_id()
    item = CollectionItem(
        collection_id=col.id,
        type="image",
        log_id=log_id,
        data={}
    )
    db.add(item)
    db.commit()

    response = client.get(f"/skin/api/logs/{log_id}/collections")
    assert response.status_code == 200
    data = response.json()
    assert col.id in data

def test_update_log_collections(client, db):
    col1 = Collection(user_id="1", name="Log Collection 1", is_public=True)
    col2 = Collection(user_id="1", name="Log Collection 2", is_public=True)
    db.add_all([col1, col2])
    db.commit()
    db.refresh(col1)
    db.refresh(col2)

    log = GenerationLog(
        id=models.generate_base58_id(),
        user_id="1",
        mode="edit",
        is_public=True,
        status="success",
    )
    db.add(log)
    db.commit()

    # Initial addition
    item = CollectionItem(collection_id=col1.id, type="image", log_id=log.id)
    db.add(item)
    db.commit()

    # Update to col2
    payload = [col2.id]
    response = client.post(f"/skin/api/logs/{log.id}/collections", json=payload)
    assert response.status_code == 200
    
    # Verify in DB
    items = db.query(CollectionItem).filter(CollectionItem.log_id == log.id).all()
    assert len(items) == 1
    assert items[0].collection_id == col2.id

def test_get_log_public_collections(client, db):
    col = Collection(user_id="1", name="Public Collection", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    log_id = models.generate_base58_id()
    db.add(GenerationLog(id=log_id, user_id="1", mode="human_upload", is_public=True, status="success"))
    item = CollectionItem(collection_id=col.id, type="image", log_id=log_id)
    db.add(item)
    db.commit()

    response = client.get(f"/skin/api/logs/{log_id}/public_collections")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] >= 1

def test_get_user_public_collections(client, db):
    col = Collection(user_id="1", name="User Public Collection", is_public=True)
    db.add(col)
    db.commit()

    response = client.get("/skin/api/users/1/collections")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] >= 1

@pytest.mark.parametrize("is_pro", [False, True])
@pytest.mark.parametrize("source_rights", ["original", "external"])
def test_upload_item_virtual(client, db, is_pro, source_rights):
    if is_pro:
        from datetime import datetime, timedelta, timezone
        current_user = db.query(User).filter(User.id == "1").one()
        current_user.pro_level = "pro-plus"
        current_user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
        db.commit()
    from unittest.mock import patch
    with patch("s3_utils.s3_client") as mock_s3:
        from PIL import Image
        import io
        img = Image.new('RGB', (64, 64))
        img_io = io.BytesIO()
        img.save(img_io, format='PNG')
        img_bytes = img_io.getvalue()

        files = {"file": ("test.png", img_bytes, "image/png")}
        upload_data = {"name": "Upload Test", "license_consent": "true"}
        upload_data["source_rights"] = source_rights
        response = client.post("/skin/api/collections/creations_public/upload", files=files, data=upload_data)
        
        assert response.status_code == 200
        data = response.json()
        assert data["collection_id"] == "creations_public"
        assert data["name"] == "Upload Test"
        log = db.query(GenerationLog).filter(GenerationLog.id == data["log_id"]).one()
        assert log.license == ("original-work" if source_rights == "original" else "source-license")
        assert log.public_license == "cc-by-nc-4.0"


@pytest.mark.parametrize("source_rights", ["original", "external"])
def test_pro_private_upload_preserves_source_rights(client, db, source_rights):
    from datetime import datetime, timedelta, timezone
    from io import BytesIO
    from unittest.mock import patch
    from PIL import Image

    current_user = db.query(User).filter(User.id == "1").one()
    current_user.pro_level = "pro-plus"
    current_user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    db.commit()

    image_buffer = BytesIO()
    Image.new("RGB", (64, 64)).save(image_buffer, format="PNG")
    files = {"file": ("pro-upload.png", image_buffer.getvalue(), "image/png")}
    data = {
        "license_consent": "true",
        "source_rights": source_rights,
    }

    with patch("s3_utils.s3_client"):
        response = client.post(
            "/skin/api/collections/creations_private/upload",
            files=files,
            data=data,
        )

    assert response.status_code == 200
    log = db.query(GenerationLog).filter(
        GenerationLog.id == response.json()["log_id"]
    ).one()
    assert log.license == ("original-work" if source_rights == "original" else "source-license")
    assert log.public_license is None
    assert log.is_public is False


@pytest.mark.parametrize("is_pro", [False, True])
@pytest.mark.parametrize("mode", ["human_upload", "human_edit"])
def test_public_upload_cannot_select_commercial_license(client, db, is_pro, mode):
    if is_pro:
        from datetime import datetime, timedelta, timezone
        current_user = db.query(User).filter(User.id == "1").one()
        current_user.pro_level = "pro-plus"
        current_user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
        db.commit()
    from io import BytesIO
    from unittest.mock import patch
    from PIL import Image

    image_buffer = BytesIO()
    Image.new("RGB", (64, 64)).save(image_buffer, format="PNG")
    files = {"file": ("free-upload.png", image_buffer.getvalue(), "image/png")}

    with patch("s3_utils.s3_client") as mock_s3:
        response = client.post(
            "/skin/api/collections/creations_public/upload",
            files=files,
            data={
                "mode": mode,
                "license_consent": "true",
                "requested_license": "entropydrop-commercial-1.0",
            },
        )

    assert response.status_code == 400
    assert "uploads do not grant a commercial license" in response.json()["detail"]
    mock_s3.put_object.assert_not_called()


def test_free_user_cannot_save_private_skin(client):
    from unittest.mock import patch

    files = {"file": ("private.png", b"not-read-for-free-user", "image/png")}
    with patch("s3_utils.s3_client") as mock_s3:
        response = client.post(
            "/skin/api/collections/creations_private/upload",
            files=files,
            data={
                "license_consent": "true",
                "requested_license": "cc-by-nc-4.0",
            },
        )

    assert response.status_code == 403
    assert "Free users have no private quota" in response.json()["detail"]
    mock_s3.put_object.assert_not_called()


def test_pro_edit_cannot_upgrade_cc_parent_to_commercial(client, db):
    from datetime import datetime, timedelta, timezone
    from io import BytesIO
    from unittest.mock import patch
    from PIL import Image

    current_user = db.query(User).filter(User.id == "1").one()
    current_user.pro_level = "pro-plus"
    current_user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    parent_log = GenerationLog(
        id="ccparentlog1234",
        user_id=current_user.id,
        mode="human_upload",
        is_public=True,
        status="success",
        license="cc-by-nc-4.0",
        public_license="cc-by-nc-4.0",
    )
    db.add(parent_log)
    db.commit()

    image_buffer = BytesIO()
    Image.new("RGB", (64, 64)).save(image_buffer, format="PNG")
    files = {"file": ("edit.png", image_buffer.getvalue(), "image/png")}

    with patch("s3_utils.s3_client") as mock_s3:
        response = client.post(
            "/skin/api/collections/creations_public/upload",
            files=files,
            data={
                "mode": "human_edit",
                "parent": parent_log.id,
                "public_license_consent": "true",
                "requested_license": "entropydrop-commercial-1.0",
            },
        )

    assert response.status_code == 400
    assert "uploads do not grant a commercial license" in response.json()["detail"]
    mock_s3.put_object.assert_not_called()

def test_upload_item_requires_cc_license_consent(client, db):
    from unittest.mock import patch
    with patch("s3_utils.s3_client"):
        from PIL import Image
        import io
        img = Image.new('RGB', (64, 64))
        img_io = io.BytesIO()
        img.save(img_io, format='PNG')

        files = {"file": ("test.png", img_io.getvalue(), "image/png")}
        response = client.post("/skin/api/collections/creations_public/upload", files=files)

        assert response.status_code == 400
        assert "CC BY-NC 4.0" in response.json()["detail"]

def test_upload_item_custom_fail(client, db):
    col = Collection(user_id="1", name="Custom Collection", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    files = {"file": ("test.png", b"fake_data", "image/png")}
    response = client.post(f"/skin/api/collections/{col.id}/upload", files=files, data={"name": "Upload Fail Test"})
    assert response.status_code == 400
    assert "Custom collections do not support manual uploads" in response.json()["detail"]

def test_upload_item_invalid_mode(client, db):
    from unittest.mock import patch
    with patch("s3_utils.s3_client") as mock_s3:
        mock_s3.put_object.return_value = {}
        
        files = {"file": ("test.png", b"fake_data", "image/png")}
        # Invalid mode
        response = client.post("/skin/api/collections/creations_public/upload", files=files, data={"mode": "invalid_mode"})
        
        assert response.status_code == 400
        assert "Invalid mode" in response.json()["detail"]

def test_delete_collection_not_found(client, db):
    response = client.delete("/skin/api/collections/invalid_id")
    assert response.status_code == 404
    assert "Collection not found" in response.json()["detail"]

def test_add_private_item_to_public_collection(client, db):
    # Public Collection
    col = Collection(user_id="1", name="Public Collection", is_public=True)
    db.add(col)
    db.commit()
    db.refresh(col)

    # Private Log
    log = GenerationLog(
        id=models.generate_base58_id(),
        user_id="1",
        mode="edit",
        is_public=False, status="success"
    )
    db.add(log)
    db.commit()

    payload = {
        "collection_id": col.id,
        "name": "Item Private",
        "type": "image",
        "log_id": log.id,
        "data": {}
    }
    response = client.post("/skin/api/collections/items", json=payload)
    assert response.status_code == 400
    assert "Private images cannot be added to public collections" in response.json()["detail"]

def test_upload_private_model_as_public_fail(client, db):
    from unittest.mock import patch
    # Private Parent Log
    parent_log = GenerationLog(
        id=models.generate_base58_id(),
        user_id="1",
        mode="edit",
        is_public=False,
        status="success"
    )
    db.add(parent_log)
    db.commit()

    with patch("s3_utils.s3_client") as mock_s3:
        mock_s3.put_object.return_value = {}
        
        files = {"file": ("test.png", b"fake_data", "image/png")}
        response = client.post("/skin/api/collections/creations_public/upload", files=files, data={"parent": parent_log.id, "mode": "human_upload", "license_consent": "true"})
        
        assert response.status_code == 400
        assert "Private models cannot be saved as public" in response.json()["detail"]

def test_add_other_user_private_item_fail(client, db):
    # User B (Another User)
    user_b = User(
        id="2",
        email="user_b@example.com",
        username="User B",
        terms_agreed=True
    )
    db.add(user_b)
    db.commit()
    
    # User B's Private Log
    log = GenerationLog(
        id=models.generate_base58_id(),
        user_id="2",  # Belongs to User B
        mode="edit",
        is_public=False
    )
    db.add(log)
    
    # User A's Private Collection (User A is current_user "1" from mock_auth)
    col = Collection(user_id="1", name="User A Private Collection", is_public=False)
    db.add(col)
    db.commit()
    db.refresh(col)

    # User A tries to add User B's private log to User A's private collection
    payload = {
        "collection_id": col.id,
        "name": "Steal Item",
        "type": "image",
        "log_id": log.id,
        "data": {}
    }
    response = client.post("/skin/api/collections/items", json=payload)
    assert response.status_code == 403  # Should be forbidden
    
    # Also test update_log_collections
    payload2 = [col.id]
    response2 = client.post(f"/skin/api/logs/{log.id}/collections", json=payload2)
    assert response2.status_code == 403

def test_upload_item_too_large(client, db):
    files = {"file": ("test.png", b"A" * (513 * 1024), "image/png")}
    response = client.post("/skin/api/collections/creations_public/upload", files=files, data={"license_consent": "true"})
    assert response.status_code == 413
    assert "Request entity too large" in response.json()["detail"]

def test_upload_item_invalid_dimensions(client, db):
    from PIL import Image
    import io
    img = Image.new('RGB', (32, 32))
    img_io = io.BytesIO()
    img.save(img_io, format='PNG')
    img_bytes = img_io.getvalue()

    files = {"file": ("test.png", img_bytes, "image/png")}
    response = client.post("/skin/api/collections/creations_public/upload", files=files, data={"license_consent": "true"})
    assert response.status_code == 400
    assert "Invalid dimensions" in response.json()["detail"]


@pytest.mark.parametrize("skin_public,source_public,target_public,expected", [
    (True, False, False, 200), (True, False, True, 200),
    (True, True, False, 200), (True, True, True, 200),
    (False, False, False, 200), (False, False, True, 400),
])
def test_move_uses_skin_visibility_not_folder_visibility(client, db, skin_public, source_public, target_public, expected):
    db.add(User(id="2", email="public-creator@example.com", username="Public Creator", terms_agreed=True))
    source = Collection(user_id="1", name="Source", is_public=source_public)
    target = Collection(user_id="1", name="Target", is_public=target_public)
    log = GenerationLog(user_id="2" if skin_public else "1", mode="human_upload", status="success",
                        is_public=skin_public, public_license="cc-by-nc-4.0" if skin_public else None)
    db.add_all([source, target, log])
    db.flush()
    item = CollectionItem(collection_id=source.id, type="image", log_id=log.id,
                          data={"is_public": not skin_public})
    db.add(item)
    db.commit()
    before = client.get("/skin/api/collections/items", params={"collection_id": source.id, "user_id": "1"})
    assert before.status_code == 200
    assert before.json()["items"][0]["data"]["is_public"] is skin_public
    response = client.post(f"/skin/api/collections/items/{item.id}/move", json={"target_collection_id": target.id})
    assert response.status_code == expected
    db.refresh(item)
    db.refresh(log)
    assert item.collection_id == (target.id if expected == 200 else source.id)
    assert log.is_public is skin_public
    assert log.public_license == ("cc-by-nc-4.0" if skin_public else None)
    if expected == 200:
        after = client.get("/skin/api/collections/items", params={"collection_id": target.id, "user_id": "1"})
        assert after.json()["items"][0]["data"]["is_public"] is skin_public


@pytest.mark.parametrize("kind", ["missing", "deleted", "other_private"])
def test_move_rejects_unavailable_skin_even_when_item_claims_public(client, db, kind):
    db.add(User(id="2", email="other-private@example.com", username="Other", terms_agreed=True))
    source = Collection(user_id="1", name="Source", is_public=False)
    target = Collection(user_id="1", name="Target", is_public=True)
    db.add_all([source, target])
    db.flush()
    log = None
    if kind != "missing":
        log = GenerationLog(user_id="2" if kind == "other_private" else "1", mode="human_upload",
                            status="success", is_public=False, is_deleted=kind == "deleted")
        db.add(log)
        db.flush()
    item = CollectionItem(collection_id=source.id, type="image", log_id=log.id if log else None,
                          data={"is_public": True})
    db.add(item)
    db.commit()
    response = client.post(f"/skin/api/collections/items/{item.id}/move", json={"target_collection_id": target.id})
    assert response.status_code == 403
    db.refresh(item)
    assert item.collection_id == source.id


@pytest.mark.parametrize("collection_id,expected", [
    ("liked", {True, False}), ("creations_public", {True}), ("creations_private", {False}),
])
def test_virtual_collection_items_expose_skin_visibility(client, db, collection_id, expected):
    for is_public in (True, False):
        log = GenerationLog(user_id="1", mode="human_upload", status="success", is_public=is_public)
        db.add(log)
        db.flush()
        db.add(UserLike(user_id="1", log_id=log.id))
    db.commit()
    response = client.get("/skin/api/collections/items", params={"collection_id": collection_id, "user_id": "1"})
    assert response.status_code == 200
    assert {item["data"]["is_public"] for item in response.json()["items"]} == expected


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "truncated"])
def test_collection_requires_decodable_png(client, monkeypatch, fmt):
    from io import BytesIO
    from unittest.mock import Mock
    from PIL import Image
    data = BytesIO()
    Image.new("RGBA" if fmt == "PNG" else "RGB", (64, 64)).save(data, format="JPEG" if fmt == "JPEG" else "PNG")
    payload = data.getvalue()
    if fmt == "truncated":
        payload = payload[:len(payload) // 2]
    storage = Mock()
    monkeypatch.setattr("s3_utils.s3_client", storage)
    response = client.post(
        "/skin/api/collections/creations_public/upload",
        data={"name": "Test", "license_consent": "true", "source_rights": "original"},
        files={"file": ("skin.png", payload, "application/octet-stream")},
    )
    if fmt == "PNG":
        assert response.status_code == 200, response.text
        assert storage.put_object.call_args.kwargs["ContentType"] == "image/png"
    else:
        assert response.status_code == 400
        storage.put_object.assert_not_called()
