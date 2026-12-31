from datetime import datetime, timedelta, timezone

from fastapi import Request
from sqlalchemy import delete, text

import auth
import signup_stats
from backend_utils import FREE_LOGIN_CREDITS
from config import settings
from main import app
from models import SignupDaily, SignupDayKey, SignupIPBucket, User
from signup_stats import _public_address, cleanup_signup_ips, daily_signups, record_signup


START = datetime(2026, 12, 31, 15, 59, tzinfo=timezone.utc)


def request(peer="8.8.8.8", **headers):
    return Request({
        "type": "http",
        "client": (peer, 1234) if peer else None,
        "headers": [(k.lower().replace("_", "-").encode(), v.encode()) for k, v in headers.items()],
    })


def signup(db, name, req, when=START):
    user = User(id=name, email=name + "@example.test", created_at=when)
    db.add(user)
    db.flush()
    record_signup(db, user, req)
    db.commit()
    return user


def test_trust_boundaries_mapped_ipv4_and_opt_out(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8")
    assert _public_address(request(X_Forwarded_For="1.1.1.1")) == bytes([8] * 4)
    assert _public_address(request("10.1.2.3", X_Forwarded_For="1.1.1.1, 8.8.8.8, 10.0.0.1")) == bytes([8] * 4)
    assert _public_address(request("::ffff:8.8.8.8")) == bytes([8] * 4)
    assert _public_address(request("2606:4700:4700::1111")) == _public_address(request("2606:4700:4700:0:0:0:0:1111"))
    for req in (
        request(None), request("invalid"), request("::1"), request("192.168.2.2"),
        request("::ffff:10.0.0.1"), request("10.0.1.3", X_Real_IP="1.1.1.1"),
        request("10.0.1.3", X_Forwarded_For="bad, 8.8.8.8", X_Real_IP="1.1.1.1"),
        request("224.0.0.1"), request("2606:4700:4700::1111%foo"),
        request(DNT="1"), request(Sec_GPC="1"),
    ):
        assert _public_address(req) is None


def test_thresholds_count_ips_once_and_only_aggregate_data_survives(db):
    assert daily_signups(db, 30, START)["rows"] == []
    for i in range(6):
        signup(db, f"a{i}", request("8.8.8.8" if i % 2 else "::ffff:8.8.8.8"))
    for i in range(3):
        signup(db, f"b{i}", request("2606:4700:4700::1111"))
    signup(db, "unknown", request("127.0.0.1"))
    signup(db, "private", request(DNT="1"))
    signup(db, "gpc", request(Sec_GPC="1"))
    assert daily_signups(db, 30, START)["rows"] == [{
        "date": "2026-12-31", "partial": True,
        "signups": 12, "covered": 9, "unknown": 3, "unique_ips": 2, "duplicates": 7,
        "ips_3plus": 2, "ips_5plus": 1, "max_per_ip": 6,
    }]
    assert [len(b.digest) for b in db.query(SignupIPBucket).all()] == [32, 32]
    assert set(SignupIPBucket.__table__.c.keys()) == {"day", "digest", "hits"}
    assert set(SignupDayKey.__table__.c.keys()) == {"day", "secret"}
    # Historical account deletions do not change these anonymous event totals.
    db.execute(delete(User))
    db.commit()
    cleanup_signup_ips(db, START + timedelta(minutes=1))
    db.commit()
    assert db.query(SignupIPBucket).count() == db.query(SignupDayKey).count() == 0
    assert db.query(SignupDaily).one().signups == 12


def test_beijing_midnight_rotates_each_secret_and_omits_unobserved_days(db):
    signup(db, "first", request())
    old = db.query(SignupIPBucket).one().digest
    next_day = START + timedelta(minutes=1)
    signup(db, "second", request(), next_day)
    assert db.query(SignupIPBucket).one().digest != old
    assert db.query(SignupDayKey).one().day.isoformat() == "2027-01-01"
    assert len(daily_signups(db, 1, next_day)["rows"]) == 1
    assert daily_signups(db, 1, next_day + timedelta(days=1))["rows"] == []
    rows = daily_signups(db, 7, next_day + timedelta(days=1))["rows"]
    assert [(r["date"], r["partial"], r["unique_ips"]) for r in rows] == [
        ("2027-01-01", False, 1), ("2026-12-31", True, 1),
    ]


def test_lost_unlogged_keys_cannot_recount_same_ip(db):
    signup(db, "start", request())
    next_day = START + timedelta(minutes=1)
    signup(db, "before-crash", request(), next_day)
    db.execute(delete(SignupIPBucket))
    db.execute(delete(SignupDayKey))
    db.commit()
    signup(db, "after-crash", request(), next_day)
    assert db.query(SignupDayKey).count() == 0
    row = daily_signups(db, 7, next_day + timedelta(days=1))["rows"][0]
    assert row["partial"] and row["signups"] == 2 and row["unknown"] == row["unique_ips"] == 1


def test_counters_share_outer_rollback_and_logging_failures_cannot_block_signups(db, monkeypatch, caplog):
    user = User(id="rolled-back", email="rollback@example.test", created_at=START)
    db.add(user)
    db.flush()
    record_signup(db, user, request())
    db.rollback()
    assert db.query(SignupDaily).count() == db.query(SignupDayKey).count() == 0

    def broken(session, *_):
        session.execute(text("SELECT * FROM absent_ip_table"))
    monkeypatch.setattr(signup_stats, "_count", broken)
    signup(db, "retained-user", request())
    assert db.get(User, "retained-user")
    assert "absent_ip_table" not in caplog.text and "retained-user" not in caplog.text


def test_bucket_failure_rolls_back_only_ip_data_and_preserves_total(db, monkeypatch, caplog):
    signup(db, "first", request())
    original = signup_stats._bucket_hits

    def fail_after_increment(*args):
        assert original(*args) == 2
        raise RuntimeError("must-not-log-address-or-key")

    monkeypatch.setattr(signup_stats, "_bucket_hits", fail_after_increment)
    signup(db, "still-counted", request())
    assert db.query(SignupIPBucket).one().hits == 1
    row = daily_signups(db, 1, START)["rows"][0]
    assert (row["signups"], row["unknown"], row["covered"], row["duplicates"]) == (2, 1, 1, 0)
    assert "must-not-log-address-or-key" not in caplog.text


def test_only_first_google_registration_counts_and_credits_are_unchanged(client, db, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "ADMIN@example.test")
    monkeypatch.setattr(auth, "verify_google_token", lambda token: {
        "email": token + "@example.test", "sub": "sub-" + token, "email_verified": True,
    })
    for user in ("one", "one", "admin", "two"):
        login = client.post("/api/auth/google", json={"token": user})
        assert login.status_code == 200
        assert login.json()["user"]["credits"] == FREE_LOGIN_CREDITS
    assert db.query(User).count() == 3
    assert db.query(SignupDaily).one().signups == 2


def test_monitor_only_exposes_aggregate_days_to_admins(client, db):
    now = datetime.now(timezone.utc)
    user = signup(db, "private-id", request(), now)
    path = "/api/monitor/signup-daily"
    assert client.get(path).status_code == 401
    token = auth.create_access_token({"sub": user.id})
    assert client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 403
    app.dependency_overrides[auth.get_current_admin] = lambda: user
    for bad in (0, 366):
        assert client.get(path, params={"days": bad}).status_code == 422
    response = client.get("/skin" + path)
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    assert response.json()["days"] == 30 and response.json()["timezone"] == "Asia/Shanghai"
    assert response.json()["rows"][0]["unique_ips"] == 1
    for value in (user.id, user.email, "8.8.8.8", "digest", "secret"):
        assert value not in response.text
