"""Transaction, queue and cross-endpoint regressions for the checkout review."""
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException
from PIL import Image
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
import rq.job
import rq.registry
from rq.exceptions import NoSuchJobError
from sqlalchemy.orm import Session

import account_deletion
from conftest import TestingSessionLocal
import models
from pipeline_registry import SKING_DDJ_V131
from routers import figure_admin, forum, generate, order as orders
from test_billing_review_fixes import VALID_US_ADDRESS, billing_env
from test_core_review_fixes import ListFakeRedis


def _order_body(env):
    return dict(order_type="print", model_type=env["product"].model_type,
                log_id=env["log"].id, address_id=env["address"].id)


@pytest.mark.parametrize("committed", [False, True])
def test_checkout_binding_error_only_expires_an_unpublished_session(db, client, billing_env, monkeypatch, committed):
    monkeypatch.setattr(orders, "s3_client", Mock())
    cart_id = client.post("/api/orders", json=_order_body(billing_env)).json()["id"]
    original = db.commit

    def fail_binding():
        monkeypatch.setattr(db, "commit", original)
        if committed:
            original()
        raise RuntimeError("uncertain COMMIT result")

    def create(**kwargs):
        monkeypatch.setattr(db, "commit", fail_binding)
        return {"id": "cs_bind", "url": "https://checkout.stripe.com/c/pay/cs_bind"}

    monkeypatch.setattr(orders, "create_stripe_checkout_session_api", create)
    expire = Mock()
    monkeypatch.setattr(orders, "expire_stripe_checkout_session_api", expire)
    result = client.post(f"/api/orders/{cart_id}/create-checkout-session",
                         json={"return_url": "http://localhost:5173/skin/orders"})
    assert result.status_code == 500
    db.expire_all()
    order = db.get(models.Order, cart_id)
    assert order.checkout_attempt_id is None
    if committed:
        assert order.stripe_checkout_session_id == "cs_bind" and order.inventory_reserved
        assert billing_env["product"].stock == 4
        expire.assert_not_called()
    else:
        assert order.stripe_checkout_session_id is None and not order.inventory_reserved
        assert billing_env["product"].stock == 5
        expire.assert_called_once_with("cs_bind")


@pytest.mark.parametrize("late_error", [False, True])
def test_repriced_checkout_cannot_publish_a_link_or_release_newer_inventory(db, client, billing_env, monkeypatch, late_error):
    cart = models.Order(
        id="cart", user_id=billing_env["user"].id, status="pending_payment", order_type="print",
        price=30, total_price=30, address_snapshot=VALID_US_ADDRESS,
    )
    db.add(cart)
    db.flush()
    db.add(models.OrderItem(id="item", order_id=cart.id, model_type=billing_env["product"].model_type, price=30))
    db.commit()
    expire = Mock()
    monkeypatch.setattr(orders, "expire_stripe_checkout_session_api", expire)

    def reprice(**payload):
        assert payload["line_items"][0]["price_data"]["unit_amount"] == 3000
        with Session(db.get_bind()) as other:
            updates = figure_admin.CartPricesRequest(items=[dict(id="item", price=20, expected_price=30)])
            figure_admin.update_cart_prices("cart", updates, db=other)
            newer = other.get(models.Order, "cart")
            assert not newer.inventory_reserved and not newer.checkout_attempt_id
            orders.reserve_inventory(other, newer)
            newer.checkout_attempt_id = "newer"
            other.commit()
        if late_error:
            raise TimeoutError("lost response after a replacement checkout started")
        return {"id": "cs_old_amount", "url": "https://checkout.stripe.com/c/pay/cs_old_amount"}

    monkeypatch.setattr(orders, "create_stripe_checkout_session_api", reprice)
    result = client.post("/api/orders/cart/create-checkout-session",
                         json={"return_url": "http://localhost:5173/skin/orders"})
    assert result.status_code == (500 if late_error else 409)
    db.expire_all()
    assert cart.total_price == 20 and cart.stripe_checkout_session_id is None
    assert cart.checkout_attempt_id == "newer" and cart.inventory_reserved
    assert billing_env["product"].stock == 4
    if not late_error:
        expire.assert_called_once_with("cs_old_amount")


def test_cart_cancelled_mid_copy_cleans_only_new_snapshot(db, client, billing_env, monkeypatch):
    storage = Mock()
    monkeypatch.setattr(orders, "s3_client", storage)
    body = _order_body(billing_env)
    first = client.post("/api/orders", json=body).json()
    cart_id, owner = first["id"], billing_env["user"].id
    original = db.query(models.OrderItem).one().skin_url
    copied = []

    def delayed_copy(log, order_id, item_id):
        assert order_id == cart_id
        with Session(db.get_bind()) as other:
            orders.cancel_order(cart_id, other, other.get(models.User, owner))
        copied.append(f"orders/{order_id}/{item_id}.png")
        return copied[0]

    monkeypatch.setattr(orders, "clone_skin_for_order", delayed_copy)
    result = client.post("/api/orders", json=body)
    assert result.status_code == 409
    db.expire_all()
    assert db.get(models.Order, cart_id).status == "cancelled"
    assert db.query(models.OrderItem).one().skin_url == original
    assert [call.kwargs["Key"] for call in storage.delete_object.call_args_list] == copied


def _lose_commit_acknowledgement(db, monkeypatch):
    original_commit = db.commit

    def commit_once():
        original_commit()
        monkeypatch.setattr(db, "commit", original_commit)
        raise RuntimeError("connection lost after COMMIT")

    monkeypatch.setattr(db, "commit", commit_once)


@pytest.mark.parametrize("failure", ["response", "commit_ack"])
def test_durable_order_snapshot_survives_post_commit_errors(db, client, billing_env, monkeypatch, failure):
    storage = Mock()
    monkeypatch.setattr(orders, "s3_client", storage)
    if failure == "response":
        monkeypatch.setattr(orders, "order_response", Mock(side_effect=RuntimeError("format error")))
    else:
        _lose_commit_acknowledgement(db, monkeypatch)
    result = client.post("/api/orders", json=_order_body(billing_env))
    assert result.status_code == 500
    assert db.query(models.OrderItem).one().skin_url
    storage.delete_object.assert_not_called()


@pytest.mark.parametrize("failure", ["refresh", "commit_ack"])
def test_durable_generation_source_is_kept_and_unqueued_task_refunded(
    db, billing_env, monkeypatch, generate_from_image, failure,
):
    if failure == "refresh":
        original_refresh = db.refresh

        def fail_log_refresh(row, *args, **kwargs):
            if isinstance(row, models.GenerationLog):
                raise RuntimeError("post-commit read failed")
            return original_refresh(row, *args, **kwargs)

        monkeypatch.setattr(db, "refresh", fail_log_refresh)
    else:
        _lose_commit_acknowledgement(db, monkeypatch)
    delete, enqueue = Mock(), Mock()
    monkeypatch.setattr(generate, "delete_from_s3", delete)
    monkeypatch.setattr(generate, "enqueue_generation_task", enqueue)
    assert generate_from_image(public_license_consent="true").status_code == 500
    row = db.query(models.GenerationLog).filter_by(mode="aigc_image_to_skin").one()
    assert row.source and row.status == "failed" and row.credits_refunded
    assert billing_env["user"].credits == 100
    assert db.query(models.CreditLog).filter_by(action="refund").count() == 1
    delete.assert_not_called()
    enqueue.assert_not_called()


def test_delayed_progress_after_refund_cannot_restart_or_complete_a_task(db, billing_env, monkeypatch):
    user = billing_env["user"]
    log = models.GenerationLog(id="stale", user_id=user.id, mode="aigc_image_to_skin",
                               model_version=SKING_DDJ_V131, source="uploads/source.png",
                               status="pending", credits_charged=3, recoverable=False)
    db.add(log)
    user.credits = 97
    db.commit()
    queue = ListFakeRedis()
    monkeypatch.setattr(generate, "redis_conn", queue)

    def consume():
        raw = queue.lmove(generate.RESULT_QUEUE_KEY, generate.RESULT_PROCESSING_QUEUE_KEY, "RIGHT", "LEFT")
        assert raw is not None
        return generate.process_result_message(raw)

    for status in ["processing", "failed"]:
        queue.lpush(generate.RESULT_QUEUE_KEY, json.dumps(dict(log_id="stale", status=status, stage="real_to_render")).encode())
    broken = Mock()
    broken.query.side_effect = RuntimeError("temporary write failure")
    monkeypatch.setattr(generate, "SessionLocal", lambda: broken)
    assert not consume()
    monkeypatch.setattr(generate, "SessionLocal", TestingSessionLocal)
    assert consume() and consume()
    db.expire_all()
    assert user.credits == 100 and log.credits_refunded and log.status == "failed"
    assert not generate._is_generation_log_recoverable(log)
    assert not generate.apply_generation_result_update(log, {"status": "success", "result": "late.png"})
    assert db.query(models.CreditLog).filter_by(action="refund").count() == 1


def test_collection_id_resolves_owner_without_exposing_private_folders(client, db, billing_env):
    other = billing_env["admin"].id
    db.add_all([models.Collection(id="shared", user_id=other, name="Shared", is_public=True),
                models.Collection(id="private", user_id=other, name="Private", is_public=False)])
    db.commit()
    path = "/api/collections/items?collection_id="
    assert client.get(path + "shared").status_code == 200
    assert client.get(path + "private").status_code == 403
    assert client.get(path + "private&user_id=" + other).status_code == 403
    assert client.get(path + "creations_public").status_code == 422
    assert client.get(path + "creations_private").status_code == 200
    assert client.get(path + "liked").status_code == 200


@pytest.mark.parametrize("intermediate", [False, True])
def test_redis_read_error_aborts_deletion_while_missing_job_is_benign(db, billing_env, monkeypatch, intermediate):
    def queue(name, connection):
        jobs = SimpleNamespace(get_job_ids=lambda: ["running"]) if intermediate else None
        return SimpleNamespace(name=name, jobs=[], intermediate_queue=jobs, connection=connection)

    monkeypatch.setattr(rq, "Queue", queue)
    for cls in ["StartedJobRegistry", "DeferredJobRegistry", "ScheduledJobRegistry"]:
        ids = ["running"] if cls == "StartedJobRegistry" and not intermediate else []
        monkeypatch.setattr(rq.registry, cls, Mock(return_value=SimpleNamespace(get_job_ids=Mock(return_value=ids))))
    fetch = Mock(side_effect=RedisConnectionError("unavailable"))
    monkeypatch.setattr(rq.job.Job, "fetch", fetch)
    with pytest.raises(HTTPException) as exc:
        account_deletion.get_user_deletion_blockers(db, billing_env["user"], redis_conn=object())
    assert exc.value.status_code == 503
    fetch.side_effect = NoSuchJobError("gone")
    assert not account_deletion.get_user_deletion_blockers(db, billing_env["user"], redis_conn=object())


def test_last_visible_reply_is_accepted_but_cannot_be_replied_to(client, db, billing_env):
    user_id = billing_env["user"].id
    db.add(models.ForumPost(id="thread", title="Thread", content="Question", category="discussions", user_id=user_id))
    parent = None
    for depth in range(forum.MAX_COMMENT_TREE_DEPTH):
        row = models.ForumComment(id=f"reply{depth}", post_id="thread", parent_id=parent, user_id=user_id, content="Reply")
        db.add(row)
        parent = row.id
    db.commit()
    path = "/api/forum/posts/thread/comments"
    result = client.post(path, json={"parent_id": parent, "content": "Last reply"})
    assert result.status_code == 200
    assert result.json()["canReply"] is False
    node = client.get(path).json()["comments"][0]
    for _ in range(forum.MAX_COMMENT_TREE_DEPTH):
        assert node["canReply"] is True
        node = node["replies"][0]
    assert (node["id"], node["canReply"]) == (result.json()["id"], False)
    rejected = client.post(path, json={"parent_id": node["id"], "content": "Keep my draft"})
    assert rejected.status_code == 400
    assert db.query(models.ForumComment).count() == forum.MAX_COMMENT_TREE_DEPTH + 1


@pytest.mark.parametrize("as_reply", [False, True])
def test_forum_batch_is_retryable_and_temp_files_retired_after_commit(client, db, billing_env, monkeypatch, as_reply):
    monkeypatch.setattr(forum.settings, "AWS_CDN_DOMAIN", "cdn.example.test")
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    objects = {f"forum/temp/{name}.png": buffer.getvalue() for name in ("a", "b")}
    storage = Mock()
    storage.get_object.side_effect = lambda Bucket, Key: {"Body": io.BytesIO(objects[Key]), "ETag": "version"}
    storage.delete_object.side_effect = lambda Bucket, Key: objects.pop(Key)

    def copy(**kwargs):
        assert kwargs["CopySourceIfMatch"] == "version"
        if storage.copy_object.call_count == 2:
            raise RuntimeError("temporary copy failure")
        objects[kwargs["Key"]] = objects[kwargs["CopySource"]["Key"]]

    storage.copy_object.side_effect = copy
    monkeypatch.setattr(forum, "s3_client", storage)
    urls = [f"https://cdn.example.test/forum/temp/{name}.png" for name in ("a", "b")]
    content = "\n".join(f"![image]({url})" for url in urls)
    if as_reply:
        db.add(models.ForumPost(id="post", title="Thread", category="discussions",
                                content="Question", user_id=billing_env["user"].id))
        db.commit()
        path, body = "/api/forum/posts/post/comments", {"content": content}
    else:
        path, body = "/api/forum/posts", {"title": "Photos", "content": content, "image": urls[0]}

    assert client.post(path, json=body).status_code == 503
    storage.delete_object.assert_not_called()
    assert "forum/temp/a.png" in objects and "forum/temp/b.png" in objects
    with monkeypatch.context() as patch:
        patch.setattr(db, "commit", Mock(side_effect=RuntimeError("database temporarily unavailable")))
        assert client.post(path, json=body).status_code == 500
        db.rollback()
    storage.delete_object.assert_not_called()
    result = client.post(path, json=body)
    assert result.status_code == 200
    assert result.json()["content"] == content.replace("forum/temp/", "forum/active/")
    assert set(objects) == {"forum/active/a.png", "forum/active/b.png"}
    assert storage.delete_object.call_count == 2
