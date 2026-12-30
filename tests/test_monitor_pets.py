from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from redis.exceptions import ConnectionError
from rq.serializers import JSONSerializer

from auth import get_current_admin
from main import app
from models import GenerationLog, PetPhotoJob, User
import pet_photo
from routers import monitor

MIDNIGHT = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOW = MIDNIGHT + timedelta(minutes=10)
UNFINISHED = "/api/monitor/unfinished"
CLEAR_FAILURES = "/api/monitor/pet-failures/clear"


def worker(queue, *, busy=False, stale=False):
    job = SimpleNamespace(id="job-id", origin=queue, enqueued_at=NOW, description="private payload")
    return SimpleNamespace(
        name=queue, queue_names=lambda: [queue], get_state=lambda: "busy" if busy else "idle",
        birth_date=NOW, last_heartbeat=NOW - timedelta(minutes=11 if stale else 0),
        get_current_job_id=lambda: job.id if busy else None, get_current_job=lambda: job,
    )


@pytest.fixture
def admin(client, monkeypatch):
    app.dependency_overrides[get_current_admin] = lambda: object()
    monkeypatch.setattr(monitor, "datetime", SimpleNamespace(now=lambda tz: NOW))
    monkeypatch.setattr(pet_photo, "enabled", lambda: True)


@pytest.fixture
def queues(admin, monkeypatch):
    pet_connection = object()
    monkeypatch.setattr(pet_photo, "connection", pet_connection)
    counts = {"queue_image_to_skin": 1, pet_photo.QUEUE: 2, pet_photo.HIGH_QUEUE: 3}

    def queue(name, *, connection, serializer=None):
        if name in (pet_photo.QUEUE, pet_photo.HIGH_QUEUE):
            assert connection is pet_connection and serializer is JSONSerializer
        else:
            assert connection is monitor.redis_conn and serializer is None
        registry = SimpleNamespace(count=0, get_job_count=lambda cleanup: 0 if not cleanup else 99)
        return SimpleNamespace(
            count=counts.get(name, 0), started_job_registry=registry, deferred_job_registry=registry,
            finished_job_registry=registry, failed_job_registry=registry, scheduled_job_registry=registry,
        )

    def workers(*, connection, serializer=None):
        if connection is pet_connection:
            assert serializer is JSONSerializer
            return [worker(pet_photo.HIGH_QUEUE, busy=True), worker(pet_photo.QUEUE, stale=True),
                    worker("unrelated")]
        assert connection is monitor.redis_conn and serializer is None
        return [worker("queue_image_to_skin")]

    monkeypatch.setattr(monitor, "Queue", Mock(side_effect=queue))
    monkeypatch.setattr(monitor.Worker, "all", Mock(side_effect=workers))


@pytest.fixture
def tasks(admin, db):
    def pet(job_id, status, created, **fields):
        return PetPhotoJob(
            id=job_id, user_id="owner123", request_id="private-" + job_id,
            license="cc-by-nc-4.0", pro_priority=False, credits_charged=5,
            status=status, created_at=created, **fields,
        )

    week_start = MIDNIGHT - timedelta(days=6)
    db.add(User(id="owner123", email="poppy@example.com", username="Piper"))
    db.flush()
    db.add_all([
        pet("outside", "completed", week_start - timedelta(microseconds=1)),
        pet("oldest", "completed", week_start),
        pet("done", "completed", MIDNIGHT - timedelta(microseconds=1)),
        pet("active", "processing", MIDNIGHT - timedelta(hours=1)),
        pet("collision", "failed", MIDNIGHT, credits_refunded=True, error="not_a_single_pet",
            finished_at=NOW, result={"config": "private-design"}),
        pet("queued", "pending", MIDNIGHT + timedelta(minutes=2)),
        GenerationLog(id="collision", mode="aigc_image_to_skin", status="failed", created_at=MIDNIGHT),
        GenerationLog(id="skin", mode="aigc_text_to_skin", status="processing_skin",
                      created_at=NOW, is_pro=True),
        GenerationLog(id="deleted", mode="aigc_image_to_skin", status="failed",
                      created_at=week_start, is_deleted=True),
    ])
    db.commit()


def test_stats_merge_pet_queues_and_workers(client, queues):
    response = client.get("/api/monitor/stats")
    assert response.status_code == 200
    data = response.json()
    assert data["pet_queue_available"] is True
    assert data["queue_stats"][pet_photo.QUEUE]["count"] == 2
    assert data["queue_stats"][pet_photo.HIGH_QUEUE]["started_count"] == 1
    assert data["summary"]["total_queued_tasks"] == 6
    assert data["summary"]["total_processing_tasks"] == 1
    assert data["summary"]["total_workers"] == 2
    assert data["summary"]["idle_workers"] == data["summary"]["busy_workers"] == 1
    assert len(data["workers"]) == 3
    assert "private payload" not in response.text


@pytest.mark.parametrize("enabled", [True, False])
def test_stats_preserve_history_without_pet_queue(client, queues, tasks, monkeypatch, enabled):
    monkeypatch.setattr(pet_photo, "enabled", lambda: enabled)
    monitor.Worker.all.side_effect = [[worker("queue_image_to_skin")], ConnectionError()]
    response = client.get("/api/monitor/stats")
    assert response.status_code == 200
    data = response.json()
    assert data["pet_queue_available"] is (False if enabled else None)
    assert len(data["queue_stats"]) == 6
    assert data["summary"]["total_queued_tasks"] == data["summary"]["total_workers"] == 1
    days, hours = data["history"], data["history_24h"]
    assert [d["date"] for d in days[-2:]] == ["12-31", "01-01"]
    assert [h["time"] for h in hours[-2:]] == ["23:00", "00:00"]
    for rows in (days, hours):
        assert rows[-1]["gen_regular"] == rows[-1]["gen_pro"] == 1
        assert [r["gen_pet"] for r in rows[-2:]] == ([2, 2] if enabled else [0, 0])
    assert sum(d["gen_pet"] for d in days) == (5 if enabled else 0)
    if not enabled:
        assert monitor.Queue.call_count == 6
        assert monitor.Worker.all.call_count == 1
        assert client.get(UNFINISHED).json()["counts"] == {"skin": 2, "pet": 0}


def test_unfinished_pages_and_filters_use_one_order_across_kinds(client, tasks):
    first = client.get(UNFINISHED + "?page_size=3").json()
    last = client.get(UNFINISHED + "?page_size=3&page=99").json()
    assert first["counts"] == {"skin": 2, "pet": 3}
    assert first["total_count"] == 5
    assert last["page"] == first["total_pages"] == 2
    assert [(t["kind"], t["id"]) for t in first["items"] + last["items"]] == [
        ("skin", "skin"), ("pet", "queued"), ("pet", "collision"),
        ("skin", "collision"), ("pet", "active"),
    ]
    for kind, count in first["counts"].items():
        page = client.get(UNFINISHED, params={"kind": kind}).json()
        assert page["counts"] == first["counts"]
        assert page["total_count"] == len(page["items"]) == count
        assert all(t["kind"] == kind for t in page["items"])
    assert client.get(UNFINISHED + "?kind=invalid").status_code == 422


def test_pet_receipt_exposes_only_masked_operational_data(client, tasks):
    response = client.get(UNFINISHED + "?kind=pet")
    assert "private-" not in response.text
    assert "owner123" not in response.text
    queued, failed, active = response.json()["items"]
    assert (queued["status"], failed["status"], active["status"]) == ("pending", "failed", "processing")
    assert not {"request_id", "result", "is_public", "license"}.intersection(failed)
    assert failed["user_id"] == "owne***"
    assert failed["user_email"] == "p***y@example.com"
    assert failed["user_username"] == "P***r"
    assert failed["mode"] == "image_to_pet" and failed["prompt"] is None
    assert failed["error_msg"] == "not_a_single_pet"
    assert failed["credits_charged"] == 5 and failed["credits_refunded"] is True
    assert failed["created_at"] == MIDNIGHT.isoformat()
    assert failed["finished_at"] == NOW.isoformat()


def test_failed_skin_cleanup_preserves_pet_receipt_with_same_id(client, db, tasks, withdrawal_storage, monkeypatch):
    monkeypatch.setattr("routers.generate.cancel_generation_jobs", Mock())
    response = client.delete("/api/monitor/failed-tasks")
    assert response.json()["deleted_count"] == 1
    assert db.get(GenerationLog, "collision").is_deleted
    assert db.get(PetPhotoJob, "collision").credits_refunded
    assert client.get(UNFINISHED).json()["counts"] == {"skin": 1, "pet": 3}


def test_clear_one_pet_failure_only_hides_settled_receipt_from_monitor(client, db, tasks):
    receipt = db.get(PetPhotoJob, "collision")
    receipt.monitor_failure = "pet_model_unavailable"
    receipt.error = "generation_failed"
    db.commit()
    data = client.get(UNFINISHED + "?kind=pet").json()
    queued, failed, active = data["items"]
    assert failed["error_msg"] == "pet_model_unavailable"
    assert failed["can_clear_pet_failure"] and data["clearable_pet_failures"] == 1
    assert not queued["can_clear_pet_failure"] and not active["can_clear_pet_failure"]
    before = pet_photo._describe(receipt)
    assert before["error"] == "generation_failed" and "monitor_failure" not in before
    for job_id, count in [("queued", 0), ("active", 0), ("done", 0), ("collision", 1), ("collision", 0)]:
        assert client.post(CLEAR_FAILURES, json={"job_id": job_id}).json() == {"cleared_count": count}
    assert client.get(UNFINISHED).json()["counts"] == {"skin": 2, "pet": 2}
    assert not db.get(GenerationLog, "collision").is_deleted
    assert receipt.monitor_cleared_at and pet_photo._describe(receipt) == before
    assert sum(d["gen_pet"] for d in monitor._generation_history(db, NOW, True)[0].values()) == 5


def test_pet_batch_respects_snapshot_and_unresolved_refunds(client, db, tasks, monkeypatch):
    for job_id, charged in [("unresolved", 5), ("free", 0)]:
        db.add(PetPhotoJob(
            id=job_id, user_id="owner123", request_id="private-" + job_id,
            license="cc-by-nc-4.0", pro_priority=False, credits_charged=charged,
            status="failed", credits_refunded=False, created_at=MIDNIGHT, finished_at=NOW,
        ))
    db.commit()
    data = client.get(UNFINISHED + "?page_size=1").json()
    assert data["snapshot_time"] == NOW.isoformat()
    assert data["clearable_pet_failures"] == 2
    active = db.get(PetPhotoJob, "active")
    active.status, active.credits_refunded, active.finished_at = "failed", True, NOW + timedelta(seconds=1)
    db.commit()
    monkeypatch.setattr(monitor, "datetime", SimpleNamespace(now=lambda tz: NOW + timedelta(seconds=3)))
    payload = {"through": data["snapshot_time"]}
    assert client.post(CLEAR_FAILURES, json=payload).json() == {"cleared_count": 2}
    assert client.post(CLEAR_FAILURES, json=payload).json() == {"cleared_count": 0}
    assert client.post(CLEAR_FAILURES, json={"job_id": "unresolved"}).json() == {"cleared_count": 0}
    remaining = client.get(UNFINISHED + "?kind=pet").json()
    assert remaining["clearable_pet_failures"] == 1
    assert remaining["counts"] == {"skin": 2, "pet": 3}
    assert {item["id"] for item in remaining["items"]} == {"unresolved", "queued", "active"}


def test_clear_pet_failures_requires_admin(client):
    assert client.post(CLEAR_FAILURES, json={"job_id": "collision"}).status_code in (401, 403)


def test_pet_failure_clear_rejects_missing_or_ambiguous_target(client, tasks, monkeypatch):
    for payload in [{}, {"job_id": ""}, {"through": "2026-01-01"}, {"job_id": "x", "through": NOW.isoformat()}]:
        assert client.post(CLEAR_FAILURES, json=payload).status_code == 422
    assert client.get(UNFINISHED).json()["clearable_pet_failures"] == 1
    monkeypatch.setattr(pet_photo, "enabled", lambda: False)
    assert client.post(CLEAR_FAILURES, json={"job_id": "collision"}).status_code == 404
