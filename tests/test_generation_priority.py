"""Use a private Redis process to exercise real RQ/Lua concurrency semantics."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import shutil
import subprocess
import threading
import time

import pytest
from redis import Redis, ConnectionError
from rq import Queue, Retry
from rq.job import Job

import auth
import generation_priority as priority
import models
from main import app
from routers import generate, order
from stripe_fixtures import paid_intent


@pytest.fixture(scope="module")
def redis_server():
    executable = shutil.which("redis-server")
    if not executable:
        pytest.skip("redis-server is required for RQ promotion integration tests")
    # macOS limits Unix socket paths to 104 bytes.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="pro-rq-", dir="/tmp") as directory:
        socket = str(Path(directory) / "redis.sock")
        process = subprocess.Popen(
            [executable, "--port", "0", "--unixsocket", socket, "--save", "", "--appendonly", "no"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        connection = Redis(unix_socket_path=socket)
        try:
            for _ in range(100):
                if process.poll() is not None:
                    pytest.fail(process.stdout.read().decode())
                try:
                    if connection.ping():
                        break
                except ConnectionError:
                    time.sleep(0.02)
            else:
                pytest.fail("Private Redis did not start")
            yield connection
        finally:
            connection.close()
            process.terminate()
            process.wait(timeout=5)
            process.stdout.close()


@pytest.fixture
def redis_conn(redis_server, monkeypatch):
    redis_server.flushdb()
    monkeypatch.setattr(priority, "redis_conn", redis_server)
    monkeypatch.setattr(generate, "redis_conn", redis_server)
    return redis_server


def queued(connection, log_id, stage="text_to_image", high=False):
    queue = Queue(("high_" if high else "") + priority.STAGE_QUEUES[stage], connection=connection)
    return queue.enqueue(
        "worker_tasks.task_text_to_image", args=(log_id, True, "prompt"),
        job_id=f"generation_{log_id}_{stage}", retry=Retry(max=5, interval=30),
        job_timeout=400,
    )


def test_move_preserves_job_and_appends_once(redis_conn):
    existing = queued(redis_conn, "existing", high=True)
    job = queued(redis_conn, "skin")
    original = redis_conn.hgetall(job.key)
    for _ in range(3):
        priority.promote_job(redis_conn, "skin", job.id, "queue_text_to_image")
    assert redis_conn.lrange("rq:queue:queue_text_to_image", 0, -1) == []
    assert redis_conn.lrange("rq:queue:high_queue_text_to_image", 0, -1) == [existing.id.encode(), job.id.encode()]
    assert redis_conn.hgetall(job.key) == {**original, b"origin": b"high_queue_text_to_image"}
    assert Job.fetch(job.id, connection=redis_conn).args == job.args
    assert redis_conn.sismember("rq:queues", "rq:queue:high_queue_text_to_image")


@pytest.mark.parametrize("intermediate", [False, True])
def test_dequeued_job_is_not_recreated_even_before_started(redis_conn, intermediate):
    job = queued(redis_conn, "taken")
    source = "rq:queue:queue_text_to_image"
    if intermediate:
        redis_conn.lmove(source, source + ":intermediate")
    else:
        redis_conn.lpop(source)
    assert job.get_status(refresh=True) == "queued"
    assert priority.promote_job(redis_conn, "taken", job.id, "queue_text_to_image") == 0
    assert redis_conn.llen("rq:queue:high_queue_text_to_image") == 0
    assert redis_conn.hget(job.key, "origin") == b"queue_text_to_image"


@pytest.mark.parametrize("status", ["started", "scheduled", "deferred", "finished", "failed", "canceled", "stopped"])
def test_nonqueued_jobs_are_not_moved(redis_conn, status):
    job = queued(redis_conn, "other-state")
    redis_conn.hset(job.key, "status", status)
    assert priority.promote_job(redis_conn, "other-state", job.id, "queue_text_to_image") == 0
    assert redis_conn.lrange("rq:queue:queue_text_to_image", 0, -1) == [job.id.encode()]


def test_cancelled_generation_is_not_promoted(redis_conn):
    job = queued(redis_conn, "cancelled")
    redis_conn.set("generation:cancelled:cancelled", "1")
    assert priority.promote_job(redis_conn, "cancelled", job.id, "queue_text_to_image") == 0
    assert redis_conn.hget(job.key, "origin") == b"queue_text_to_image"


def test_concurrent_pop_and_promotion_produce_one_delivery(redis_conn):
    with ThreadPoolExecutor(max_workers=2) as pool:
        for i in range(60):
            log_id = f"race-{i}"
            job = queued(redis_conn, log_id)
            barrier = threading.Barrier(2)

            def promote():
                barrier.wait(timeout=3)
                return priority.promote_job(redis_conn, log_id, job.id, "queue_text_to_image")

            def consume():
                barrier.wait(timeout=3)
                return redis_conn.blpop(["rq:queue:high_queue_text_to_image", "rq:queue:queue_text_to_image"], timeout=1)

            move, pop = pool.submit(promote), pool.submit(consume)
            move.result(timeout=3)
            key, received = pop.result(timeout=3)
            assert received == job.id.encode()
            assert redis_conn.hget(job.key, "origin") == key.removeprefix(b"rq:queue:")
            assert redis_conn.llen("rq:queue:queue_text_to_image") == 0
            assert redis_conn.llen("rq:queue:high_queue_text_to_image") == 0


@pytest.fixture
def subscriber(db, client, monkeypatch):
    user = models.User(id="priority-owner", email="priority@example.test", pro_level="free", credits=12)
    db.add(user)
    db.commit()
    app.dependency_overrides[auth.get_current_user] = lambda: user
    sig_material = "_".join(["whsec", "priority"])
    monkeypatch.setattr("routers.webhooks.settings.STRIPE_WEBHOOK_SECRET", sig_material)
    paid_ts = int((datetime.now(timezone.utc) - timedelta(minutes=1)).timestamp())
    session_obj = {
        "id": "cs_priority_pass",
        "mode": "payment",
        "status": "complete",
        "payment_status": "paid",
        "currency": "usd",
        "amount_total": 800,
        "created": paid_ts,
        "customer": "cus_priority",
        "metadata": {
            "kind": "pro_pass",
            "user_id": user.id,
            "tier": "pro_plus",
            "pro_level": "pro-plus",
            "duration_days": "31",
            "cycles": "1",
            "amount_cents": "800",
        },
        "payment_intent": paid_intent("pi_priority", "ch_priority", 800, created=paid_ts),
    }
    monkeypatch.setattr(order, "get_stripe_checkout_session_api", lambda *a, **kw: session_obj)
    monkeypatch.setattr("payment_utils.get_stripe_checkout_session_api", lambda *a, **kw: session_obj)
    monkeypatch.setattr("payment_utils.verify_stripe_webhook_signature", lambda *args: True)
    return user, session_obj


def generation(db, user, **kwargs):
    values = {"id": "priority-skin", "user_id": user.id, "mode": "aigc_text_to_skin", "status": "pending",
              "is_pro": False, "license": "cc-by-nc-4.0", "credits_charged": 3, "is_public": True}
    values.update(kwargs)
    log = models.GenerationLog(**values)
    db.add(log)
    db.commit()
    return log


def activate(client):
    return client.post("/skin/api/orders/subscription/activate", json={"session_id": "cs_priority_pass"})


@pytest.mark.parametrize("webhook_first", [False, True])
def test_paid_subscription_upgrades_queue_without_changing_rights_or_charges(client, db, subscriber, redis_conn, webhook_first):
    user, session_obj = subscriber
    def send_sale(c):
        return c.post("/skin/api/webhooks/stripe", json={
            "id": "evt_priority_pass",
            "type": "checkout.session.completed",
            "data": {"object": session_obj},
        })
    log = generation(db, user)
    granted_at = log.license_granted_at
    job = queued(redis_conn, log.id)
    for request in ([send_sale, activate, send_sale, activate] if webhook_first else [activate, send_sale, activate, send_sale]):
        assert request(client).status_code == 200
    db.refresh(log)
    db.refresh(user)
    assert log.pro_priority is True
    assert log.is_pro is False and log.license == "cc-by-nc-4.0"
    assert log.license_granted_at == granted_at
    assert log.credits_charged == 3 and not log.credits_refunded
    assert user.credits == 12 + 100
    assert db.query(models.CreditLog).count() == 1
    assert redis_conn.lrange("rq:queue:high_queue_text_to_image", 0, -1) == [job.id.encode()]
    history = client.get("/skin/api/history").json()
    assert history["items"][0]["pro_priority"] is True
    assert history["items"][0]["is_pro"] is False


@pytest.mark.parametrize("unpaid", [True, False])
def test_unpaid_or_foreign_subscription_cannot_promote(client, db, subscriber, redis_conn, unpaid):
    user, subscription = subscriber
    log = generation(db, user)
    job = queued(redis_conn, log.id)
    if unpaid:
        subscription["payment_status"] = "unpaid"
    else:
        subscription["metadata"]["user_id"] = "another-user"
    assert activate(client).status_code == (409 if unpaid else 403)
    db.refresh(log)
    assert not log.pro_priority
    assert redis_conn.lrange("rq:queue:queue_text_to_image", 0, -1) == [job.id.encode()]
    assert not redis_conn.exists(f"generation:pro_priority:{log.id}")


def test_grant_excludes_terminal_deleted_withdrawn_and_foreign_logs(client, db, subscriber, redis_conn):
    user, _ = subscriber
    untouched = [
        generation(db, user, id="done", status="success"),
        generation(db, user, id="failed", status="failed"),
        generation(db, user, id="deleted", is_deleted=True),
        generation(db, user, id="withdrawing", withdrawal={"action": "delete"}),
        generation(db, user, id="foreign", user_id="someone-else"),
    ]
    running = generation(db, user, id="running", status="processing")
    job = queued(redis_conn, running.id)
    redis_conn.lpop("rq:queue:queue_text_to_image")
    assert activate(client).status_code == 200
    for log in untouched:
        db.refresh(log)
        assert not log.pro_priority
        assert not redis_conn.exists(f"generation:pro_priority:{log.id}")
    db.refresh(running)
    assert running.pro_priority  # The next stage is eligible.
    assert redis_conn.hget(job.key, "origin") == b"queue_text_to_image"
    assert redis_conn.llen("rq:queue:high_queue_text_to_image") == 0


def test_redis_outage_does_not_fail_payment_and_reconciliation_repairs_it(client, db, subscriber, redis_conn, monkeypatch):
    from conftest import TestingSessionLocal
    user, _ = subscriber
    log = generation(db, user)
    job = queued(redis_conn, log.id)
    with monkeypatch.context() as patch:
        patch.setattr(redis_conn, "set", lambda *a, **kw: (_ for _ in ()).throw(ConnectionError("unavailable")))
        assert activate(client).status_code == 200
    db.refresh(log)
    assert log.pro_priority
    assert redis_conn.hget(job.key, "origin") == b"queue_text_to_image"
    monkeypatch.setattr(priority, "SessionLocal", TestingSessionLocal)
    priority.reconcile_pro_priority()
    assert redis_conn.hget(job.key, "origin") == b"high_queue_text_to_image"
    # An upgraded task keeps its priority across recovery and subscription expiry.
    user.pro_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    redis_conn.delete(f"generation:pro_priority:{log.id}")
    priority.reconcile_pro_priority()
    assert redis_conn.get(f"generation:pro_priority:{log.id}") == b"1"
    assert generate.generation_queue_prefix(log, False) == "high_"


def test_reconcile_covers_preexisting_subscription_and_late_enqueue(db, subscriber, redis_conn, monkeypatch):
    from conftest import TestingSessionLocal
    user, _ = subscriber
    user.pro_level = "pro-plus"
    user.pro_expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    log = generation(db, user)
    monkeypatch.setattr(priority, "SessionLocal", TestingSessionLocal)
    priority.reconcile_pro_priority()  # No RQ job yet.
    job = queued(redis_conn, log.id)
    priority.reconcile_pro_priority()
    db.refresh(log)
    assert log.pro_priority
    assert redis_conn.hget(job.key, "origin") == b"high_queue_text_to_image"


def test_poll_and_retry_keep_schedule_and_promote_when_due(db, subscriber, redis_conn):
    user, _ = subscriber
    log = generation(db, user, pro_priority=True, status="processing")
    queue = Queue("queue_real_to_render", connection=redis_conn)
    delayed = queue.enqueue_in(timedelta(seconds=60), "tasks.poll_real_to_render", args=(log.id,),
                               job_id=f"real_to_render_poll_{log.id}_1")
    retry = queue.enqueue_in(timedelta(seconds=30), "tasks.submit_real_to_render", args=(log.id,),
                             job_id=f"generation_{log.id}_real_to_render")
    before = redis_conn.zrange(queue.scheduled_job_registry.key, 0, -1, withscores=True)
    priority.sync_pro_priority(db)
    assert redis_conn.zrange(queue.scheduled_job_registry.key, 0, -1, withscores=True) == before
    assert delayed.get_status(refresh=True) == "scheduled"
    # Emulate RQ scheduling the same existing jobs when their delay elapses.
    for job in (delayed, retry):
        queue.scheduled_job_registry.remove(job)
        queue.enqueue_job(job)
    priority.sync_pro_priority(db)
    assert set(redis_conn.lrange("rq:queue:high_queue_real_to_render", 0, -1)) == {delayed.id.encode(), retry.id.encode()}


def test_queue_position_uses_actual_priority_and_migration_tail(db, subscriber, redis_conn):
    user, _ = subscriber
    log = generation(db, user, pro_priority=True)
    queued(redis_conn, "normal-ahead")
    queued(redis_conn, log.id)
    queued(redis_conn, "pro-ahead", high=True)
    assert generate.get_queue_position(db, log.id) == 2
    priority.sync_pro_priority(db)
    assert generate.get_queue_position(db, log.id) == 1
    redis_conn.lpop("rq:queue:high_queue_text_to_image")
    assert generate.get_queue_position(db, log.id) == 0


def test_sking_ddj_task_group_queue_position_counts_stage2_ahead_of_stage1(db, subscriber, redis_conn):
    user, _ = subscriber
    log = generation(
        db,
        user,
        id="ddj-target",
        mode="aigc_image_to_skin",
        model_version="SKING_DDJ_v131",
        status="pending",
        pro_priority=True,
    )
    # 1 Pro UV + 1 Normal UV waiting in Stage 2, plus 1 Pro + 1 Normal ahead in Stage 1.
    queued(redis_conn, "uv-pro", stage="render_to_uv", high=True)
    queued(redis_conn, "uv-normal", stage="render_to_uv", high=False)
    queued(redis_conn, "r2r-pro-ahead", stage="real_to_render", high=True)
    queued(redis_conn, "r2r-normal-ahead", stage="real_to_render", high=False)
    queued(redis_conn, log.id, stage="real_to_render", high=False)

    # Ahead of ddj-target (currently in normal Stage 1): 2 UV + 1 Pro R2R + 1 Normal R2R = 4.
    assert generate.get_queue_position(db, log.id) == 4

    # Pro promotion moves ddj-target into high_queue_real_to_render behind 2 UV + 1 Pro R2R = 3.
    priority.sync_pro_priority(db)
    assert generate.get_queue_position(db, log.id) == 3

    # Draining Stage 2 reduces Stage 1 queue position accurately.
    redis_conn.lpop("rq:queue:high_queue_render_to_uv")
    redis_conn.lpop("rq:queue:queue_render_to_uv")
    assert generate.get_queue_position(db, log.id) == 1

    # Once popped for execution, queue_position becomes 0.
    redis_conn.lpop("rq:queue:high_queue_real_to_render")
    redis_conn.lpop("rq:queue:high_queue_real_to_render")
    assert generate.get_queue_position(db, log.id) == 0


def test_real_to_render_enqueue_uses_task_group_timeout(db, subscriber, redis_conn):
    user, _ = subscriber
    log = generation(
        db,
        user,
        id="ddj-timeout",
        mode="aigc_image_to_skin",
        model_version="SKING_DDJ_v131",
        source="uploads/ddj-timeout.png",
        provider_task_id="prov-1",
    )
    job = generate.enqueue_real_to_render_task(log, is_pro_active=False, content_type="image/png")
    assert job.timeout == generate.REAL_TO_RENDER_JOB_TIMEOUT_SECONDS
    assert job.timeout >= 3600

    resume_job = generate.enqueue_real_to_render_resume_task(log, is_pro_active=True)
    assert resume_job.timeout == generate.REAL_TO_RENDER_JOB_TIMEOUT_SECONDS
    assert resume_job.timeout >= 3600


def test_subscription_order_grants_priority_in_same_transaction(db, subscriber):
    user, _ = subscriber
    log = generation(db, user)
    payment = models.Order(id="one-off", user_id=user.id, order_type="subscription", price=20, total_price=20)
    db.add_all([payment, models.OrderItem(order_id=payment.id, model_type="pro-plus", price=20)])
    db.commit()
    order._activate_order_benefits(payment, db, user)
    db.flush()
    assert log.pro_priority
    db.rollback()
    db.refresh(log)
    assert not log.pro_priority


def test_migration_backfills_only_priority_and_preserves_snapshots():
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path = Path(__file__).parents[1] / "alembic/versions/c82e7a4d901b_add_generation_pro_priority.py"
    spec = importlib.util.spec_from_file_location("priority_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with sa.create_engine("sqlite://").begin() as connection:
        connection.exec_driver_sql("CREATE TABLE generation_logs (id text, is_pro boolean, license text)")
        connection.exec_driver_sql("INSERT INTO generation_logs VALUES ('free', false, 'cc-by-nc-4.0'), ('pro', true, 'commercial')")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert connection.exec_driver_sql("SELECT id, is_pro, license, pro_priority FROM generation_logs ORDER BY id").all() == [
                ("free", 0, "cc-by-nc-4.0", 0), ("pro", 1, "commercial", 1),
            ]
            migration.downgrade()


def test_v137_dedicated_queues_keep_repair_and_poll_identity(db, subscriber, redis_conn):
    from pipeline_registry import SKING_DDJ_V137, V137_RENDER, V137_REPAIR
    user, _ = subscriber
    log = generation(
        db, user, id="v137-private-queue", mode="aigc_image_to_skin",
        model_version=SKING_DDJ_V137, source="uploads/seed.png", seed=0,
        provider_task_id="accepted", image_to_skin_edited_result="test/edited.png",
    )
    redis_conn.rpush("rq:queue:queue_real_to_render", "unrelated-v131")
    job = generate.enqueue_real_to_render_task(log, False, "image/png")
    assert job.origin == V137_RENDER
    assert job.args[5] == job.args[6]["provider_model"] == SKING_DDJ_V137
    assert job.args[6]["seed"] == 0
    assert job.args[6]["dense_uv_checkpoint_file"] == "SKING_DDJ_v131/parser.pt"
    assert generate.get_queue_position(db, log.id) == 0
    resume = generate.enqueue_real_to_render_resume_task(log, False)
    assert resume.origin == V137_RENDER and resume.args[6] == SKING_DDJ_V137
    assert resume.args[7] == job.args[6]
    repair = generate.enqueue_render_to_uv_task(log, False)
    assert repair.origin == V137_REPAIR
    assert repair.args[4:] == (SKING_DDJ_V137, "SKING_DDJ_v131/parser.pt", "SKING_DDJ_v131/mappings")
    poll = Queue(V137_RENDER, connection=redis_conn).enqueue(
        "tasks.poll_real_to_render", args=(log.id,), job_id=f"real_to_render_poll_{log.id}_1"
    )
    log.pro_priority = True
    db.commit()
    priority.sync_pro_priority(db)
    for record in (job, resume, repair, poll):
        assert redis_conn.hget(record.key, "origin") == f"high_{record.origin}".encode()
    assert redis_conn.lrange("rq:queue:queue_real_to_render", 0, -1) == [b"unrelated-v131"]
    assert not generate.apply_generation_result_update(log, {"model_version": "SKING_DDJ_v131", "status": "success"})
    assert generate.apply_generation_result_update(log, {"model_version": SKING_DDJ_V137, "status": "success",
                                                         "result": "generations/ok.png"})


def test_worker_stage_clock_is_opt_in_monotonic_and_temporary(redis_conn, monkeypatch):
    import generation_timing as timing
    monkeypatch.setattr(timing, "_cache", redis_conn)
    job = "sample"
    key = timing._key(job)
    # Neither an old client nor a retried receipt can start a clock.
    timing.mark(job, "processing")
    assert not redis_conn.exists(key)

    timing.mark(job, "queued")
    timing.mark(job, "processing")
    original = redis_conn.hget(key, "processing")
    time.sleep(0.01)
    timing.mark(job, "processing")
    assert original and original == redis_conn.hget(key, "processing")
    assert 0 < redis_conn.ttl(key) <= 7200
    assert timing.read([job]) == {}
    for phase in ("pending_skin", "processing_skin", "success"):
        timing.mark(job, phase)
    assert timing.read(["no-such-job", job]) == {
        job: {"queue_wait": "lt1", "processing": "lt1", "poll_delay": "lt1"}
    }
    redis_conn.delete(key)
    timing.mark(job, "success")
    assert timing.read([job]) == {}
    assert not redis_conn.exists(key)


@pytest.mark.parametrize("mode,aux,stage,folder", [
    ("aigc_text_to_skin", "z_image", "text_to_image", "text_to_image_intermediate"),
    ("aigc_image_edit_to_skin", "flux_4b", "image_edit", "image_edit"),
])
def test_q8_worker_handoff_recovery_and_cancellation(
    db, subscriber, redis_conn, monkeypatch, mode, aux, stage, folder
):
    """Recover each paid stage from SQL with the admission gate closed."""
    from conftest import TestingSessionLocal
    from pipeline_registry import SKING_DDJ_V137, V137_RENDER, V137_REPAIR

    user, _ = subscriber
    monkeypatch.setattr(generate, "SessionLocal", TestingSessionLocal)
    source = "uploads/example.png" if stage == "image_edit" else None
    log = generation(
        db, user, id="example", mode=mode, model_version=SKING_DDJ_V137,
        aux_model_version=aux, source=source, seed=0, prompt="private prompt", is_public=False,
        provider_submission_state="not_started", created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    log_id = log.id
    queue = Queue(priority.STAGE_QUEUES[stage], connection=redis_conn)
    queued(redis_conn, "ahead", stage=stage, high=True)
    generate.re_enqueue_if_missing()
    generate.re_enqueue_if_missing()
    assert queue.job_ids == [f"generation_{log_id}_{stage}"]
    job = queue.jobs[0]
    assert job.func_name == "q8_tasks.prepare_skin"
    assert job.args == (log_id, False, mode, source, "private prompt", 0, V137_RENDER,
                        generate.real_to_render_task_payload(log))
    assert "private prompt" not in job.description and "uploads" not in job.description
    assert generate.get_queue_position(db, log_id) == 1
    job.delete()
    log = db.get(models.GenerationLog, log_id)
    log.pro_priority = True
    intermediate = f"{folder}/{log_id}.jpg"
    assert generate.apply_generation_result_update(log, {
        "stage": stage, "status": "processing", "edited_result": intermediate,
    })
    assert not generate.apply_generation_result_update(log, {"stage": stage, "status": "failed"})
    db.commit()

    generate.re_enqueue_if_missing()
    render = Queue("high_" + V137_RENDER, connection=redis_conn)
    job, = render.jobs
    assert job.func_name == "tasks.submit_real_to_render"
    assert job.args[2:5] == (intermediate, "image/jpeg", "high_")
    repair = Queue("high_" + V137_REPAIR, connection=redis_conn)
    repair.enqueue("worker_tasks.task_render_to_uv", args=("queued-uv",))
    assert generate.get_queue_position(db, log_id) == 1
    job.delete()
    log = db.get(models.GenerationLog, log_id)
    log.provider_task_id = "accepted"
    log.provider_submission_state = "accepted"
    db.commit()
    generate.re_enqueue_if_missing()
    resume, = render.jobs
    assert resume.func_name == "tasks.resume_real_to_render"
    assert resume.args[2:6] == (intermediate, "image/jpeg", "high_", "accepted")
    resume.delete()
    log = db.get(models.GenerationLog, log_id)
    assert generate.apply_generation_result_update(log, {
        "stage": "real_to_render", "status": "pending_skin", "image_to_skin_edited_result": "render.png",
    })
    assert (log.source, log.edited_result) == (source, intermediate)
    db.commit()
    generate.re_enqueue_if_missing()
    uv = repair.jobs[-1]
    assert uv.args[0] == log_id and "render.png" in uv.args
    assert uv.id in generate.cancel_generation_jobs(log_id)
    generate.re_enqueue_if_missing()
    assert uv.id not in repair.job_ids
    assert not render.job_ids and not queue.job_ids


@pytest.mark.parametrize("marker", ["sent", "failed"])
def test_q8_missing_result_recovers_from_atomic_worker_marker(db, subscriber, redis_conn, monkeypatch, marker):
    from conftest import TestingSessionLocal
    from pipeline_registry import SKING_DDJ_V137, V137_RENDER

    user, _ = subscriber
    monkeypatch.setattr(generate, "SessionLocal", TestingSessionLocal)
    log = generation(
        db, user, id="receipt", mode="aigc_text_to_skin", model_version=SKING_DDJ_V137,
        aux_model_version="z_image", seed=5, prompt="robot", provider_submission_state="not_started",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    redis_conn.set("generation:q8:done:receipt", marker, ex=604800)
    generate.re_enqueue_if_missing()
    generate.re_enqueue_if_missing()
    db.refresh(log)
    assert not Queue("queue_text_to_image", connection=redis_conn).job_ids
    render = Queue(V137_RENDER, connection=redis_conn)
    if marker == "sent":
        assert log.status == "processing" and log.edited_result == "text_to_image_intermediate/receipt.jpg"
        job, = render.jobs
        assert job.args[2:4] == (log.edited_result, "image/jpeg")
        assert not log.credits_refunded
    else:
        assert not render.job_ids
        assert log.status == "failed" and log.credits_refunded
        assert db.query(models.CreditLog).one().amount == log.credits_charged
