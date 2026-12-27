import datetime
import pytest
from unittest.mock import MagicMock, patch
from main import app
from auth import get_current_admin, get_current_user
import models

pytestmark = pytest.mark.usefixtures("withdrawal_storage")


def test_monitor_stats_includes_seven_day_active_users(client, db):
    admin_user = models.User(
        id="ADMINSTATS000001",
        email="admin-stats@entropydrop.com",
        username="StatsAdmin",
    )
    db.add(admin_user)

    now = datetime.datetime.now(datetime.timezone.utc)
    today_noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
    login_logs = [
        # Duplicate logs for one user must count as one active user.
        models.CreditLog(user_id="ACTIVEUSER000001", amount=1, action="daily_login", created_at=today_noon),
        models.CreditLog(user_id="ACTIVEUSER000001", amount=1, action="daily_login", created_at=today_noon),
        # Two distinct users logged in yesterday.
        models.CreditLog(user_id="ACTIVEUSER000001", amount=1, action="daily_login", created_at=today_noon - datetime.timedelta(days=1)),
        models.CreditLog(user_id="ACTIVEUSER000002", amount=1, action="daily_login", created_at=today_noon - datetime.timedelta(days=1)),
        # Other credit actions are not logins.
        models.CreditLog(user_id="ACTIVEUSER000003", amount=20, action="monthly_login", created_at=today_noon - datetime.timedelta(days=1)),
        # Logins outside the seven-day window are excluded.
        models.CreditLog(user_id="ACTIVEUSER000004", amount=1, action="daily_login", created_at=today_noon - datetime.timedelta(days=7)),
    ]
    db.add_all(login_logs)
    db.commit()

    app.dependency_overrides[get_current_admin] = lambda: admin_user

    queue = MagicMock()
    queue.count = 0
    queue.started_job_registry.count = 0
    queue.deferred_job_registry.count = 0
    queue.finished_job_registry.count = 0
    queue.failed_job_registry.count = 0
    queue.scheduled_job_registry.count = 0

    with patch("pet_photo.enabled", return_value=False), \
         patch("routers.monitor.Queue", return_value=queue), \
         patch("routers.monitor.Worker.all", return_value=[]):
        response = client.get("/skin/api/monitor/stats")

    assert response.status_code == 200
    history = response.json()["history"]
    assert len(history) == 7
    assert [day["active_users"] for day in history[-2:]] == [2, 1]
    assert all(day["active_users"] == 0 for day in history[:-2])


def test_backend_instances_requires_admin(client):
    response = client.get("/skin/api/monitor/backend-instances")
    assert response.status_code in (401, 403)


def test_backend_instances_returns_aggregated_metrics(client, db):
    admin_user = models.User(
        id="ADMINMETRICS0001",
        email="admin-metrics@entropydrop.com",
        username="MetricsAdmin",
    )
    db.add(admin_user)
    db.commit()
    app.dependency_overrides[get_current_admin] = lambda: admin_user

    payload = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "healthy_count": 2,
        "total_instances": 2,
        "instances": [
            {"instance_id": "one", "status": "healthy"},
            {"instance_id": "two", "status": "healthy"},
        ],
    }
    with patch("routers.monitor.list_backend_instance_metrics", return_value=payload):
        response = client.get("/skin/api/monitor/backend-instances")

    assert response.status_code == 200
    assert response.json() == payload


def test_backend_instance_history_returns_series(client, db):
    admin_user = models.User(
        id="ADMINHISTORY001",
        email="admin-history@entropydrop.com",
        username="HistoryAdmin",
    )
    db.add(admin_user)
    db.commit()
    app.dependency_overrides[get_current_admin] = lambda: admin_user

    payload = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "hours": 12,
        "bucket_seconds": 300,
        "series": [{"instance_id": "one", "display_name": "api-one", "samples": []}],
    }
    with patch("routers.monitor.list_backend_instance_history", return_value=payload):
        response = client.get("/skin/api/monitor/backend-instances/history")

    assert response.status_code == 200
    assert response.json() == payload

def test_unfinished_logs_non_admin(client):
    # If get_current_admin is not overridden, it will try to decode token and fail or raise 403/401
    response = client.get("/skin/api/monitor/unfinished")
    assert response.status_code in (401, 403)

def test_unfinished_logs_admin_success(client, db):
    # 1. Create a mock admin user
    admin_user = models.User(
        id="ADMIN00000000001",
        email="admin@entropydrop.com",
        username="AdminUser",
    )
    db.add(admin_user)
    
    # 2. Create normal users to associate with generation logs
    user1 = models.User(
        id="USER000000000001",
        email="john.doe@example.com",
        username="JohnDoe",
    )
    user2 = models.User(
        id="USER000000000002",
        email="an@entropydrop.com",
        username="An",
    )
    db.add(user1)
    db.add(user2)
    db.commit()

    # 3. Create mock generation logs (some finished, some unfinished with different creation dates)
    now = datetime.datetime.now(datetime.timezone.utc)
    
    # Unfinished logs
    log_pending = models.GenerationLog(
        id="LOGPENDING000001",
        prompt="A beautiful sunset skin",
        mode="aigc_text_to_image",
        status="pending",
        user_id="USER000000000001",
        created_at=now - datetime.timedelta(minutes=10)
    )
    log_processing = models.GenerationLog(
        id="LOGPROC000000001",
        prompt="Red neon style",
        mode="aigc_image_to_skin",
        status="processing_skin",
        user_id="USER000000000002",
        created_at=now - datetime.timedelta(minutes=5)
    )
    
    # Finished logs
    log_success = models.GenerationLog(
        id="LOGSUCCESS000001",
        prompt="Success skin",
        mode="aigc_text_to_image",
        status="success",
        user_id="USER000000000001",
        created_at=now - datetime.timedelta(minutes=2)
    )
    log_failed = models.GenerationLog(
        id="LOGFAILED0000001",
        prompt="Failed skin",
        mode="aigc_text_to_image",
        status="failed",
        error_msg="Test failure details",
        model_version="v2.5",
        aux_model_version="sdxl",
        provider_submission_state="accepted",
        user_id="USER000000000001",
        created_at=now - datetime.timedelta(minutes=1)
    )

    db.add(log_pending)
    db.add(log_processing)
    db.add(log_success)
    db.add(log_failed)
    db.commit()

    # 4. Mock admin check to return the admin user
    def mock_get_current_admin():
        return admin_user
    
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    # 5. Fetch the unfinished logs
    response = client.get("/skin/api/monitor/unfinished?page=1&page_size=10")
    assert response.status_code == 200
    data = response.json()

    # 6. Verify unfinished/failed statuses are present, but successful are not
    assert "items" in data
    assert data["total_count"] == 3
    assert len(data["items"]) == 3
    
    # Verify sorting: DESC by created_at (so log_failed is first, log_processing is second, log_pending is third)
    items = data["items"]
    assert items[0]["id"] == "LOGFAILED0000001"
    assert items[1]["id"] == "LOGPROC000000001"
    assert items[2]["id"] == "LOGPENDING000001"

    # Verify status fields
    assert items[0]["status"] == "failed"
    assert items[0]["error_msg"] == "Test failure details"
    assert items[0]["model_version"] == "v2.5"
    assert items[0]["aux_model_version"] == "sdxl"
    assert items[0]["provider_submission_state"] == "accepted"
    assert items[1]["status"] == "processing_skin"
    assert items[1]["provider_submission_state"] is None
    assert items[2]["status"] == "pending"

    # Verify data masking for the first item (USER000000000001 / john.doe@example.com / JohnDoe)
    assert items[0]["user_email"] == "j******e@example.com"
    assert items[0]["user_username"] == "J*****e"
    assert items[0]["user_id"] == "USER***"

    # Verify data masking for the second item (USER000000000002 / an@entropydrop.com / An)
    assert items[1]["user_email"] == "a*@entropydrop.com"
    assert items[1]["user_username"] == "A*"
    assert items[1]["user_id"] == "USER***"

    # 7. Verify pagination boundaries
    response_p2 = client.get("/skin/api/monitor/unfinished?page=2&page_size=1")
    assert response_p2.status_code == 200
    data_p2 = response_p2.json()
    assert len(data_p2["items"]) == 1
    assert data_p2["items"][0]["id"] == "LOGPROC000000001"
    assert data_p2["page"] == 2
    assert data_p2["total_pages"] == 3

    # Clean up overrides
    app.dependency_overrides.clear()


@patch("routers.generate.cancel_generation_jobs")
@patch("routers.generate.BackgroundTasks.add_task")
def test_delete_log_admin_success(
    mock_add_task,
    mock_cancel_jobs,
    client,
    db,
    withdrawal_storage,
):
    # 1. Create mock admin user
    admin_user = models.User(
        id="ADMIN_DEL_000001",
        email="admin-del@entropydrop.com",
        username="AdminDel",
    )
    db.add(admin_user)
    
    # 2. Create target log
    log = models.GenerationLog(
        id="LOGDELADMIN00001",
        prompt="Delete me",
        user_id="USER000000000001",
        mode="aigc_text_to_image",
        status="pending",
        source="uploads/source.png",
        result="generations/result.png",
        is_public=True
    )
    db.add(log)
    db.commit()

    # 3. Create related entities
    col_item = models.CollectionItem(
        id="COLITEM000000001",
        collection_id="COL0000000000001",
        log_id=log.id
    )
    like = models.UserLike(
        id="LIKE0000000000001",
        user_id="USER000000000001",
        log_id=log.id
    )
    feedback = models.UserFeedback(
        id="FB000000000000001",
        log_id=log.id,
        is_good=True
    )
    db.add(col_item)
    db.add(like)
    db.add(feedback)
    db.commit()

    # 4. Verify relations exist
    assert db.query(models.CollectionItem).filter(models.CollectionItem.log_id == log.id).count() == 1
    assert db.query(models.UserLike).filter(models.UserLike.log_id == log.id).count() == 1
    assert db.query(models.UserFeedback).filter(models.UserFeedback.log_id == log.id).count() == 1

    # 5. Mock admin authorization
    def mock_get_current_admin():
        return admin_user
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    # 6. Execute delete request
    response = client.delete(f"/skin/api/monitor/logs/{log.id}")
    assert response.status_code == 200
    assert "withdrawn" in response.json()["message"]

    # 7. Verify soft deletion & cleared attributes in DB
    db.refresh(log)
    assert log.is_deleted is True
    assert log.prompt is None
    assert log.name == "Deleted"
    assert log.status == "deleted"
    assert log.source is None
    assert log.result is None
    mock_cancel_jobs.assert_called_once_with(log.id)

    mock_add_task.assert_not_called()
    storage, cdn = withdrawal_storage
    assert storage.delete_object.call_count == 2
    assert cdn.create_invalidation.call_count == 1

    # 9. Verify relations are deleted
    assert db.query(models.CollectionItem).filter(models.CollectionItem.log_id == log.id).count() == 0
    assert db.query(models.UserLike).filter(models.UserLike.log_id == log.id).count() == 0
    assert db.query(models.UserFeedback).filter(models.UserFeedback.log_id == log.id).count() == 0

    app.dependency_overrides.clear()


@patch("routers.generate.cancel_generation_jobs")
@patch("routers.generate.BackgroundTasks.add_task")
def test_admin_delete_log_resets_user_character(
    mock_add_task,
    mock_cancel_jobs,
    client,
    db,
    withdrawal_storage,
):
    storage, cdn = withdrawal_storage
    admin_user = models.User(
        id="ADMIN_DEL_CHAR_01",
        email="admin_char@entropydrop.com",
        username="AdminChar",
    )
    normal_user = models.User(
        id="USER_CHAR_0000001",
        email="user_char@example.com",
        username="CharUser",
        skin_url="https://cdn.example.test/generations/test_char_skin.png",
        skin_type="slim",
    )
    log = models.GenerationLog(
        id="LOG_CHAR_DEL_0001",
        user_id=normal_user.id,
        prompt="character skin",
        name="CharSkin",
        mode="text",
        result="generations/test_char_skin.png",
        is_public=True,
        status="success",
    )
    db.add(admin_user)
    db.add(normal_user)
    db.add(log)
    db.commit()

    app.dependency_overrides[get_current_admin] = lambda: admin_user

    response = client.delete(f"/skin/api/monitor/logs/{log.id}")
    assert response.status_code == 200
    data = response.json()
    assert data["character_reset"] is True
    assert data["reset_users_count"] == 1

    db.refresh(normal_user)
    assert normal_user.skin_url is None
    assert normal_user.skin_type == "strong"

    app.dependency_overrides.clear()


@patch("routers.generate.cancel_generation_jobs")
@patch("routers.generate.BackgroundTasks.add_task")
def test_delete_log_admin_succeeds_when_cdn_invalidation_is_pending(
    mock_add_task,
    mock_cancel_jobs,
    client,
    db,
    withdrawal_storage,
):
    storage, cdn = withdrawal_storage
    # Simulate real AWS CloudFront where invalidation is in progress
    cdn.get_invalidation.return_value = {"Invalidation": {"Status": "InProgress"}}

    admin_user = models.User(
        id="ADMIN_DEL_PEND_01",
        email="admin_del_pend@entropydrop.com",
        username="AdminDelPend",
    )
    db.add(admin_user)

    log = models.GenerationLog(
        id="LOGPENDINGADMIN1",
        prompt="Pending unfinished task",
        user_id="USER000000000001",
        mode="aigc_image_to_skin",
        status="pending",
        source="uploads/LOGPENDINGADMIN1.png",
        result=None,
        is_public=True
    )
    db.add(log)
    db.commit()

    def mock_get_current_admin():
        return admin_user
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    response = client.delete(f"/skin/api/monitor/logs/{log.id}")
    assert response.status_code == 200
    data = response.json()
    assert "deleted and public files withdrawn" in data["message"]

    db.refresh(log)
    assert log.is_deleted is True
    assert log.name == "Deleted"
    assert log.status == "deleted"
    assert log.source is None
    assert log.withdrawal is None

    # Assert S3 deletion and CloudFront invalidation were both triggered
    assert storage.delete_object.call_count == 1
    assert cdn.create_invalidation.call_count == 1

    app.dependency_overrides.clear()


def test_delete_log_non_admin_rejects(client, db):
    # No dependency overrides set for get_current_admin, should reject
    response = client.delete("/skin/api/monitor/logs/LOGDELADMIN00001")
    assert response.status_code in (401, 403)


@patch("routers.generate.cancel_generation_jobs")
@patch("routers.generate.BackgroundTasks.add_task")
def test_delete_all_failed_tasks_admin_success(
    mock_add_task,
    mock_cancel_jobs,
    client,
    db,
    withdrawal_storage,
):
    # 1. Create mock admin user
    admin_user = models.User(
        id="ADMIN_DEL_FAILED_0001",
        email="admin-del-failed@entropydrop.com",
        username="AdminDelFailed",
    )
    db.add(admin_user)
    
    # 2. Create targets (failed logs)
    log1 = models.GenerationLog(
        id="LOGFAIL00001",
        prompt="Fail 1",
        user_id="USER000000000001",
        mode="aigc_text_to_image",
        status="failed",
        source="uploads/source1.png",
        result="generations/result1.png",
        is_public=True
    )
    log2 = models.GenerationLog(
        id="LOGFAIL00002",
        prompt="Fail 2",
        user_id="USER000000000001",
        mode="aigc_text_to_image",
        status="failed",
        source="uploads/source2.png",
        result=None,
        is_public=True
    )
    # Log that is not failed (pending) - should not be deleted
    log3 = models.GenerationLog(
        id="LOGPEND00003",
        prompt="Pending",
        user_id="USER000000000001",
        mode="aigc_text_to_image",
        status="pending",
        source="uploads/source3.png",
        is_public=True
    )
    db.add_all([log1, log2, log3])
    db.commit()

    # 3. Create related entities for log1 and log2
    col_item1 = models.CollectionItem(
        id="COLITEM000000001",
        collection_id="COL0000000000001",
        log_id=log1.id
    )
    col_item2 = models.CollectionItem(
        id="COLITEM000000002",
        collection_id="COL0000000000001",
        log_id=log2.id
    )
    like1 = models.UserLike(
        id="LIKE0000000000001",
        user_id="USER000000000001",
        log_id=log1.id
    )
    feedback2 = models.UserFeedback(
        id="FB000000000000002",
        log_id=log2.id,
        is_good=False
    )
    db.add_all([col_item1, col_item2, like1, feedback2])
    db.commit()

    # 4. Verify relations exist
    assert db.query(models.CollectionItem).filter(models.CollectionItem.log_id.in_([log1.id, log2.id])).count() == 2
    assert db.query(models.UserLike).filter(models.UserLike.log_id == log1.id).count() == 1
    assert db.query(models.UserFeedback).filter(models.UserFeedback.log_id == log2.id).count() == 1

    # 5. Mock admin authorization
    def mock_get_current_admin():
        return admin_user
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    # 6. Execute delete request
    response = client.delete("/skin/api/monitor/failed-tasks")
    assert response.status_code == 200
    assert response.json()["deleted_count"] == 2

    # 7. Verify soft deletion & cleared attributes in DB for failed logs
    db.refresh(log1)
    db.refresh(log2)
    db.refresh(log3)

    assert log1.is_deleted is True
    assert log1.prompt is None
    assert log1.name == "Deleted"
    assert log1.status == "deleted"
    assert log1.source is None
    assert log1.result is None

    assert log2.is_deleted is True
    assert log2.prompt is None
    assert log2.name == "Deleted"
    assert log2.status == "deleted"
    assert log2.source is None
    assert log2.result is None

    # Verify pending log is untouched
    assert log3.is_deleted is False
    assert log3.prompt == "Pending"
    assert log3.status == "pending"

    # Verify cancel jobs was called for log1 and log2
    assert mock_cancel_jobs.call_count == 2

    mock_add_task.assert_not_called()
    storage, cdn = withdrawal_storage
    deleted_keys = {call.kwargs["Key"] for call in storage.delete_object.call_args_list}
    assert deleted_keys == {"uploads/source1.png", "generations/result1.png", "uploads/source2.png"}
    assert cdn.create_invalidation.call_count == 2

    # 9. Verify relations are deleted
    assert db.query(models.CollectionItem).filter(models.CollectionItem.log_id.in_([log1.id, log2.id])).count() == 0
    assert db.query(models.UserLike).filter(models.UserLike.log_id == log1.id).count() == 0
    assert db.query(models.UserFeedback).filter(models.UserFeedback.log_id == log2.id).count() == 0

    app.dependency_overrides.clear()


def test_delete_all_failed_tasks_non_admin_rejects(client, db):
    # No dependency overrides set for get_current_admin, should reject
    response = client.delete("/skin/api/monitor/failed-tasks")
    assert response.status_code in (401, 403)



def test_daily_login_credits_tier_rewards(client, db):
    from backend_utils import get_daily_login_credits, award_daily_login_credits
    from datetime import datetime, timezone, timedelta

    now = datetime.now(timezone.utc)
    future = now + timedelta(days=30)
    past = now - timedelta(days=1)

    # 1. Free user
    free_user = models.User(
        id="FREE_USER_001",
        email="free@entropydrop.com",
        pro_level="free",
        credits=0
    )
    db.add(free_user)

    # 2. Pro-plus user (active)
    pro_plus_user = models.User(
        id="PRO_PLUS_USER_001",
        email="proplus@entropydrop.com",
        pro_level="pro-plus",
        pro_expires_at=future,
        credits=0
    )
    db.add(pro_plus_user)

    # 3. Pro-max user (active)
    pro_max_user = models.User(
        id="PRO_MAX_USER_001",
        email="promax@entropydrop.com",
        pro_level="pro-max",
        pro_expires_at=future,
        credits=0
    )
    db.add(pro_max_user)

    # 4. Expired Pro-max user
    expired_promax_user = models.User(
        id="EXPIRED_MAX_USER_001",
        email="expiredmax@entropydrop.com",
        pro_level="pro-max",
        pro_expires_at=past,
        credits=0
    )
    db.add(expired_promax_user)
    db.commit()

    # Daily login credit rewards are disabled; rolling 30-day (+10) login reward remains active.
    assert get_daily_login_credits(free_user) == 0
    assert get_daily_login_credits(pro_plus_user) == 0
    assert get_daily_login_credits(pro_max_user) == 0
    assert get_daily_login_credits(expired_promax_user) == 0

    # Test award_daily_login_credits execution
    award_daily_login_credits(db, free_user)
    award_daily_login_credits(db, pro_max_user)

    # Re-fetch users
    db.refresh(free_user)
    db.refresh(pro_max_user)

    assert free_user.credits == 10
    assert pro_max_user.credits == 10
    assert free_user.last_login_date == now.date()
    assert pro_max_user.last_login_date == now.date()

    assert db.query(models.CreditLog).filter(
        models.CreditLog.user_id == free_user.id,
        models.CreditLog.action == "daily_login",
    ).first() is None
    assert db.query(models.CreditLog).filter(
        models.CreditLog.user_id == pro_max_user.id,
        models.CreditLog.action == "daily_login",
    ).first() is None
    assert db.query(models.CreditLog).filter(
        models.CreditLog.user_id == free_user.id,
        models.CreditLog.action == "monthly_login",
    ).first().amount == 10




@patch("routers.generate.BackgroundTasks.add_task")
def test_delete_user_by_email_admin_success(mock_add_task, client, db):
    # 1. Create admin user
    admin_user = models.User(
        id="ADMIN_U_DEL_001",
        email="admin-user-del@entropydrop.com",
        username="AdminUserDel",
    )
    db.add(admin_user)
    
    # 2. Create target user to delete
    target_user = models.User(
        id="USER_TO_DELETE01",
        email="target@example.com",
        username="TargetUser",
    )
    db.add(target_user)
    db.commit()

    # 3. Create mock entities belonging to target user
    log = models.GenerationLog(
        id="LOG_T_DEL_000001",
        user_id=target_user.id,
        mode="aigc_text_to_image",
        status="success",
        source="uploads/target_src.png",
        result="generations/target_res.png",
        is_public=True
    )
    collection = models.Collection(
        id="COL_T_DEL_000001",
        name="Target Collection",
        user_id=target_user.id
    )
    db.add(log)
    db.add(collection)
    db.commit()

    col_item = models.CollectionItem(
        id="CI_T_DEL_00000001",
        collection_id=collection.id,
        log_id=log.id
    )
    shipping = models.ShippingAddress(
        id="SA_T_DEL_00000001",
        user_id=target_user.id,
        country="US",
        phone="123456",
        zip_code="10001",
        state="NY",
        city="NYC",
        detail_address="123 St"
    )
    order = models.Order(
        id="ORD_T_DEL_0000001",
        user_id=target_user.id,
        price=10.0,
        total_price=10.0
    )
    db.add(col_item)
    db.add(shipping)
    db.add(order)
    db.commit()

    order_item = models.OrderItem(
        id="OI_T_DEL_00000001",
        order_id=order.id,
        price=10.0
    )
    db.add(order_item)
    db.commit()

    # 4. Mock admin authentication
    def mock_get_current_admin():
        return admin_user
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    target_user_id = target_user.id
    col_item_id = col_item.id
    order_item_id = order_item.id

    # 5. Deleting before freezing must be rejected with 409 freeze_required
    unfrozen_resp = client.delete("/skin/api/monitor/users/by-email?email=target@example.com")
    assert unfrozen_resp.status_code == 409
    assert unfrozen_resp.json()["detail"]["code"] == "freeze_required"
    assert db.query(models.User).filter(models.User.id == target_user_id).count() == 1

    # 5b. Freeze first (pre-freeze checks pass), then execute DELETE request
    freeze_resp = client.post("/skin/api/monitor/users/freeze", json={"email": "target@example.com"})
    assert freeze_resp.status_code == 200
    assert freeze_resp.json()["frozen"] is True

    response = client.delete(f"/skin/api/monitor/users/by-email?email=target@example.com")
    assert response.status_code == 200
    assert "permanently deleted" in response.json()["message"]

    # 6. Verify target user is deleted
    assert db.query(models.User).filter(models.User.id == target_user_id).count() == 0

    # 7. Verify cascade deletions
    assert db.query(models.GenerationLog).filter(models.GenerationLog.user_id == target_user_id).count() == 0
    assert db.query(models.Collection).filter(models.Collection.user_id == target_user_id).count() == 0
    assert db.query(models.CollectionItem).filter(models.CollectionItem.id == col_item_id).count() == 0
    assert db.query(models.ShippingAddress).filter(models.ShippingAddress.user_id == target_user_id).count() == 0
    assert db.query(models.Order).filter(models.Order.user_id == target_user_id).count() == 0
    assert db.query(models.OrderItem).filter(models.OrderItem.id == order_item_id).count() == 0

    # 8. Verify S3 cleanup task was called
    mock_add_task.assert_not_called()
    
    app.dependency_overrides.clear()


def test_delete_user_by_email_not_found(client, db):
    admin_user = models.User(
        id="ADMIN_U_DEL_002",
        email="admin-user-del2@entropydrop.com",
        username="AdminUserDel2",
    )
    db.add(admin_user)
    db.commit()

    def mock_get_current_admin():
        return admin_user
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    response = client.delete("/skin/api/monitor/users/by-email?email=nonexistent@example.com")
    assert response.status_code == 404
    assert "User not found" in response.json()["detail"]

    app.dependency_overrides.clear()


def test_delete_user_by_email_non_admin_rejects(client, db):
    response = client.delete("/skin/api/monitor/users/by-email?email=target@example.com")
    assert response.status_code in (401, 403)


def test_mode_status_endpoints(client, db):
    admin_user = models.User(
        id="ADMIN_MODE_STATUS_001",
        email="admin-mode-status@entropydrop.com",
        username="AdminModeStatus",
    )
    db.add(admin_user)
    db.commit()

    # 1. Non-admin GET should be rejected
    response = client.get("/skin/api/monitor/mode_status")
    assert response.status_code in (401, 403)

    # 2. Non-admin POST should be rejected
    response = client.post("/skin/api/monitor/mode_status/text_to_skin", json={"enabled": False})
    assert response.status_code in (401, 403)

    # 3. Admin authentication override
    def mock_get_current_admin():
        return admin_user
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    # 4. Admin GET (the test fixture explicitly enables payment)
    response = client.get("/skin/api/monitor/mode_status")
    assert response.status_code == 200
    assert response.json() == {
        "text_to_skin_enabled": True,
        "image_to_skin_enabled": True,
        "image_edit_to_skin_enabled": True,
        "payment_enabled": True,
    }

    # 5. Admin POST turn OFF image_to_skin
    response = client.post("/skin/api/monitor/mode_status/image_to_skin", json={"enabled": False})
    assert response.status_code == 200
    assert response.json() == {"mode": "image_to_skin", "enabled": False}

    # 5b. Admin POST turn OFF payment
    response = client.post("/skin/api/monitor/mode_status/payment", json={"enabled": False})
    assert response.status_code == 200
    assert response.json() == {"mode": "payment", "enabled": False}

    # 6. Admin GET (should reflect change)
    response = client.get("/skin/api/monitor/mode_status")
    assert response.status_code == 200
    assert response.json() == {
        "text_to_skin_enabled": True,
        "image_to_skin_enabled": False,
        "image_edit_to_skin_enabled": True,
        "payment_enabled": False,
    }

    # 7. Admin POST invalid mode name
    response = client.post("/skin/api/monitor/mode_status/invalid_mode", json={"enabled": False})
    assert response.status_code == 400

    app.dependency_overrides.clear()


def test_gift_credits_to_seven_day_active_users_non_admin_rejects(client):
    response = client.post("/skin/api/monitor/gift_active_users", json={"amount": 10, "message": "Test Gift"})
    assert response.status_code in (401, 403)


def test_gift_all_endpoint_is_removed(client):
    response = client.post("/skin/api/monitor/gift_all", json={"amount": 10, "message": "Test Gift"})
    assert response.status_code == 404


@pytest.mark.parametrize("link_fields, expected_url", [
    ({}, None),
    ({"action_url": None}, None),
    ({"action_url": "   "}, None),
    ({"action_url": " https://example.com/campaign?from=gift#details "}, "https://example.com/campaign?from=gift#details"),
    ({"action_url": "http://example.com/campaign"}, "http://example.com/campaign"),
])
def test_gift_credits_to_seven_day_active_users_success(client, db, link_fields, expected_url):
    # 1. Create admin user
    admin_user = models.User(
        id="ADMIN_GIFT_001",
        email="admin-gift@entropydrop.com",
        username="AdminGift",
    )
    db.add(admin_user)

    # 2. Create target users
    user1 = models.User(
        id="GIFT_USER_001",
        email="user1@example.com",
        username="UserOne",
        credits=5
    )
    user2 = models.User(
        id="GIFT_USER_002",
        email="user2@example.com",
        username="UserTwo",
        credits=10
    )
    db.add(user1)
    db.add(user2)
    now = datetime.datetime.now(datetime.timezone.utc)
    db.add(models.CreditLog(
        user_id=user1.id,
        amount=1,
        action="daily_login",
        created_at=now - datetime.timedelta(days=2),
    ))
    db.add(models.CreditLog(
        user_id=user2.id,
        amount=1,
        action="daily_login",
        created_at=now - datetime.timedelta(days=8),
    ))
    db.commit()

    # 3. Mock admin override
    def mock_get_current_admin():
        return admin_user
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    # 4. Attempt validation errors
    # Negative amount
    response = client.post("/skin/api/monitor/gift_active_users", json={"amount": -5, "message": "Test"})
    assert response.status_code == 400

    # Empty message
    response = client.post("/skin/api/monitor/gift_active_users", json={"amount": 15, "message": "   "})
    assert response.status_code == 400

    # 5. Execute successful gift request
    response = client.post("/skin/api/monitor/gift_active_users", json={"amount": 15, "message": "Maintenance Gift", **link_fields})
    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert response.json()["gifted_users"] == 1

    # 6. Verify credits updated in database
    db.refresh(user1)
    db.refresh(user2)
    assert user1.credits == 20
    assert user2.credits == 10

    # 7. Verify only the seven-day active user gets a credit log.
    logs = db.query(models.CreditLog).filter(models.CreditLog.action == "system_gift").all()
    assert len(logs) == 1
    assert {l.user_id for l in logs} == {"GIFT_USER_001"}
    assert all(l.amount == 15 for l in logs)
    assert all(l.source == "Maintenance Gift" for l in logs)

    # 8. Verify mailbox notifications created
    notifs = db.query(models.ForumNotification).filter(models.ForumNotification.type == "system_gift").all()
    assert len(notifs) == 1
    assert {n.user_id for n in notifs} == {"GIFT_USER_001"}
    assert all(n.comment_id == "15" for n in notifs)
    assert all(n.sender_id is None for n in notifs)
    assert notifs[0].action_url == expected_url

    # The recipient receives the saved link alongside the existing gift content.
    app.dependency_overrides[get_current_user] = lambda: user1
    response = client.get("/skin/api/forum/notifications")
    assert response.status_code == 200
    notification = response.json()["notifications"][0]
    assert notification["actionUrl"] == expected_url
    assert notification["postTitle"] == "15|Maintenance Gift"
    assert notification["isRead"] is False
    assert client.post(f"/skin/api/forum/notifications/{notification['id']}/read").status_code == 200
    db.refresh(notifs[0])
    assert notifs[0].is_read is True
    assert notifs[0].action_url == expected_url

    response = client.get("/skin/api/users/me/credits/history")
    assert response.status_code == 200
    gift = next(item for item in response.json()["items"] if item["action"] == "system_gift")
    assert gift["actionUrl"] == expected_url
    assert gift["source"] == "Maintenance Gift"
    assert gift["amount"] == 15

    # Clean up
    app.dependency_overrides.clear()


@pytest.mark.parametrize("action_url", [
    "javascript:alert(1)",
    "data:text/html,test",
    "ftp://example.com/campaign",
    "//example.com/campaign",
    "not a URL",
    "https://",
    "https://example.com/" + "x" * 2083,
])
def test_active_user_gift_invalid_url_does_not_grant_credits(client, db, action_url):
    user = models.User(id="LINK_USER", email="link@example.com", username="LinkUser", credits=5)
    db.add(user)
    db.add(models.CreditLog(user_id=user.id, amount=1, action="daily_login"))
    db.commit()
    app.dependency_overrides[get_current_admin] = lambda: user

    response = client.post("/skin/api/monitor/gift_active_users", json={
        "amount": 15, "message": "Campaign", "action_url": action_url,
    })
    assert response.status_code == 422
    db.refresh(user)
    assert user.credits == 5
    assert db.query(models.CreditLog).filter_by(action="system_gift").count() == 0
    assert db.query(models.ForumNotification).count() == 0


def test_notification_action_url_migration_preserves_existing_notifications():
    import importlib.util
    from pathlib import Path
    from sqlalchemy import create_engine, text
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration_path = Path(__file__).resolve().parents[1] / "alembic/versions/d6a28f7c913e_add_notification_action_url.py"
    spec = importlib.util.spec_from_file_location("notification_link_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE forum_notifications (id TEXT PRIMARY KEY, is_read BOOLEAN)"))
        connection.execute(text("INSERT INTO forum_notifications VALUES ('existing', false)"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert connection.execute(text("SELECT id, is_read, action_url FROM forum_notifications")).one() == ("existing", 0, None)
            migration.downgrade()
            assert connection.execute(text("SELECT * FROM forum_notifications")).one() == ("existing", 0)
    engine.dispose()


def test_gift_credits_to_pro_users_success(client, db):
    # 1. Create admin user
    admin_user = models.User(
        id="ADMIN_GIFT_PRO",
        email="admin-gift-pro@entropydrop.com",
        username="AdminGiftPro",
    )
    db.add(admin_user)

    # 2. Create target users (one pro user, one free user, one expired pro user)
    now = datetime.datetime.now(datetime.timezone.utc)
    pro_user = models.User(
        id="GIFT_PRO_001",
        email="pro1@example.com",
        username="ProOne",
        credits=5,
        pro_level="pro-plus",
        pro_expires_at=now + datetime.timedelta(days=10)
    )
    free_user = models.User(
        id="GIFT_FREE_001",
        email="free1@example.com",
        username="FreeOne",
        credits=10,
        pro_level="free",
        pro_expires_at=None
    )
    expired_pro = models.User(
        id="GIFT_PRO_EXPIRED",
        email="pro_expired@example.com",
        username="ProExpired",
        credits=8,
        pro_level="pro-plus",
        pro_expires_at=now - datetime.timedelta(days=1)
    )
    db.add(pro_user)
    db.add(free_user)
    db.add(expired_pro)
    db.commit()

    # 3. Mock admin override
    def mock_get_current_admin():
        return admin_user
    app.dependency_overrides[get_current_admin] = mock_get_current_admin

    # 4. Attempt validation errors
    # Negative amount
    response = client.post("/skin/api/monitor/gift_pro_users", json={"amount": -5, "message": "Test"})
    assert response.status_code == 400

    # Empty message
    response = client.post("/skin/api/monitor/gift_pro_users", json={"amount": 15, "message": "   "})
    assert response.status_code == 400

    # 5. Execute successful gift request
    response = client.post("/skin/api/monitor/gift_pro_users", json={"amount": 25, "message": "Pro Perks Gift"})
    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert response.json()["gifted_users"] == 1

    # 6. Verify credits updated in database
    db.refresh(pro_user)
    db.refresh(free_user)
    db.refresh(expired_pro)
    assert pro_user.credits == 30
    assert free_user.credits == 10
    assert expired_pro.credits == 8

    # 7. Verify only the active pro user gets a credit log.
    pro_logs = db.query(models.CreditLog).filter(
        models.CreditLog.action == "system_gift",
        models.CreditLog.user_id == pro_user.id
    ).all()
    assert len(pro_logs) == 1
    assert pro_logs[0].amount == 25
    assert pro_logs[0].source == "Pro Perks Gift"

    # 8. Verify notifications created
    notifs = db.query(models.ForumNotification).filter(
        models.ForumNotification.type == "system_gift",
        models.ForumNotification.user_id == pro_user.id
    ).all()
    assert len(notifs) == 1
    assert notifs[0].comment_id == "25"

    # Clean up
    app.dependency_overrides.clear()


def test_get_sking_ddj_generations(client, db):
    # 1. Test unauthorized access
    response = client.get("/skin/api/monitor/sking_ddj_generations")
    assert response.status_code in (401, 403)

    # 2. Setup mock admin user
    admin_user = models.User(
        id="ADMIN_DDJ_TEST",
        email="admin-ddj@entropydrop.com",
        username="DdjAdmin",
    )
    db.add(admin_user)

    # 3. Create mock generation logs
    logs = [
        models.GenerationLog(
            id="LOG_DDJ_001",
            prompt="Prompt 1",
            mode="aigc_image_to_skin",
            status="success",
            model_version="SKING_DDJ_v66",
            source="source/img1.png",
            image_to_skin_edited_result="edited/img1.png",
            result="result/img1.png",
            is_deleted=False,
            created_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
        ),
        models.GenerationLog(
            id="LOG_DDJ_002",
            prompt="Prompt 2",
            mode="aigc_image_to_skin",
            status="failed",
            model_version="SKING_DDJ_v66",
            provider_submission_state="unknown",
            error_msg="provider acceptance is uncertain",
            source="source/img2.png",
            edited_result=None,
            result=None,
            is_deleted=False,
            created_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
        ),
        models.GenerationLog(
            id="LOG_DDJ_003",
            prompt="Prompt 3",
            mode="aigc_text_to_image",
            status="success",
            model_version="sking_v73_flux_4b_000027000",
            source="source/img3.png",
            result="result/img3.png",
            is_deleted=False,
            created_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=2)
        ),
        models.GenerationLog(
            id="LOG_DDJ_004",
            prompt="Prompt 4",
            mode="aigc_image_to_skin",
            status="success",
            model_version="SKING_DDJ_v66",
            source="source/img4.png",
            image_to_skin_edited_result="edited/img4.png",
            result="result/img4.png",
            is_deleted=True,
            created_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=1)
        )
    ]
    db.add_all(logs)
    db.commit()

    # 4. Mock admin override
    app.dependency_overrides[get_current_admin] = lambda: admin_user

    try:
        # 5. Fetch first page
        response = client.get("/skin/api/monitor/sking_ddj_generations?page=1&page_size=1")
        assert response.status_code == 200
        data = response.json()
        assert data["total_count"] == 2
        assert len(data["items"]) == 1
        assert data["items"][0]["id"] == "LOG_DDJ_002"
        assert data["items"][0]["status"] == "failed"
        assert data["items"][0]["provider_submission_state"] == "unknown"
        assert data["items"][0]["error_msg"] == (
            "provider acceptance is uncertain"
        )
        assert data["items"][0]["source_url"] is not None
        assert data["items"][0]["edited_image_url"] is None
        assert data["items"][0]["image_to_skin_edited_image_url"] is None

        # 6. Fetch second page
        response = client.get("/skin/api/monitor/sking_ddj_generations?page=2&page_size=1")
        assert response.status_code == 200
        data = response.json()
        assert len(data["items"]) == 1
        assert data["items"][0]["id"] == "LOG_DDJ_001"
        assert data["items"][0]["edited_image_url"] is None
        assert data["items"][0]["image_to_skin_edited_image_url"] is not None

    finally:
        app.dependency_overrides.clear()


def test_gift_specific_user(client, db):
    # 1. Test unauthorized access
    response = client.post("/skin/api/monitor/gift_specific_user", json={
        "email": "test-gift@entropydrop.com",
        "amount": 25,
        "message": "Compensation"
    })
    assert response.status_code in (401, 403)

    # 2. Setup mock admin and target user
    admin_user = models.User(
        id="ADMIN_GIFT_001",
        email="admin-gift@entropydrop.com",
        username="GiftAdmin",
    )
    target_user = models.User(
        id="TARGET_USER_GIFT",
        email="target-gift@entropydrop.com",
        username="GiftReceiver",
        credits=50
    )
    db.add_all([admin_user, target_user])
    db.commit()

    # 3. Mock admin override
    app.dependency_overrides[get_current_admin] = lambda: admin_user

    try:
        # 4. Test non-existent user
        response = client.post("/skin/api/monitor/gift_specific_user", json={
            "email": "nonexistent@entropydrop.com",
            "amount": 25,
            "message": "Compensation"
        })
        assert response.status_code == 404

        # 5. Test invalid parameters
        response = client.post("/skin/api/monitor/gift_specific_user", json={
            "email": "target-gift@entropydrop.com",
            "amount": -5,
            "message": "Compensation"
        })
        assert response.status_code == 400

        # 6. Test successful gifting
        response = client.post("/skin/api/monitor/gift_specific_user", json={
            "email": "TARGET-GIFT@entropydrop.com",
            "amount": 30,
            "message": "Special Gift Compensation"
        })
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["email"] == "target-gift@entropydrop.com"
        assert data["new_credits"] == 80

        # Verify database state
        db.refresh(target_user)
        assert target_user.credits == 80

        # Verify CreditLog
        credit_logs = db.query(models.CreditLog).filter(models.CreditLog.user_id == target_user.id).all()
        assert len(credit_logs) == 1
        assert credit_logs[0].amount == 30
        assert credit_logs[0].action == "system_gift"
        assert credit_logs[0].source == "Special Gift Compensation"

        # Verify ForumNotification
        notifs = db.query(models.ForumNotification).filter(models.ForumNotification.user_id == target_user.id).all()
        assert len(notifs) == 1
        assert notifs[0].type == "system_gift"
        assert notifs[0].comment_id == "30"

    finally:
        app.dependency_overrides.clear()


def test_model_feedback_stats_requires_admin(client):
    response = client.get("/skin/api/monitor/model-feedback-stats")
    assert response.status_code in (401, 403)


def test_model_feedback_stats_aggregates_per_model_and_filters_days(client, db):
    admin_user = models.User(
        id="ADMIN_FB_STATS01",
        email="admin-fb-stats@entropydrop.com",
        username="FbStatsAdmin",
    )
    db.add(admin_user)

    now = datetime.datetime.now(datetime.timezone.utc)
    logs = [
        # Recent SKING_DDJ_v131 logs (3 days ago)
        models.GenerationLog(
            id="FBLOG_V131_00001",
            mode="aigc_image_to_skin",
            status="success",
            model_version="SKING_DDJ_v131",
            created_at=now - datetime.timedelta(days=3),
        ),
        models.GenerationLog(
            id="FBLOG_V131_00002",
            mode="aigc_image_to_skin",
            status="success",
            model_version="SKING_DDJ_v131",
            created_at=now - datetime.timedelta(days=2),
        ),
        # Older SKING_DDJ_v130 log (20 days ago)
        models.GenerationLog(
            id="FBLOG_V130_00001",
            mode="aigc_image_to_skin",
            status="success",
            model_version="SKING_DDJ_v130",
            created_at=now - datetime.timedelta(days=20),
        ),
        # Legacy aux + .safetensors model combinations (should normalize & merge)
        models.GenerationLog(
            id="FBLOG_V73_000001",
            mode="aigc_text_to_skin",
            status="success",
            model_version="sking_v73_flux_4b_000027000.safetensors",
            aux_model_version="z_image",
            created_at=now - datetime.timedelta(days=40),
        ),
        models.GenerationLog(
            id="FBLOG_V73_000002",
            mode="aigc_text_to_skin",
            status="success",
            model_version="sking_v73_flux_4b_000027000",
            aux_model_version="z_image",
            created_at=now - datetime.timedelta(days=5),
        ),
        # Soft-deleted log must be excluded
        models.GenerationLog(
            id="FBLOG_DELETED_01",
            mode="aigc_image_to_skin",
            status="success",
            model_version="SKING_DDJ_v131",
            is_deleted=True,
            created_at=now - datetime.timedelta(days=1),
        ),
    ]
    db.add_all(logs)
    db.commit()

    app.dependency_overrides[get_current_admin] = lambda: admin_user
    try:
        # Empty feedback state returns nulls for overall rates and empty items
        empty_resp = client.get("/skin/api/monitor/model-feedback-stats")
        assert empty_resp.status_code == 200
        assert empty_resp.headers.get("cache-control") == "no-store"
        empty_data = empty_resp.json()
        assert empty_data["items"] == []
        assert empty_data["summary"] == {
            "model_count": 0,
            "total_count": 0,
            "good_count": 0,
            "bad_count": 0,
            "rated_logs_count": 0,
            "overall_approval_rate": None,
            "overall_flaw_rate": None,
        }

        feedbacks = [
            # SKING_DDJ_v131: 3 good, 1 bad across 2 logs => 75.0% approval
            models.UserFeedback(id="FB_STAT_00000001", log_id="FBLOG_V131_00001", user_id="U1", is_good=True),
            models.UserFeedback(id="FB_STAT_00000002", log_id="FBLOG_V131_00001", user_id="U2", is_good=True),
            models.UserFeedback(id="FB_STAT_00000003", log_id="FBLOG_V131_00002", user_id="U1", is_good=True),
            models.UserFeedback(id="FB_STAT_00000004", log_id="FBLOG_V131_00002", user_id="U3", is_good=False),
            # SKING_DDJ_v130: 1 good, 2 bad across 1 log => 33.33% approval
            models.UserFeedback(id="FB_STAT_00000005", log_id="FBLOG_V130_00001", user_id="U1", is_good=True),
            models.UserFeedback(id="FB_STAT_00000006", log_id="FBLOG_V130_00001", user_id="U2", is_good=False),
            models.UserFeedback(id="FB_STAT_00000007", log_id="FBLOG_V130_00001", user_id="U3", is_good=False),
            # z_image + sking_v73_flux_4b_000027000 (merged): 1 good (40d), 1 bad (5d) => 50.0%
            models.UserFeedback(id="FB_STAT_00000008", log_id="FBLOG_V73_000001", user_id="U1", is_good=True),
            models.UserFeedback(id="FB_STAT_00000009", log_id="FBLOG_V73_000002", user_id="U2", is_good=False),
            # Deleted log feedback (ignored)
            models.UserFeedback(id="FB_STAT_00000010", log_id="FBLOG_DELETED_01", user_id="U1", is_good=False),
        ]
        db.add_all(feedbacks)
        db.commit()

        # All-time aggregation
        all_resp = client.get("/skin/api/monitor/model-feedback-stats")
        assert all_resp.status_code == 200
        all_data = all_resp.json()
        assert all_data["days"] is None
        assert all_data["summary"] == {
            "model_count": 3,
            "total_count": 9,
            "good_count": 5,
            "bad_count": 4,
            "rated_logs_count": 5,
            "overall_approval_rate": 55.56,
            "overall_flaw_rate": 44.44,
        }
        assert [item["model"] for item in all_data["items"]] == [
            "SKING_DDJ_v131",
            "SKING_DDJ_v130",
            "z_image + sking_v73_flux_4b_000027000",
        ]
        v131, v130, v73 = all_data["items"]
        assert v131["good_count"] == 3 and v131["bad_count"] == 1
        assert v131["total_count"] == 4 and v131["rated_logs_count"] == 2
        assert v131["approval_rate"] == 75.0 and v131["flaw_rate"] == 25.0

        assert v130["good_count"] == 1 and v130["bad_count"] == 2
        assert v130["approval_rate"] == 33.33 and v130["flaw_rate"] == 66.67

        assert v73["model_version"] == "sking_v73_flux_4b_000027000"
        assert v73["aux_model_version"] == "z_image"
        assert v73["good_count"] == 1 and v73["bad_count"] == 1
        assert v73["rated_logs_count"] == 2
        assert v73["approval_rate"] == 50.0 and v73["flaw_rate"] == 50.0

        # 7-day window filter (only FBLOG_V131_00001/2 and FBLOG_V73_000002 fall inside)
        week_resp = client.get("/skin/api/monitor/model-feedback-stats?days=7")
        assert week_resp.status_code == 200
        week_data = week_resp.json()
        assert week_data["days"] == 7
        assert week_data["summary"] == {
            "model_count": 2,
            "total_count": 5,
            "good_count": 3,
            "bad_count": 2,
            "rated_logs_count": 3,
            "overall_approval_rate": 60.0,
            "overall_flaw_rate": 40.0,
        }
        assert [item["model"] for item in week_data["items"]] == [
            "SKING_DDJ_v131",
            "z_image + sking_v73_flux_4b_000027000",
        ]
        assert week_data["items"][1]["good_count"] == 0
        assert week_data["items"][1]["bad_count"] == 1
        assert week_data["items"][1]["approval_rate"] == 0.0
        assert week_data["items"][1]["flaw_rate"] == 100.0
    finally:
        app.dependency_overrides.clear()
