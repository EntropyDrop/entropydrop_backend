from datetime import datetime, timedelta, timezone
import hashlib

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

import auth
import credit_balance
import models
import routers.generate
import routers.monitor
from auth import get_current_admin
from main import app
from routers.space_accounts import issue_space_api_key


FREEZE_URL = "/api/monitor/users/freeze"
UNFREEZE_URL = "/api/monitor/users/unfreeze"
DELETE_URL = "/api/monitor/users/by-email"


@pytest.fixture
def admin_actor(db):
    admin_user = models.User(
        id="ADMIN_FRZ_00001",
        email="admin-freeze@entropydrop.com",
        username="AdminFreeze",
    )
    db.add(admin_user)
    db.commit()
    app.dependency_overrides[get_current_admin] = lambda: admin_user
    try:
        yield admin_user
    finally:
        app.dependency_overrides.pop(get_current_admin, None)


@pytest.fixture
def target_user(db):
    user = models.User(
        id="USR_FREEZE_0001",
        email="victim@example.com",
        username="Victim",
        credits=50,
    )
    db.add(user)
    db.commit()
    return user


def test_freeze_blocks_running_and_queued_tasks(client, db, admin_actor, target_user):
    db.add_all(
        [
            models.GenerationLog(
                id="LOG_RUN_0000001",
                user_id=target_user.id,
                mode="aigc_image_to_skin",
                status="processing",
            ),
            models.GenerationLog(
                id="LOG_QUE_0000001",
                user_id=target_user.id,
                mode="aigc_image_to_skin",
                status="pending",
            ),
        ]
    )
    db.commit()

    resp = client.post(FREEZE_URL, json={"email": target_user.email})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "deletion_blocked"
    codes = {b["code"]: b["count"] for b in detail["blockers"]}
    assert codes["running_tasks"] == 1
    assert codes["queued_tasks"] == 1

    db.refresh(target_user)
    assert not target_user.is_deletion_frozen


def test_freeze_blocks_withdrawing_assets_unsettled_orders_and_space_restrict(
    client, db, admin_actor, target_user
):
    db.add(
        models.GenerationLog(
            id="LOG_WDR_0000001",
            user_id=target_user.id,
            mode="aigc_image_to_skin",
            status="deleted",
            is_deleted=True,
            withdrawal={"action": "delete", "public": True, "keys": ["generations/x.png"], "deleted": [], "invalidation": None},
        )
    )
    db.add(
        models.Order(
            id="ORD_RES_0000001",
            user_id=target_user.id,
            order_type="print",
            status="pending_payment",
            inventory_reserved=True,
            price=15.0,
            total_price=15.0,
        )
    )
    auth_row = models.SpaceCreditAuthorization(
        id="00000000-0000-4000-8000-000000000101",
        user_id=target_user.id,
        world_id="00000000-0000-4000-8000-000000000001",
        entity_id="00000000-0000-4000-8000-000000000201",
        request_digest=hashlib.sha256(b"req").digest(),
        max_credits=10,
        enabled=True,
    )
    db.add(auth_row)
    db.flush()
    db.add(
        models.SpaceCreditReservation(
            id="00000000-0000-4000-8000-000000000301",
            authorization_id=auth_row.id,
            user_id=target_user.id,
            state="reserved",
        )
    )
    # Create Space world/entity tables dynamically to verify raw RESTRICT table inspection
    db.execute(sa.text("CREATE TABLE IF NOT EXISTS worlds (id TEXT PRIMARY KEY, owner_user_id TEXT)"))
    db.execute(sa.text("CREATE TABLE IF NOT EXISTS space_world_entities (id TEXT PRIMARY KEY, owner_user_id TEXT)"))
    db.execute(sa.text("INSERT INTO worlds (id, owner_user_id) VALUES ('w1', :uid)"), {"uid": target_user.id})
    db.execute(sa.text("INSERT INTO space_world_entities (id, owner_user_id) VALUES ('e1', :uid)"), {"uid": target_user.id})
    db.commit()

    try:
        resp = client.post(FREEZE_URL, json={"email": target_user.email})
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "deletion_blocked"
        codes = {b["code"]: b["count"] for b in detail["blockers"]}
        assert codes["withdrawing_assets"] == 1
        assert codes["unsettled_orders"] == 1
        assert codes["space_credit_authorizations"] == 1
        assert codes["space_credit_reservations"] == 1
        assert codes["space_worlds"] == 1
        assert codes["space_world_entities"] == 1

        db.refresh(target_user)
        assert not target_user.is_deletion_frozen
    finally:
        db.execute(sa.text("DROP TABLE IF EXISTS space_world_entities"))
        db.execute(sa.text("DROP TABLE IF EXISTS worlds"))
        db.commit()


def test_freeze_blocks_self_and_other_admins(client, db, admin_actor, monkeypatch):
    monkeypatch.setattr("config.settings.ADMIN_EMAILS", "admin-freeze@entropydrop.com,other-admin@entropydrop.com")
    other_admin = models.User(
        id="ADMIN_FRZ_00002",
        email="other-admin@entropydrop.com",
        username="OtherAdmin",
    )
    db.add(other_admin)
    db.commit()

    r_self = client.post(FREEZE_URL, json={"email": admin_actor.email})
    assert r_self.status_code == 409
    assert r_self.json()["detail"]["code"] == "cannot_delete_self"

    r_other = client.post(FREEZE_URL, json={"email": other_admin.email})
    assert r_other.status_code == 409
    assert r_other.json()["detail"]["code"] == "cannot_delete_admin"


def test_freeze_revokes_access_blocks_writes_and_allows_unfreeze(client, db, admin_actor, target_user):
    session, raw_cookie = auth.create_auth_session(db, target_user.id)
    access_token = auth.create_access_token({"sub": target_user.id}, session_id=session.id)
    legacy_token = auth.create_access_token({"sub": target_user.id})
    issue_space_api_key(db, target_user.id, "dev-key")
    db.commit()

    # Freeze succeeds when clean
    resp = client.post(FREEZE_URL, json={"email": "  VICTIM@example.com "})
    assert resp.status_code == 200
    body = resp.json()
    assert body["frozen"] is True
    assert body["already_frozen"] is False
    assert body["deletion_frozen_at"] is not None

    # Idempotent re-freeze
    resp_again = client.post(FREEZE_URL, json={"email": target_user.email})
    assert resp_again.status_code == 200
    assert resp_again.json()["already_frozen"] is True

    # AuthSession revoked and SpaceApiKey removed
    db.refresh(session)
    assert session.revoked_at is not None
    assert db.query(models.SpaceApiKey).filter_by(user_id=target_user.id).count() == 0

    # Existing session token & legacy token are rejected (401/403)
    assert client.get("/api/users/me", headers={"Authorization": f"Bearer {access_token}"}).status_code == 401
    legacy_resp = client.get("/api/users/me", headers={"Authorization": f"Bearer {legacy_token}"})
    assert legacy_resp.status_code == 403
    assert legacy_resp.json()["detail"]["code"] == "ACCOUNT_DELETION_FROZEN"

    # In-flight lock_balance & issue_space_api_key must reject frozen user
    db.refresh(target_user)
    with pytest.raises(HTTPException) as balance_exc:
        credit_balance.lock_balance(db, target_user)
    assert balance_exc.value.status_code == 403
    assert balance_exc.value.detail["code"] == "ACCOUNT_DELETION_FROZEN"

    with pytest.raises(HTTPException) as key_exc:
        issue_space_api_key(db, target_user.id, "second-key")
    assert key_exc.value.status_code == 403

    # Monitor membership edit & direct gift reject frozen user
    mem_resp = client.post(
        "/api/monitor/users/membership",
        json={
            "email": target_user.email,
            "pro_level": "pro-plus",
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        },
    )
    assert mem_resp.status_code == 403
    gift_resp = client.post(
        "/api/monitor/gift_specific_user",
        json={"email": target_user.email, "amount": 5, "message": "bonus"},
    )
    assert gift_resp.status_code == 403

    # Unfreeze restores writability
    unfreeze_resp = client.post(UNFREEZE_URL, json={"email": target_user.email})
    assert unfreeze_resp.status_code == 200
    assert unfreeze_resp.json()["frozen"] is False
    db.refresh(target_user)
    assert not target_user.is_deletion_frozen
    assert credit_balance.lock_balance(db, target_user) == 50


def test_delete_double_checks_blockers_and_cleans_credit_logs_and_likes(
    client, db, admin_actor, target_user, withdrawal_storage
):
    storage, _ = withdrawal_storage

    # Another user owns a public skin & forum post liked by target_user
    other_user = models.User(id="USR_OTHER_00001", email="other@example.com", username="Other")
    db.add(other_user)
    db.flush()
    other_log = models.GenerationLog(
        id="LOG_OTHER_00001",
        user_id=other_user.id,
        mode="aigc_image_to_skin",
        status="success",
        is_public=True,
        likes_count=1,
    )
    other_post = models.ForumPost(
        id="PST_OTHER_00001",
        user_id=other_user.id,
        title="Showcase",
        content="Hello",
        likes_count=1,
    )
    target_log = models.GenerationLog(
        id="LOG_VICTIM_0001",
        user_id=target_user.id,
        mode="aigc_image_to_skin",
        status="success",
        source="uploads/victim.png",
        result="generations/victim.png",
        is_public=True,
    )
    db.add_all([other_log, other_post, target_log])
    db.flush()
    db.add_all(
        [
            models.UserLike(user_id=target_user.id, log_id=other_log.id),
            models.ForumPostLike(user_id=target_user.id, post_id=other_post.id),
            models.CreditLog(user_id=target_user.id, amount=-3, action="generation", source="test"),
        ]
    )
    target_comment = models.ForumComment(
        id="CMT_VICTIM_0001",
        post_id=other_post.id,
        user_id=target_user.id,
        content="Nice!",
    )
    db.add(target_comment)
    db.flush()
    reply_comment = models.ForumComment(
        id="CMT_REPLY_00001",
        post_id=other_post.id,
        parent_id=target_comment.id,
        user_id=other_user.id,
        content="Thanks!",
    )
    db.add(reply_comment)
    db.commit()

    # Freeze cleanly
    assert client.post(FREEZE_URL, json={"email": target_user.email}).status_code == 200

    # Simulate an unsettled order appearing after freeze (e.g. delayed Stripe webhook)
    late_order = models.Order(
        id="ORD_LATE_000001",
        user_id=target_user.id,
        order_type="print",
        status="paid",
        price=15.0,
        total_price=15.0,
    )
    db.add(late_order)
    db.commit()

    # Delete must double-check blockers BEFORE touching S3
    blocked_resp = client.delete(f"{DELETE_URL}?email={target_user.email}")
    assert blocked_resp.status_code == 409
    assert blocked_resp.json()["detail"]["code"] == "deletion_blocked"
    assert storage.delete_object.call_count == 0
    assert db.query(models.User).filter_by(id=target_user.id).count() == 1

    # Once the order is completed, delete succeeds and cleans everything
    late_order.status = "completed"
    db.commit()

    ok_resp = client.delete(f"{DELETE_URL}?email={target_user.email}")
    assert ok_resp.status_code == 200
    assert db.query(models.User).filter_by(id=target_user.id).count() == 0
    assert db.query(models.CreditLog).filter_by(user_id=target_user.id).count() == 0

    db.refresh(other_log)
    db.refresh(other_post)
    db.refresh(reply_comment)
    assert other_log.likes_count == 0
    assert other_post.likes_count == 0
    assert reply_comment.parent_id is None


def test_cancel_generation_jobs_does_not_cancel_started_jobs(monkeypatch):
    log_id = "started_gpu_guard"
    cancelled_ids = []

    class FakeRedis:
        def set(self, key, value, ex=None):
            return True

        def scan_iter(self, match):
            return []

    statuses = {
        f"generation_{log_id}_render_to_uv": "started",
        f"generation_{log_id}_real_to_render": "queued",
    }

    class FakeJob:
        def __init__(self, job_id, status):
            self.id = job_id
            self._status = status

        @classmethod
        def fetch(cls, job_id, connection):
            if job_id not in statuses:
                from rq.exceptions import NoSuchJobError
                raise NoSuchJobError
            return cls(job_id, statuses[job_id])

        def get_status(self, refresh=True):
            return self._status

        def cancel(self):
            cancelled_ids.append(self.id)

    monkeypatch.setattr(routers.generate, "redis_conn", FakeRedis())
    monkeypatch.setattr(routers.generate, "Job", FakeJob)

    result = routers.generate.cancel_generation_jobs(log_id)
    assert result == [f"generation_{log_id}_real_to_render"]
    assert cancelled_ids == [f"generation_{log_id}_real_to_render"]


def test_should_apply_generation_status_ignores_deleted_or_withdrawing_logs():
    log_deleted = models.GenerationLog(id="L1", mode="aigc_image_to_skin", status="processing", is_deleted=True)
    assert routers.generate.should_apply_generation_status(log_deleted, {"status": "success"}) is False
    assert routers.generate.should_apply_generation_status(log_deleted, {"status": "failed"}) is False

    log_withdrawing = models.GenerationLog(
        id="L2",
        mode="aigc_image_to_skin",
        status="processing",
        is_deleted=False,
        withdrawal={"action": "delete", "keys": []},
    )
    assert routers.generate.should_apply_generation_status(log_withdrawing, {"status": "success"}) is False


def test_refund_generation_credits_skips_deleted_user_without_poison_pill(db):
    orphan_log = models.GenerationLog(
        id="LOG_ORPHAN_0001",
        user_id="MISSING_USER_ID",
        mode="aigc_image_to_skin",
        status="failed",
        credits_charged=3,
        credits_refunded=False,
    )
    db.add(orphan_log)
    db.commit()

    refunded = routers.generate.refund_generation_credits(db, orphan_log)
    assert refunded == 0
    assert orphan_log.credits_refunded is True
