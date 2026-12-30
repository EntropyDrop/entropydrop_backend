"""Targeted regression tests for BE-CORE-1..15, BE-BG-1 (core), and CONTRACT-6."""
import asyncio
import datetime
import io
import json
import os
import re
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import jwt
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request
from starlette.responses import JSONResponse

import account_deletion
import auth
import backend_utils
import background_service
import config
import models
import rate_limit
import routers.collections
import routers.forum
import routers.generate
import routers.monitor
import skin_withdrawal
from main import app
from pipeline_registry import SKING_DDJ_V131, SKING_DDJ_V137
from space import proxy as space_proxy


# ---------------------------------------------------------------------------
# BE-CORE-1: Space proxy path traversal & account-owned prefix 405
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path,raw_path",
    [
        ("/space/../internal/space/identity", b"/space/%2e%2e/internal/space/identity"),
        ("/space/./health", b"/space/./health"),
        ("/space/a\\b", b"/space/a\\b"),
        ("/space/a%2fb", b"/space/a%2fb"),
        ("/space/a%5cb", b"/space/a%5cb"),
        ("/space/a%00b", b"/space/a%00b"),
        ("/space/a\x00b", b"/space/a\x00b"),
        ("/space/%2e%2e/internal", b"/space/%252e%252e/internal"),
        ("//space/health", b"//space/health"),
        ("/internal/space/identity", b"/internal/space/identity"),
    ],
)
def test_be_core_1_validate_space_path_rejects_traversal_and_encodings(bad_path, raw_path):
    with pytest.raises(ValueError):
        space_proxy.validate_space_path(bad_path, raw_path=raw_path)
    with pytest.raises(ValueError):
        space_proxy.target(bad_path, raw_path=raw_path)


def test_be_core_1_proxy_rejects_encoded_dot_segments_and_returns_405_for_account_prefixes(monkeypatch):
    upstream_called = []

    def fail_transport(request):
        upstream_called.append(request)
        raise AssertionError("Upstream Space proxy must not be called")

    original_client = space_proxy.httpx.AsyncClient
    monkeypatch.setattr(
        space_proxy.httpx,
        "AsyncClient",
        lambda **kw: original_client(transport=space_proxy.httpx.MockTransport(fail_transport), **kw),
    )
    monkeypatch.setattr(config.settings, "SPACE_SERVICE_URL", "https://space.example.test")

    proxy_only = FastAPI()
    proxy_only.include_router(space_proxy.router)
    with TestClient(proxy_only) as c:
        # Encoded traversal via raw ASGI path
        resp = c.get("/space/%2e%2e/internal/space/identity")
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "INVALID_SPACE_PATH"

        # Account-owned prefixes hitting forward() with unsupported methods must return 405
        for method, path in (
            ("PUT", "/space/api/v2/api-keys"),
            ("PATCH", "/space/api/v2/api-keys/key123"),
            ("GET", "/space/api/v2/agent-authorizations/requests"),
            ("DELETE", "/space/api/v2/agent-authorizations/token"),
        ):
            r = c.request(method, path)
            assert r.status_code == 405, (method, path, r.status_code)
            assert r.headers["cache-control"] == "no-store"

    assert upstream_called == []


def test_be_core_1_full_app_account_owned_unsupported_method_returns_405(client, monkeypatch):
    monkeypatch.setattr(config.settings, "SPACE_SERVICE_URL", "https://space.example.test")
    with TestClient(app) as c:
        r1 = c.put("/space/api/v2/api-keys")
        r2 = c.get("/space/api/v2/agent-authorizations/requests")
        assert r1.status_code == 405
        assert r2.status_code == 405
        assert r2.headers["cache-control"] == "no-store"


def test_be_core_1_and_9_account_owned_unsupported_method_with_limiter_enabled(monkeypatch):
    """With limiter.enabled=True, unsupported methods on account-owned Space routes return 405 + CORS (never 500) and obey application_limits."""
    from fastapi.middleware.cors import CORSMiddleware
    import routers.space_accounts as space_accounts
    import routers.space_agent_auth as space_agent_auth

    test_limiter = rate_limit.HeaderSafeLimiter(
        key_func=lambda request: "test-client-ip",
        default_limits=["50/minute"],
        application_limits=["2/minute"],
        headers_enabled=True,
        enabled=True,
        key_style="endpoint",
    )
    # Mark proxy forward handler exempt on this test limiter, matching main app.
    test_limiter._exempt_routes.add(f"{space_proxy.forward.__module__}.{space_proxy.forward.__name__}")

    test_app = FastAPI()
    test_app.state.limiter = test_limiter
    test_app.include_router(space_accounts.api_key_router)
    test_app.include_router(space_agent_auth.router)
    test_app.include_router(space_proxy.router)

    def exceeded(request, exc):
        resp = JSONResponse({"detail": "Too many requests."}, status_code=429)
        return test_limiter._inject_headers(resp, getattr(request.state, "view_rate_limit", None))

    test_app.add_exception_handler(RateLimitExceeded, exceeded)
    test_app.add_middleware(rate_limit.ApplicationLimitMiddleware)
    test_app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://entropydrop.com"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Retry-After", "X-RateLimit-Limit"],
    )

    headers = {"Origin": "https://entropydrop.com"}
    with TestClient(test_app) as c:
        r1 = c.put("/space/api/v2/api-keys", headers=headers)
        r2 = c.get("/space/api/v2/agent-authorizations/requests", headers=headers)
        r3 = c.put("/space/api/v2/api-keys", headers=headers)

    assert r1.status_code == 405
    assert r1.headers["cache-control"] == "no-store"
    assert r1.headers["access-control-allow-origin"] == "https://entropydrop.com"
    assert r2.status_code == 405
    assert r2.headers["cache-control"] == "no-store"
    assert r2.headers["access-control-allow-origin"] == "https://entropydrop.com"
    assert r3.status_code == 429
    assert r3.headers["access-control-allow-origin"] == "https://entropydrop.com"
    assert "Retry-After" in r3.headers["access-control-expose-headers"]

    # Also verify the real main app with limiter.enabled = True does not 500
    original_enabled = app.state.limiter.enabled
    app.state.limiter.enabled = True
    try:
        with TestClient(app) as c:
            res = c.put("/space/api/v2/api-keys", headers={"Origin": "https://entropydrop.com"})
            assert res.status_code == 405
            assert res.headers["cache-control"] == "no-store"
            assert res.headers["access-control-allow-origin"] == "https://entropydrop.com"
    finally:
        app.state.limiter.enabled = original_enabled


# ---------------------------------------------------------------------------
# BE-CORE-2: Remove unverified ed_session cookie rate-limit keying
# ---------------------------------------------------------------------------


def test_be_core_2_forged_ed_session_cookie_falls_back_to_remote_ip(monkeypatch):
    monkeypatch.setattr(rate_limit.settings, "AUTH_SESSION_COOKIE_NAME", "ed_session")
    req = Request({
        "type": "http",
        "method": "GET",
        "path": "/api/discovery/search",
        "headers": [(b"cookie", b"ed_session=forgedsession1234567890.fakehash")],
        "client": ("198.51.100.77", 4444),
        "server": ("testserver", 80),
        "scheme": "http",
    })
    assert rate_limit.get_authenticated_or_remote_address(req) == "198.51.100.77"

    # Verified principal on request.state still takes precedence
    req.state.rate_limit_principal = "user:verified-1"
    assert rate_limit.get_authenticated_or_remote_address(req) == "user:verified-1"


# ---------------------------------------------------------------------------
# BE-CORE-3: Result listener validation, retry cap + DLQ, atomic recovery
# ---------------------------------------------------------------------------


class ListFakeRedis:
    """Minimal list + pipeline + retry-counter fake Redis for result listener tests."""

    def __init__(self):
        self.lists: dict[str, list] = {}
        self.kv: dict[str, bytes] = {}
        self.lmove_calls = 0
        self.rpop_calls = 0

    def _lst(self, key):
        return self.lists.setdefault(key, [])

    def lpush(self, key, value):
        self._lst(key).insert(0, value)
        return len(self._lst(key))

    def rpush(self, key, value):
        self._lst(key).append(value)
        return len(self._lst(key))

    def rpop(self, key):
        self.rpop_calls += 1
        lst = self._lst(key)
        return lst.pop() if lst else None

    def lmove(self, src, dst, src_side, dst_side):
        self.lmove_calls += 1
        s = self._lst(src)
        if not s:
            return None
        val = s.pop() if src_side == "RIGHT" else s.pop(0)
        d = self._lst(dst)
        if dst_side == "LEFT":
            d.insert(0, val)
        else:
            d.append(val)
        return val

    def lrem(self, key, count, value):
        lst = self._lst(key)
        removed = 0
        if value in lst:
            lst.remove(value)
            removed = 1
        return removed

    def ltrim(self, key, start, end):
        lst = self._lst(key)
        self.lists[key] = lst[start : end + 1]
        return True

    def incr(self, key, amount=1):
        val = int(self.kv.get(key, b"0")) + amount
        self.kv[key] = str(val).encode()
        return val

    def expire(self, key, ttl):
        return True

    def delete(self, *keys):
        for k in keys:
            self.kv.pop(k, None)
        return len(keys)

    def pipeline(self):
        parent = self

        class Pipe:
            def __init__(self):
                self.ops = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __getattr__(self, name):
                def record(*args, **kwargs):
                    self.ops.append((name, args, kwargs))
                    return self
                return record

            def execute(self):
                return [getattr(parent, name)(*a, **kw) for name, a, kw in self.ops]

        return Pipe()


@pytest.mark.parametrize(
    "poison",
    [
        b"\xff\xfe\xfd",
        b"not-json",
        b"[]",
        b"null",
        b'"just-a-string"',
        json.dumps({"log_id": 12345, "status": "success"}).encode(),
        json.dumps({"log_id": "abc", "status": "x" * 40}).encode(),
        json.dumps({"log_id": "abc", "status": "success", "result": "r" * 600}).encode(),
        json.dumps({"log_id": "abc", "status": "success", "provider_submission_state": "s" * 30}).encode(),
        json.dumps({"log_id": "abc\x00def", "status": "success"}).encode(),
    ],
)
def test_be_core_3_poison_pills_move_to_dlq_without_requeue(monkeypatch, db, poison):
    fake_redis = ListFakeRedis()
    fake_redis.lpush(routers.generate.RESULT_PROCESSING_QUEUE_KEY, poison)
    monkeypatch.setattr(routers.generate, "redis_conn", fake_redis)
    monkeypatch.setattr(routers.generate, "SessionLocal", lambda: db)

    handled = routers.generate.process_result_message(poison)
    assert handled is True
    assert fake_redis.lists.get(routers.generate.RESULT_QUEUE_KEY, []) == []
    assert fake_redis.lists.get(routers.generate.RESULT_PROCESSING_QUEUE_KEY, []) == []
    assert len(fake_redis.lists.get(routers.generate.RESULT_DLQ_KEY, [])) == 1


def test_be_core_3_transient_error_requeues_fifo_and_caps_retries_to_dlq(monkeypatch):
    fake_redis = ListFakeRedis()
    msg = json.dumps({"log_id": "log123", "status": "processing"}).encode()
    healthy = json.dumps({"log_id": "log999", "status": "processing"}).encode()
    monkeypatch.setattr(routers.generate, "redis_conn", fake_redis)
    monkeypatch.setattr(routers.generate, "RESULT_MAX_RETRIES", 2)

    class BrokenSession:
        def query(self, *a, **kw):
            raise RuntimeError("transient db outage")

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(routers.generate, "SessionLocal", lambda: BrokenSession())

    # Seed healthy message already waiting at RIGHT of queue
    fake_redis.lpush(routers.generate.RESULT_QUEUE_KEY, healthy)

    # Attempts 1 & 2 requeue to LEFT (tail), keeping healthy message at RIGHT (front)
    for _ in range(2):
        fake_redis.lpush(routers.generate.RESULT_PROCESSING_QUEUE_KEY, msg)
        assert routers.generate.process_result_message(msg) is False
        assert fake_redis.lists[routers.generate.RESULT_QUEUE_KEY][-1] == healthy
        assert fake_redis.lists[routers.generate.RESULT_QUEUE_KEY][0] == msg
        fake_redis.lists[routers.generate.RESULT_QUEUE_KEY].pop(0)

    # Attempt 3 exceeds RESULT_MAX_RETRIES=2 -> moved to DLQ
    fake_redis.lpush(routers.generate.RESULT_PROCESSING_QUEUE_KEY, msg)
    routers.generate.process_result_message(msg)
    assert fake_redis.lists[routers.generate.RESULT_QUEUE_KEY] == [healthy]
    assert len(fake_redis.lists[routers.generate.RESULT_DLQ_KEY]) == 1
    assert "max_retries_exceeded" in fake_redis.lists[routers.generate.RESULT_DLQ_KEY][0]


def test_be_core_3_recover_inflight_uses_atomic_lmove(monkeypatch):
    fake_redis = ListFakeRedis()
    fake_redis.lpush(routers.generate.RESULT_PROCESSING_QUEUE_KEY, b"m1")
    fake_redis.lpush(routers.generate.RESULT_PROCESSING_QUEUE_KEY, b"m2")
    monkeypatch.setattr(routers.generate, "redis_conn", fake_redis)

    routers.generate.recover_inflight_result_messages()
    assert fake_redis.lmove_calls >= 2
    assert fake_redis.rpop_calls == 0
    assert fake_redis.lists[routers.generate.RESULT_PROCESSING_QUEUE_KEY] == []
    assert set(fake_redis.lists[routers.generate.RESULT_QUEUE_KEY]) == {b"m1", b"m2"}


# ---------------------------------------------------------------------------
# BE-CORE-4: re_enqueue_if_missing checks cancellation & re-locks fresh row
# ---------------------------------------------------------------------------


def test_be_core_4_re_enqueue_skips_cancelled_and_mutated_rows(monkeypatch, db):
    user = models.User(id="rec-u1", email="rec1@example.com")
    stale_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=15)
    cancelled_log = models.GenerationLog(
        id="rec_cancel_1",
        user_id=user.id,
        mode="aigc_image_to_skin",
        model_version=SKING_DDJ_V131,
        status="pending",
        source="uploads/a.png",
        created_at=stale_time,
    )
    raced_log = models.GenerationLog(
        id="rec_raced_01",
        user_id=user.id,
        mode="aigc_image_to_skin",
        model_version=SKING_DDJ_V131,
        status="pending",
        source="uploads/b.png",
        created_at=stale_time,
    )
    db.add_all([user, cancelled_log, raced_log])
    db.commit()

    # Mark first log cancelled in Redis
    routers.generate.redis_conn.set(routers.generate.generation_cancellation_key(cancelled_log.id), "1")

    enqueued = []

    class FakeQueue:
        def __init__(self, name, connection=None):
            self.name = name
            self.jobs = []

        def enqueue(self, *args, **kwargs):
            enqueued.append((self.name, args, kwargs))

    class FakeRegistry:
        def __init__(self, name, connection=None):
            pass

        def get_job_ids(self, cleanup=False):
            return []

    # Simulate raced_log finishing during the Redis scan window
    def simulate_race(*args, **kwargs):
        db.query(models.GenerationLog).filter_by(id=raced_log.id).update(
            {"status": "success", "result": "generations/done.png"}
        )
        db.commit()
        return set()

    import rq.registry

    monkeypatch.setattr(routers.generate, "Queue", FakeQueue)
    monkeypatch.setattr(routers.generate, "SessionLocal", lambda: db)
    monkeypatch.setattr(routers.generate, "collect_active_generation_log_ids", simulate_race)
    monkeypatch.setattr(rq.registry, "StartedJobRegistry", FakeRegistry)
    monkeypatch.setattr(rq.registry, "DeferredJobRegistry", FakeRegistry)
    monkeypatch.setattr(rq.registry, "ScheduledJobRegistry", FakeRegistry)

    routers.generate.re_enqueue_if_missing()
    assert enqueued == []


# ---------------------------------------------------------------------------
# BE-CORE-5: config.py production validation
# ---------------------------------------------------------------------------


def test_be_core_5_production_config_requires_cf_dist_id_and_strong_space_token(monkeypatch):
    s = config.settings
    monkeypatch.setattr(s, "ENVIRONMENT", "production")
    monkeypatch.setattr(s, "SPACE_STANDALONE", False)
    monkeypatch.setattr(s, "JWT_SECRET_KEY", "x" * 40)
    monkeypatch.setattr(s, "JWT_ALGORITHM", "HS256")
    monkeypatch.setattr(s, "AUTH_SESSION_COOKIE_SECURE", True)
    monkeypatch.setattr(s, "DATABASE_URL", "postgresql://u:p@host/db")
    monkeypatch.setattr(s, "REDIS_URL", "redis://host:6379/0")
    monkeypatch.setattr(s, "GOOGLE_CLIENT_ID", "google-client-id")

    # 1. AWS_CDN_DOMAIN set without AWS_CLOUDFRONT_DISTRIBUTION_ID -> RuntimeError
    monkeypatch.setattr(s, "AWS_CDN_DOMAIN", "cdn.entropydrop.com")
    monkeypatch.setattr(s, "AWS_CLOUDFRONT_DISTRIBUTION_ID", "")
    monkeypatch.setattr(s, "SPACE_ACCOUNT_SERVICE_TOKEN", "")
    with pytest.raises(RuntimeError, match="AWS_CLOUDFRONT_DISTRIBUTION_ID"):
        config.validate_runtime_settings()

    # 2. Weak non-empty SPACE_ACCOUNT_SERVICE_TOKEN in non-standalone prod -> RuntimeError
    monkeypatch.setattr(s, "AWS_CLOUDFRONT_DISTRIBUTION_ID", "E1234567890")
    monkeypatch.setattr(s, "SPACE_ACCOUNT_SERVICE_TOKEN", "too-short")
    with pytest.raises(RuntimeError, match="SPACE_ACCOUNT_SERVICE_TOKEN"):
        config.validate_runtime_settings()

    # 3. Valid distribution ID and >=32 char token passes cleanly
    monkeypatch.setattr(s, "SPACE_ACCOUNT_SERVICE_TOKEN", "s" * 32)
    config.validate_runtime_settings()


# ---------------------------------------------------------------------------
# BE-CORE-6 & BE-CORE-8: Forum markdown/comment filters, temp image validation,
# pagination bounds, and iterative deep comment trees
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_content",
    [
        "[click][1]\n\n[1]: javascript:alert(1)",
        "![x][1]\n\n[1]: //evil.com/tracker.png",
        "[click][1]\n\n[1]: //evil.com",
        "[click\nhere](javascript:alert(1))",
        "![alt\ntext](//evil.com/x.png)",
        "Check out //evil.com/phish",
        "> [click]\n> [click]: /evil",
        "> ![x]\n> [x]: //1.2.3.4/tracker.png",
        "- [click]\n- [click]: /evil",
        "1. [click]\n1. [click]: /evil",
        "check //1.2.3.4/tracker.png",
        "check //[::1]/tracker.png",
        "check //localhost/admin",
        "<img src=x onerror=alert(1)>",
        "Visit https://evil.example/a",
    ],
)
def test_be_core_6_forum_rejects_markdown_bypasses_in_posts_and_comments(client, db, monkeypatch, bad_content):
    monkeypatch.setattr(routers.forum.settings, "AWS_CDN_DOMAIN", "cdn.example.test")
    user = models.User(id="forum-sec-u1", email="fsec@example.com", username="FSec", terms_agreed=True)
    post = models.ForumPost(id="forum-sec-p1", title="Base", content="Clean", category="discussions", user_id=user.id)
    db.add_all([user, post])
    db.commit()

    app.dependency_overrides[auth.get_current_user] = lambda: user
    try:
        r_post = client.post(
            "/skin/api/forum/posts",
            json={"title": "Attack", "content": bad_content, "category": "discussions"},
        )
        assert r_post.status_code == 400, (bad_content, r_post.status_code, r_post.text)

        r_comment = client.post(
            f"/skin/api/forum/posts/{post.id}/comments",
            json={"content": bad_content},
        )
        assert r_comment.status_code == 400, (bad_content, r_comment.status_code, r_comment.text)
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)


def test_be_core_6_forum_rejects_non_image_temp_upload_before_promoting(client, db, monkeypatch):
    monkeypatch.setattr(routers.forum.settings, "AWS_CDN_DOMAIN", "cdn.example.test")
    user = models.User(id="forum-img-u1", email="fimg@example.com", username="FImg", terms_agreed=True)
    db.add(user)
    db.commit()

    app.dependency_overrides[auth.get_current_user] = lambda: user
    try:
        with patch("routers.forum.s3_client") as mock_s3:
            mock_s3.get_object.return_value = {"Body": io.BytesIO(b"<html><script>alert(1)</script></html>")}
            resp = client.post(
                "/skin/api/forum/posts",
                json={
                    "title": "Fake PNG",
                    "content": "![evil](https://cdn.example.test/forum/temp/evil123.png)",
                    "category": "showcase",
                },
            )
            assert resp.status_code == 400
            mock_s3.copy_object.assert_not_called()
            mock_s3.delete_object.assert_called_once()
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)


def test_be_core_8_forum_pagination_bounds_and_deep_comment_tree_iterative(client, db):
    user = models.User(id="forum-pg-u1", email="fpg@example.com", username="FPg", terms_agreed=True)
    post = models.ForumPost(id="forum-pg-p1", title="Deep", content="Body", category="discussions", user_id=user.id)
    db.add_all([user, post])
    db.commit()

    # Build a 120-deep comment chain
    parent_id = None
    now = datetime.datetime.now(datetime.timezone.utc)
    for i in range(120):
        c = models.ForumComment(
            id=f"c_{i:04d}",
            post_id=post.id,
            parent_id=parent_id,
            user_id=user.id,
            content=f"Depth {i}",
            created_at=now + datetime.timedelta(seconds=i),
        )
        db.add(c)
        parent_id = c.id
    db.commit()

    app.dependency_overrides[auth.get_current_user] = lambda: user
    app.dependency_overrides[auth.get_current_user_optional] = lambda: user
    try:
        # Invalid pagination rejected with 422
        for url in (
            "/skin/api/forum/posts?page=0",
            "/skin/api/forum/posts?page_size=500",
            f"/skin/api/forum/posts/{post.id}/comments?page=-1",
            f"/skin/api/forum/posts/{post.id}/comments?page_size=1000",
            "/skin/api/forum/notifications?page=0",
            "/skin/api/forum/notifications?page_size=101",
        ):
            assert client.get(url).status_code == 422, url

        # Deep chain builds cleanly without RecursionError and respects depth cap
        res = client.get(f"/skin/api/forum/posts/{post.id}/comments?page=1&page_size=10")
        assert res.status_code == 200
        tree = res.json()["comments"]
        assert len(tree) == 1
        depth = 0
        node = tree[0]
        while node["replies"]:
            depth += 1
            node = node["replies"][0]
        assert depth == routers.forum.MAX_COMMENT_TREE_DEPTH
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)
        app.dependency_overrides.pop(auth.get_current_user_optional, None)


# ---------------------------------------------------------------------------
# BE-BG-1: Background lifecycle resilience, transient lock retry, SIGTERM
# ---------------------------------------------------------------------------


def test_be_bg_1_withdrawal_job_catches_errors_and_rolls_back(monkeypatch):
    calls = []

    def flaky_retry():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("transient db error")

    sleeps = []

    async def fake_sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(skin_withdrawal, "retry_pending", flaky_retry)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(skin_withdrawal.start_withdrawal_job())
    assert len(calls) == 2


def test_be_bg_1_keep_lock_renewed_retries_transient_redis_errors(monkeypatch):
    outcomes = [ConnectionError("blip 1"), TimeoutError("blip 2"), True, False]

    def fake_renew(conn, token):
        val = outcomes.pop(0)
        if isinstance(val, Exception):
            raise val
        return val

    monkeypatch.setattr(background_service, "LOCK_RENEW_SECONDS", 0)
    monkeypatch.setattr(background_service, "LOCK_RENEW_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(background_service, "LOCK_TTL_SECONDS", 60)
    monkeypatch.setattr(background_service, "renew_lock", fake_renew)

    with pytest.raises(RuntimeError, match="singleton lock was lost"):
        asyncio.run(background_service.keep_lock_renewed(object(), "tok"))
    assert outcomes == []


def test_be_bg_1_single_task_crash_does_not_teardown_other_background_tasks(monkeypatch):
    async def run():
        monkeypatch.setattr(background_service, "TASK_RESTART_DELAY_SECONDS", 0.01)
        monkeypatch.setattr(background_service.order, "repair_unhandled_orders", MagicMock(side_effect=lambda: asyncio.sleep(0)))

        crash_attempts = 0
        other_cancelled = []
        recovered = asyncio.Event()

        async def flaky_withdrawal():
            nonlocal crash_attempts
            crash_attempts += 1
            if crash_attempts == 1:
                raise RuntimeError("boom")
            recovered.set()
            await asyncio.Event().wait()

        async def healthy_job(name):
            try:
                await asyncio.Event().wait()
            finally:
                other_cancelled.append(name)

        monkeypatch.setattr(skin_withdrawal, "start_withdrawal_job", flaky_withdrawal)
        for target, method, name in (
            (background_service.digital_checkout, "start_digital_checkout_job", "digital"),
            (background_service.payment_alerts, "start_payment_alert_job", "alerts"),
            (background_service.subscription_billing, "start_pro_credit_grant_job", "pro_credits"),
            (background_service.generation_priority, "start_pro_priority_job", "priority"),
            (background_service.order, "start_order_reconciliation_job", "orders"),
            (background_service.generate, "start_discovery_cache_job", "discovery"),
            (background_service.generate, "start_result_listener", "results"),
            (background_service.generate, "start_pending_recovery_job", "recovery"),
            (background_service.ledger, "start_ledger_sync_job", "ledger"),
        ):
            monkeypatch.setattr(target, method, lambda n=name: healthy_job(n))

        supervisor = asyncio.create_task(background_service.run_background_tasks())
        try:
            await asyncio.wait_for(recovered.wait(), timeout=2)
            # While flaky_withdrawal crashed and restarted, none of the 8 healthy jobs were cancelled!
            assert other_cancelled == []
            assert crash_attempts == 2
        finally:
            supervisor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await supervisor
        assert len(other_cancelled) == 9

    asyncio.run(run())


def test_be_bg_1_main_releases_lock_gracefully_on_sigterm(monkeypatch):
    released = []

    async def run():
        monkeypatch.setattr(background_service, "get_redis_conn", lambda: object())
        monkeypatch.setattr(background_service, "acquire_lock", lambda conn, tok: True)
        monkeypatch.setattr(background_service, "release_lock", lambda conn, tok: released.append(tok))

        started = asyncio.Event()

        async def fake_run_with_lock(conn, tok):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(background_service, "run_with_lock", fake_run_with_lock)

        main_task = asyncio.create_task(background_service.main())
        await asyncio.wait_for(started.wait(), timeout=2)
        os.kill(os.getpid(), __import__("signal").SIGTERM)
        await asyncio.wait_for(main_task, timeout=2)

    asyncio.run(run())
    assert len(released) == 1


# ---------------------------------------------------------------------------
# BE-CORE-7: Bounded _QUEUE_STATUS_CACHE
# ---------------------------------------------------------------------------


def test_be_core_7_queue_status_cache_is_bounded(client, db):
    routers.generate._QUEUE_STATUS_CACHE = {}
    # Unknown models do not pollute the cache
    for i in range(200):
        r = client.get(f"/api/queue_status?model_version=random_model_{i}")
        assert r.status_code == 200
    assert len(routers.generate._QUEUE_STATUS_CACHE) == 0

    # Invalid mode rejected
    assert client.get("/api/queue_status?mode=invalid_mode").status_code == 400

    # Direct store helper enforces QUEUE_STATUS_CACHE_MAXSIZE
    now = 1_000_000.0
    for i in range(200):
        routers.generate._prune_and_store_queue_status_cache(f"k:{i}", {"queued_count": 0}, now)
    assert len(routers.generate._QUEUE_STATUS_CACHE) <= routers.generate.QUEUE_STATUS_CACHE_MAXSIZE


# ---------------------------------------------------------------------------
# BE-CORE-9: CORSMiddleware outermost on 429s & application_limits on 401/422
# ---------------------------------------------------------------------------


def test_be_core_9_cors_headers_on_429_and_application_limits_on_401_422():
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi import Depends
    from pydantic import BaseModel

    test_limiter = rate_limit.HeaderSafeLimiter(
        key_func=lambda request: "client-ip",
        default_limits=["50/minute"],
        application_limits=["2/minute"],
        headers_enabled=True,
        key_style="endpoint",
    )
    test_app = FastAPI()
    test_app.state.limiter = test_limiter

    def require_auth():
        raise HTTPException(status_code=401, detail="Unauthorized")

    class Body(BaseModel):
        value: int

    @test_app.post("/decorated-body")
    @test_limiter.limit("10/minute")
    def decorated_body(request: Request, body: Body):
        return {"ok": True}

    @test_app.post("/decorated-auth")
    @test_limiter.limit("10/minute")
    def decorated_auth(request: Request, _=Depends(require_auth)):
        return {"ok": True}

    def exceeded(request, exc):
        resp = JSONResponse({"detail": "Too many requests."}, status_code=429)
        return test_limiter._inject_headers(resp, getattr(request.state, "view_rate_limit", None))

    test_app.add_exception_handler(RateLimitExceeded, exceeded)
    test_app.add_middleware(rate_limit.ApplicationLimitMiddleware)
    test_app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://entropydrop.com"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Retry-After", "X-RateLimit-Limit"],
    )

    headers = {"Origin": "https://entropydrop.com"}
    with TestClient(test_app) as c:
        # 422 validation error and 401 auth error both consume application_limits
        r1 = c.post("/decorated-body", json={"value": "not-an-int"}, headers=headers)
        r2 = c.post("/decorated-auth", headers=headers)
        r3 = c.post("/decorated-auth", headers=headers)

    assert r1.status_code == 422
    assert r2.status_code == 401
    assert r3.status_code == 429
    assert r3.headers["access-control-allow-origin"] == "https://entropydrop.com"
    assert "Retry-After" in r3.headers["access-control-expose-headers"]


def test_be_core_9_main_app_registers_cors_outermost():
    # In Starlette, user_middleware[0] is the outermost middleware.
    from fastapi.middleware.cors import CORSMiddleware
    assert app.user_middleware[0].cls is CORSMiddleware


# ---------------------------------------------------------------------------
# BE-CORE-10: Private feedback IDOR, UserLike UniqueConstraint, IntegrityError handling
# ---------------------------------------------------------------------------


def test_be_core_10_private_feedback_idor_blocked(client, db):
    owner = models.User(id="fb-owner", email="fb-owner@example.com", username="Owner")
    other = models.User(id="fb-other", email="fb-other@example.com", username="Other")
    private_log = models.GenerationLog(
        id="priv_fb_log1",
        user_id=owner.id,
        mode="aigc_image_to_skin",
        is_public=False,
        status="success",
    )
    db.add_all([owner, other, private_log])
    db.commit()

    # Anonymous caller -> 403
    app.dependency_overrides[auth.get_current_user_optional] = lambda: None
    try:
        assert client.post(f"/skin/api/logs/{private_log.id}/feedback", json={"is_good": False}).status_code == 403
        # Foreign caller -> 403
        app.dependency_overrides[auth.get_current_user_optional] = lambda: other
        assert client.post(f"/skin/api/logs/{private_log.id}/feedback", json={"is_good": False}).status_code == 403
        # Owner -> 200
        app.dependency_overrides[auth.get_current_user_optional] = lambda: owner
        assert client.post(f"/skin/api/logs/{private_log.id}/feedback", json={"is_good": True}).status_code == 200
    finally:
        app.dependency_overrides.pop(auth.get_current_user_optional, None)


def test_be_core_10_user_like_unique_constraint_and_concurrent_integrity_error(client, db):
    user = models.User(id="like-u1", email="like1@example.com", username="Liker")
    log = models.GenerationLog(
        id="like_log_001",
        user_id=user.id,
        mode="aigc_image_to_skin",
        is_public=True,
        status="success",
        likes_count=0,
    )
    post = models.ForumPost(
        id="like_post_01",
        user_id=user.id,
        title="Post",
        content="Body",
        likes_count=0,
    )
    db.add_all([user, log, post])
    db.commit()

    # DB enforces UniqueConstraint("user_id", "log_id", name="uq_user_likes_user_log")
    db.add(models.UserLike(user_id=user.id, log_id=log.id))
    db.commit()
    db.add(models.UserLike(user_id=user.id, log_id=log.id))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # Remove like so we can test IntegrityError race handling cleanly
    db.query(models.UserLike).filter_by(user_id=user.id, log_id=log.id).delete()
    db.commit()

    app.dependency_overrides[auth.get_current_user] = lambda: user
    try:
        # Simulate concurrent insert racing inside toggle_like and like_post
        with patch.object(db, "flush", side_effect=IntegrityError("dup", {}, Exception("unique"))):
            r1 = client.post(f"/skin/api/like/{log.id}")
            assert r1.status_code == 200
            assert r1.json()["action"] == "liked"
            assert r1.json()["likes_count"] == 0  # Counter was NOT inflated on IntegrityError

            r2 = client.post(f"/skin/api/forum/posts/{post.id}/like")
            assert r2.status_code == 200
            assert r2.json()["isLiked"] is True
            assert r2.json()["likes"] == 0
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)


# ---------------------------------------------------------------------------
# BE-CORE-11: Collections scoping, visible_logs, Pro private check, null is_public
# ---------------------------------------------------------------------------


def test_be_core_11_update_log_collections_scoping_visibility_and_pro_check(client, db):
    user_a = models.User(id="col-u-a", email="cola@example.com", username="A")
    user_b = models.User(id="col-u-b", email="colb@example.com", username="B")
    secret_col = models.Collection(id="secret_col_b", user_id=user_b.id, name="TOP_SECRET_FOLDER", is_public=False)
    private_col_a = models.Collection(id="priv_col_a", user_id=user_a.id, name="My Private", is_public=False)
    pub_log = models.GenerationLog(id="col_pub_log1", user_id=user_a.id, mode="edit", is_public=True, status="success")
    del_log = models.GenerationLog(id="col_del_log1", user_id=user_a.id, mode="edit", is_public=True, status="success", is_deleted=True)
    pend_log = models.GenerationLog(id="col_pnd_log1", user_id=user_a.id, mode="edit", is_public=True, status="pending")
    db.add_all([user_a, user_b, secret_col, private_col_a, pub_log, del_log, pend_log])
    db.flush()
    # Fill user_b's private collection to 200 items
    db.add_all([
        models.CollectionItem(collection_id=secret_col.id, type="image", log_id=pub_log.id)
        for _ in range(200)
    ])
    db.commit()

    app.dependency_overrides[auth.get_current_user] = lambda: user_a
    try:
        # 1. Passing user_b's full private collection ID must NOT leak its name!
        r_foreign = client.post(f"/skin/api/logs/{pub_log.id}/collections", json=[secret_col.id])
        assert r_foreign.status_code == 200
        assert "TOP_SECRET_FOLDER" not in r_foreign.text

        # 2. Deleted / non-success logs rejected
        assert client.post(f"/skin/api/logs/{del_log.id}/collections", json=[]).status_code == 404
        assert client.post(f"/skin/api/logs/{pend_log.id}/collections", json=[]).status_code == 404

        # 3. Free user cannot add to private collection via update_log_collections
        r_priv = client.post(f"/skin/api/logs/{pub_log.id}/collections", json=[private_col_a.id])
        assert r_priv.status_code == 403

        # 4. Null is_public rejected
        r_null = client.post("/skin/api/collections", json={"name": "NullTest", "is_public": None})
        assert r_null.status_code == 422
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)


# ---------------------------------------------------------------------------
# BE-CORE-12: generate_image validates file & uploads before lock_balance
# ---------------------------------------------------------------------------


def test_be_core_12_missing_file_returns_400_before_charging(client, db):
    user = models.User(id="gen-nof-u1", email="gennof@example.com", credits=20)
    db.add(user)
    db.commit()
    app.dependency_overrides[auth.get_current_user] = lambda: user
    try:
        with patch("routers.generate.lock_balance") as mock_lock:
            resp = client.post(
                "/skin/api/generate",
                data={
                    "mode": "aigc_image_to_skin",
                    "model_version": SKING_DDJ_V137,
                    "public_license_consent": "true",
                },
            )
            assert resp.status_code == 400
            mock_lock.assert_not_called()
        db.refresh(user)
        assert user.credits == 20
        assert db.query(models.GenerationLog).count() == 0
        assert db.query(models.CreditLog).count() == 0
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)


def test_be_core_12_s3_upload_precedes_lock_balance_and_cleans_up_on_lock_failure(client, db, monkeypatch):
    user = models.User(id="gen-ord-u1", email="genord@example.com", credits=0)
    db.add(user)
    db.commit()

    call_order = []
    deleted_keys = []

    def fake_upload(*args, **kwargs):
        call_order.append("upload")
        return args[1]

    def fake_lock(*args, **kwargs):
        call_order.append("lock_balance")
        return 0

    def fake_delete(key, is_public):
        deleted_keys.append((key, is_public))

    monkeypatch.setattr(routers.generate, "upload_to_s3", fake_upload)
    monkeypatch.setattr(routers.generate, "lock_balance", fake_lock)
    monkeypatch.setattr(routers.generate, "delete_from_s3", fake_delete)

    buf = io.BytesIO()
    Image.new("RGB", (768, 768), color="blue").save(buf, format="PNG")

    app.dependency_overrides[auth.get_current_user] = lambda: user
    try:
        resp = client.post(
            "/skin/api/generate",
            data={
                "mode": "aigc_image_to_skin",
                "model_version": SKING_DDJ_V137,
                "public_license_consent": "true",
            },
            files={"file": ("source.png", buf.getvalue(), "image/png")},
        )
        assert resp.status_code == 403
        assert call_order == ["upload", "lock_balance"]
        assert len(deleted_keys) == 1
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)


# ---------------------------------------------------------------------------
# BE-CORE-14: Fail-closed Redis, socket timeouts, discovery cache, atomic quota
# ---------------------------------------------------------------------------


def test_be_core_14_fail_closed_redis_checks(db, monkeypatch):
    broken_redis = MagicMock()
    broken_redis.get.side_effect = ConnectionError("redis down")
    broken_redis.lrange.side_effect = ConnectionError("redis down")

    monkeypatch.setattr(backend_utils, "redis_conn", broken_redis)
    with pytest.raises(HTTPException) as exc1:
        backend_utils.is_model_pro_exclusive(SKING_DDJ_V131)
    assert exc1.value.status_code == 503

    with pytest.raises(HTTPException) as exc2:
        backend_utils.is_model_under_maintenance(SKING_DDJ_V131)
    assert exc2.value.status_code == 503

    user = models.User(id="del-r-u1", email="delr@example.com")
    log = models.GenerationLog(id="del_r_log1", user_id=user.id, mode="edit", status="success")
    db.add_all([user, log])
    db.commit()
    with pytest.raises(HTTPException) as exc3:
        account_deletion._count_active_redis_jobs_for_user(db, user.id, broken_redis)
    assert exc3.value.status_code == 503


def test_be_core_14_redis_clients_specify_socket_timeouts():
    root = Path(__file__).resolve().parents[1]
    for rel in ("backend_utils.py", "routers/monitor.py", "routers/forum.py"):
        src = (root / rel).read_text()
        assert "socket_timeout=" in src, rel
        assert "socket_connect_timeout=" in src, rel


def test_be_core_14_delete_invalidates_discovery_cache_and_quota_not_consumed_on_409(
    client, db, withdrawal_storage, monkeypatch
):
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(
        routers.generate,
        "SessionLocal",
        sessionmaker(autocommit=False, autoflush=False, bind=db.get_bind()),
    )
    user = models.User(id="disc-u1", email="discu1@example.com", username="DiscU1")
    admin = models.User(id="disc-adm", email="discadm@example.com", username="Admin")
    pub_log = models.GenerationLog(
        id="disc_pub_01",
        user_id=user.id,
        mode="aigc_image_to_skin",
        model_version=SKING_DDJ_V131,
        is_public=True,
        status="success",
        result="generations/disc1.png",
    )
    pub_log_2 = models.GenerationLog(
        id="disc_pub_02",
        user_id=user.id,
        mode="aigc_image_to_skin",
        model_version=SKING_DDJ_V131,
        is_public=True,
        status="success",
        result="generations/disc2.png",
    )
    legacy_log = models.GenerationLog(
        id="disc_leg_01",
        user_id=user.id,
        mode="edit",
        is_public=True,
        status="success",
        result="https://legacy.example/old.png",
    )
    db.add_all([user, admin, pub_log, pub_log_2, legacy_log])
    db.commit()

    # Seed discovery cache with pub_log
    routers.generate.set_local_discovery_cache([
        {"id": pub_log.id, "prompt": "", "name": "Skin", "result": "https://cdn/1.png",
         "is_public": True, "likes_count": 0, "creator": {"id": user.id}, "license": {}}
    ])
    assert len(client.get("/skin/api/discovery").json()) == 1

    app.dependency_overrides[auth.get_current_user] = lambda: user
    app.dependency_overrides[auth.get_current_admin] = lambda: admin
    try:
        # Attempting to delete legacy external asset fails with 409 and MUST NOT consume daily quota
        assert client.delete(f"/skin/api/logs/{legacy_log.id}").status_code == 409

        # Now deleting pub_log succeeds (proving quota wasn't burned) and invalidates discovery cache
        assert client.delete(f"/skin/api/logs/{pub_log.id}").status_code == 200
        assert routers.generate.discovery_cache_items == []

        # Monitor delete of pub_log_2 also invalidates discovery cache
        routers.generate.set_local_discovery_cache([
            {"id": pub_log_2.id, "prompt": "", "name": "Skin2", "result": "https://cdn/2.png",
             "is_public": True, "likes_count": 0, "creator": {"id": user.id}, "license": {}}
        ])
        assert client.delete(f"/api/monitor/logs/{pub_log_2.id}").status_code == 200
        assert routers.generate.discovery_cache_items == []
        assert client.get("/skin/api/discovery").json() == []

        # Even if a stale replica cache still holds deleted pub_log, /discovery filters it out
        routers.generate.set_local_discovery_cache([
            {"id": pub_log.id, "prompt": "", "name": "Stale", "result": "https://cdn/1.png",
             "is_public": True, "likes_count": 0, "creator": {"id": user.id}, "license": {}}
        ])
        assert client.get("/skin/api/discovery").json() == []
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)
        app.dependency_overrides.pop(auth.get_current_admin, None)


# ---------------------------------------------------------------------------
# BE-CORE-15: Ops & provisioning tools hardening
# ---------------------------------------------------------------------------


def test_be_core_15_ops_tools_hardening():
    import importlib.util

    root = Path(__file__).resolve().parents[1]

    def load_tool(name):
        spec = importlib.util.spec_from_file_location(name, root / "tools" / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    init_infra = load_tool("init_aws_infra")
    with pytest.raises(ValueError):
        init_infra.build_redis_user_data("")
    with pytest.raises(ValueError):
        init_infra.build_redis_user_data("short")
    user_data = init_infra.build_redis_user_data("Str0ng!RedisPass#2026")
    assert "chmod 600 /etc/ed-redis/redis.conf" in user_data
    assert "--requirepass" not in user_data
    assert "Str0ng!RedisPass#2026" not in user_data

    init_infra_src = (root / "tools/init_aws_infra.py").read_text()
    assert "PubliclyAccessible=False" in init_infra_src
    assert "PubliclyAccessible=True" not in init_infra_src
    assert "'AllowedOrigins': ['*']" not in init_infra_src
    assert "allowed_web_origins()" in init_infra_src

    cors_src = (root / "tools/fix_private_bucket_cors.py").read_text()
    assert "'AllowedOrigins': ['*']" not in cors_src
    assert "allowed_web_origins()" in cors_src

    for rel in ("tools/init_cf_tunnel.py", "tools/provision_vps_jump_host.py"):
        src = (root / rel).read_text()
        assert "StrictHostKeyChecking=no" not in src, rel
        assert "releases/latest" not in src, rel
        assert "sha256sum -c -" in src, rel
        assert "tunnel.env" in src, rel

    cf_tool = load_tool("init_cf_tunnel")
    with pytest.raises(ValueError):
        cf_tool.build_cloudflared_install_script("", "0" * 64)
    with pytest.raises(ValueError):
        cf_tool.build_cloudflared_install_script("2025.2.1", "not-a-sha")
    script = cf_tool.build_cloudflared_install_script("2025.2.1", "a" * 64)
    assert "sha256sum -c -" in script
    assert "EnvironmentFile=/etc/cloudflared/tunnel.env" in script


# ---------------------------------------------------------------------------
# CONTRACT-6: requirements.txt runtime dependencies pinned cleanly
# ---------------------------------------------------------------------------


def test_contract_6_requirements_all_pinned():
    req_path = Path(__file__).resolve().parents[1] / "requirements.txt"
    for raw_line in req_path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert "==" in line, f"Unpinned requirement: {line}"
        assert ">=" not in line and "~=" not in line, f"Range requirement remaining: {line}"
