"""Opt-in hosted Checkout smoke test. See docs/stripe-checkout.md.

Run as a standalone process. Never import a deployed application or bind a
development database. Stripe CLI forwards actual sandbox events to loopback.
"""
import argparse
import contextlib
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

from dotenv import dotenv_values
import requests

ROOT = Path(__file__).resolve().parents[1]
EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded",
          "checkout.session.async_payment_failed", "checkout.session.expired")


REFUND_EVENTS = ("charge.refunded", "refund.created", "refund.updated", "refund.failed", "charge.refund.updated")
# Only the two exact, synchronous requests of a verified, in-process sandbox
# purchase may initiate refunds. No resource identifiers come from the CLI.
_refund_request = ContextVar("sandbox_refund_request", default=None)


class CheckFailed(Exception):
    """Only static, safe descriptions may be written to the console."""


def check(condition, reason):
    if not condition:
        raise CheckFailed(reason)


def report(message):
    print(message, file=sys.__stdout__, flush=True)


def test_key():
    key = os.getenv("STRIPE_TEST_SECRET_KEY") or dotenv_values(ROOT / ".env").get("STRIPE_SECRET_KEY") or ""
    check(re.fullmatch(r"[sr]k_test_[A-Za-z0-9_]{16,}", key), "A Stripe sandbox key is required")
    return key


def isolate(key):
    os.chdir(ROOT)
    sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
    os.environ.update(
        ENV_FILE=os.devnull, ENVIRONMENT="development", DATABASE_URL="sqlite:///:memory:",
        SPACE_SERVICE_URL="", REDIS_URL="redis://127.0.0.1:6379/14", AWS_EC2_METADATA_DISABLED="true",
        AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", STRIPE_SECRET_KEY="", STRIPE_WEBHOOK_SECRET="",
        STRIPE_API_BASE="https://api.stripe.com", STRIPE_DIGITAL_TAX_BEHAVIOR="disabled",
        STRIPE_INVOICE_CREATION_ENABLED="false", STRIPE_REQUIRE_TOS_CONSENT="false",
    )
    import conftest
    import backend_utils
    import database
    from config import settings

    check(str(conftest.engine.url) == "sqlite:///:memory:" and
          isinstance(backend_utils.redis_conn, conftest.FakeRedis), "Storage isolation failed")
    check(settings.STRIPE_API_BASE == "https://api.stripe.com", "Unexpected provider")
    database.SessionLocal = conftest.TestingSessionLocal
    settings.STRIPE_SECRET_KEY = key
    requests.Session.request = sandbox_transport(requests.Session.request, key)
    return conftest


def sandbox_transport(original, key):
    """Restrict provider traffic to Checkout and explicitly scoped sandbox tests."""
    def sandbox_request(client, method, url, **kwargs):
        path = url.removeprefix("https://api.stripe.com")
        allowed = (
            method.upper() == "POST" and (path == "/v1/checkout/sessions" or
                                        re.fullmatch(r"/v1/checkout/sessions/[A-Za-z0-9_-]+/expire", path))
            or method.upper() == "GET" and (path in ("/v1/refunds", "/v1/disputes")
                                          or re.fullmatch(r"/v1/checkout/sessions/[A-Za-z0-9_-]+", path))
        )
        scope = _refund_request.get()
        if method.upper() == "POST" and path == "/v1/refunds" and scope:
            intent, amount, retry = scope
            allowed = (key.startswith(("sk_test_", "rk_test_"))
                       and kwargs.get("headers", {}).get("Idempotency-Key") == retry
                       and kwargs.get("data") == [("payment_intent", intent), ("amount", str(amount)),
                                                  ("reason", "requested_by_customer")])
        check(url == "https://api.stripe.com" + path and allowed
              and kwargs.get("headers", {}).get("Authorization") == "Bearer " + key, "Unexpected network request")
        kwargs["allow_redirects"] = False
        result = original(client, method, url, **kwargs)
        if result.status_code >= 400:
            error = result.json().get("error", {})
            code = str(error.get("code", ""))
            report(f"Sandbox HTTP {result.status_code} " + (code if re.fullmatch(r"[a-z_]{1,64}", code) else ""))
        return result

    return sandbox_request


@contextlib.contextmanager
def listener(key, target, *, refunds=False):
    """Keep the ephemeral endpoint signing secret and CLI output in memory."""
    from config import settings

    ready = threading.Event()

    def drain(output):
        for line in output:
            match = re.search(r"whsec_[a-zA-Z0-9_]+", line)
            if match:
                settings.STRIPE_WEBHOOK_SECRET = match.group()
                ready.set()

    with tempfile.TemporaryDirectory() as home:
        env = dict(HOME=home, XDG_CONFIG_HOME=home, PATH=os.environ["PATH"], STRIPE_API_KEY=key)
        events = EVENTS + REFUND_EVENTS if refunds else EVENTS
        proc = subprocess.Popen(
            ["stripe", "listen", "--color", "off", "--events", ",".join(events), "--forward-to", target],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        worker = threading.Thread(target=drain, args=(proc.stdout,), daemon=True)
        worker.start()
        try:
            check(ready.wait(40) and proc.poll() is None, "Stripe CLI sandbox listener did not start")
            yield proc
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            worker.join(timeout=2)
            settings.STRIPE_WEBHOOK_SECRET = ""


class Checkout:
    def __init__(self, args, db, client):
        import auth
        import backend_utils
        import models
        from main import app

        self.db, self.client, self.args = db, client, args
        self.sid = self.checkout_url = self.failure = None
        self.hook = self.returned = False
        self.first = self.deferred_event = None
        self.verified_payment = None
        self.refund_id = None
        self.refund_events = set()
        self.pack = args.product == "credits"
        self.amount, self.grant = (500, 50) if self.pack else (800, 100)
        self.buyer = models.User(id=secrets.token_hex(8), email="sandbox-" + secrets.token_hex(5) + "@example.com", credits=0)
        db.add(self.buyer)
        db.commit()
        app.dependency_overrides[auth.get_current_user] = lambda: self.buyer
        backend_utils.redis_conn.set("config:figure_orders_enabled", "0")
        check(client.get("/api/orders/payment/status").json() == {
            "payment_enabled": True, "figure_orders_enabled": False,
        } and client.post("/api/orders", json={"order_type": "print"}).status_code == 503, "Physical gate failed")

    def lookup(self):
        import payment_utils
        session = payment_utils.get_stripe_checkout_session_api(self.sid, expand=["payment_intent.latest_charge"])
        check(session["id"] == self.sid and session["livemode"] is False and session["mode"] == "payment"
              and session["amount_total"] == self.amount and session["currency"] == "usd", "Invalid sandbox session")
        return session

    def create(self, return_url):
        import models
        body = ({"amount": 5} if self.pack else
                {"tier": "pro_plus", "duration_days": 31, "action": "purchase",
                 "expected_amount_cents": 800, "expected_credits": 100})
        body["return_url"] = return_url
        headers = {"Idempotency-Key": secrets.token_hex(16)}
        route = "/api/credits/purchase" if self.pack else "/api/orders/subscription/create"
        result = self.client.post(route, json=body, headers=headers)
        check(result.status_code == 200, f"Checkout creation failed (HTTP {result.status_code})")
        self.sid = result.json()["session_id"]
        session = self.lookup()
        self.checkout_url = result.json()["checkout_url"]
        check(session["status"] == "open" and session["url"] == self.checkout_url and
              self.checkout_url.startswith("https://checkout.stripe.com/"), "Unexpected Checkout URL")
        again = self.client.post(route, json=body, headers=headers)
        check(again.status_code == 200 and again.json()["session_id"] == self.sid and
              self.db.query(models.DigitalCheckout).count() == 1, "Retry created another session")
        check(self.capture().status_code in (400, 409) and not self.db.query(models.Order).count()
              and not self.db.query(models.CreditLog).count(), "Unpaid checkout granted access")
        report("Sandbox Checkout methods " + ", ".join(session["payment_method_types"]))

    def capture(self, prefix="/api"):
        route = "/credits/capture" if self.pack else "/orders/subscription/activate"
        return self.client.post(prefix + route, json={"session_id": self.sid})

    def record_first(self, path):
        import models
        if self.first is None:
            self.db.expire_all()
            check(self.db.query(models.DigitalCheckout).one().state == "fulfilled"
                  and self.db.query(models.Order).count() == self.db.query(models.CreditLog).count() == 1,
                  "First fulfillment path failed")
            self.first = path

    def reconcile_first(self):
        if self.args.first == "worker" and self.first is None:
            from digital_checkout import reconcile_digital_checkouts
            # Advance only the sweep's due time in this isolated database.
            self.db.rollback()
            reconcile_digital_checkouts(now=datetime.now(timezone.utc) + timedelta(minutes=2))
            self.record_first("worker")

    def event(self, body, signature):
        import payment_utils
        from config import settings
        headers = {"Stripe-Signature": signature, "Content-Type": "application/json"}
        if not payment_utils.verify_stripe_webhook_signature(headers, body, settings.STRIPE_WEBHOOK_SECRET):
            return 400
        payload = json.loads(body)
        resource = payload["data"]["object"]
        if payload.get("livemode") is False and payload.get("type") in REFUND_EVENTS:
            return self.refund_event(payload["type"], resource, headers, body)
        if (payload.get("livemode") is not False or payload.get("type") not in EVENTS
                or resource.get("id") != self.sid):
            return 204
        paid = resource.get("payment_status") == "paid"
        if paid and self.args.first == "return" and not self.returned:
            self.deferred_event = (body, signature)
            return 202
        if paid:
            self.reconcile_first()
        first = self.client.post("/api/webhooks/stripe", headers=headers, content=body)
        check(first.status_code == 200, f"Signed webhook HTTP {first.status_code}")
        if payload["type"] in EVENTS[2:]:
            raise CheckFailed("Stripe reported a failed or expired sandbox checkout")
        if paid:
            check(first.json()["status"] == "success", "Paid event did not fulfill")
            self.record_first("webhook")
            second = self.client.post("/skin/api/webhooks/stripe", headers=headers, content=body)
            check(second.status_code == 200 and second.json() == first.json(), "Event replay failed")
            self.hook = True
            report("Verified signed paid event and redelivery")
        return 200

    def returned_to_app(self):
        self.reconcile_first()
        response = self.capture()
        check(response.status_code == 200, f"Return confirmation HTTP {response.status_code}")
        self.record_first("return")
        self.returned = True
        report("Browser return confirmed")
        if self.deferred_event:
            check(self.event(*self.deferred_event) == 200, "Deferred webhook failed")
            self.deferred_event = None

    def verify(self):
        import models
        self.db.expire_all()
        check(self.hook and self.returned, "A signed paid event and browser return are both required")
        check(self.args.first in ("auto", self.first), "Unexpected first fulfillment path")
        check(self.capture("/skin/api").json().get("duplicate") is True, "Return replay was not idempotent")
        session = self.lookup()
        intent = session["payment_intent"]
        charge = intent["latest_charge"]
        details = charge["payment_method_details"]
        method = (details.get("card", {}).get("wallet") or {}).get("type") or details["type"]
        check(self.args.method == "auto" or method == self.args.method, "Different payment method used")
        check(session["payment_status"] == "paid" and intent["status"] == "succeeded" and charge["paid"]
              and charge["captured"] and charge["amount_captured"] == self.amount, "No captured payment")
        order = self.db.query(models.Order).one()
        row = self.db.query(models.DigitalCheckout).one()
        log = self.db.query(models.CreditLog).one()
        check(order.status == "paid" and order.stripe_checkout_session_id == self.sid and
              order.stripe_charge_id == charge["id"] and order.stripe_payment_intent_id == intent["id"]
              and row.state == "fulfilled" and row.paid_observed_at and not row.alert_sent_at
              and self.buyer.credits == log.amount == self.grant, "Incorrect fulfillment or duplicate grant")
        if not self.pack:
            # The membership runs from fulfillment, which can be later than payment.
            start = datetime.fromisoformat(order.pro_grant_snapshot["term_start"])
            end = datetime.fromisoformat(order.pro_grant_snapshot["term_end"])
            check(self.buyer.pro_level == "pro-plus" and end - start == timedelta(days=31)
                  and self.buyer.pro_expires_at.replace(tzinfo=timezone.utc) == end, "Wrong membership duration")
        order_id = ("credit:" if self.pack else "") + order.id
        receipt = self.client.get("/api/orders/" + order_id + "/payment-status")
        check(receipt.status_code == 200 and receipt.json()["status"] == "paid" and
              receipt.json()["total_cents"] == self.amount, "Receipt verification failed")
        self.verified_payment = (intent["id"], charge["id"], order_id)
        family = charge["id"].partition("_")[0]
        report(json.dumps(dict(product=self.args.product, method=method, livemode=False, usd_cents=self.amount,
                               charge_family=family if family in ("py", "ch") else "other",
                               credits=self.grant, orders=1, grants=1, first=self.first, signed_webhook=True, replay=True,
                               returned=True, receipt="paid", physical=False)))

    def refund_event(self, kind, resource, headers, body):
        if not self.refund_id or not self.verified_payment:
            return 204
        intent, charge, _ = self.verified_payment
        aggregate = kind == "charge.refunded"
        if (resource.get("payment_intent") != intent or
                resource.get("id") != (charge if aggregate else self.refund_id)):
            return 204
        if not aggregate:
            check(resource.get("charge") == charge, "Refund charge mismatch")
        for prefix in ("/api", "/skin/api"):
            response = self.client.post(prefix + "/webhooks/stripe", headers=headers, content=body)
            check(response.status_code == 200 and response.json()["status"] == "success",
                  "Refund event or replay failed")
        if aggregate:
            self.refund_events.add(("charge", resource["amount_refunded"]))
        else:
            status = resource["status"]
            check(status not in ("failed", "canceled"), "Sandbox refund did not settle")
            self.refund_events.add(("refund", status))
        return 200

    def start_refund(self, previous, target):
        import payment_utils
        from config import settings

        check(self.args.refunds and self.verified_payment and settings.STRIPE_SECRET_KEY == test_key(),
              "Verified sandbox checkout required")
        check((previous, target) in ((0, 100), (100, self.amount)), "Unexpected refund amount")
        intent, charge, _ = self.verified_payment
        session = self.lookup()
        pi = session["payment_intent"]
        debit = pi["latest_charge"]
        check(session["metadata"]["user_id"] == self.buyer.id and session["payment_status"] == "paid"
              and pi["livemode"] is False and debit["livemode"] is False
              and pi["id"] == debit["payment_intent"] == intent and debit["id"] == charge
              and debit["amount_captured"] == self.amount and debit["amount_refunded"] == previous
              and debit["disputed"] is False, "Unexpected sandbox refund target")
        amount = target - previous
        retry = "sandbox-" + secrets.token_hex(16)
        token = _refund_request.set((intent, amount, retry))
        try:
            def refund():
                return payment_utils.create_stripe_refund_api(
                    payment_intent_id=intent, amount_cents=amount, idempotency_key=retry,
                )

            result = refund()
            check(result["charge"] == charge and result["payment_intent"] == intent
                  and result["amount"] == amount and result["currency"] == "usd"
                  and result["status"] in ("pending", "succeeded"), "Unexpected sandbox refund")
            check(refund()["id"] == result["id"], "Duplicate refund request")
        finally:
            _refund_request.reset(token)
        self.refund_id = result["id"]
        self.refund_events.clear()
        report(f"Test refund requested and replayed ({amount} cents), awaiting signed events")

    def verify_refund(self, target):
        import models
        self.db.expire_all()
        order = self.db.query(models.Order).one()
        full = target == self.amount
        expected = "refunded" if full else "partially_refunded"
        response = self.client.get("/api/orders/" + self.verified_payment[2] + "/payment-status")
        check(response.status_code == 200 and response.json()["status"] == order.status == expected
              and response.json()["refunded_cents"] == target and response.json()["pending_cents"] == 0
              and self.db.query(models.CreditLog).count() == 1 and self.buyer.credits == self.grant,
              "Incorrect refund state, receipt or grant count")
        if not self.pack:
            check(bool(order.payment_review_state.get("pro_reversed")) == full, "Wrong Pro reversal")
        report(f"Verified {expected} ({target} cents), signed events, replay and single grant")

    def exercise_refunds(self, server, proc):
        import backend_utils
        backend_utils.redis_conn.set("config:payment_enabled", "0")
        check(self.client.get("/api/orders/payment/status").json() == {
            "payment_enabled": False, "figure_orders_enabled": False,
        }, "Sandbox sales did not pause")
        for previous, target in ((0, 100), (100, self.amount)):
            self.start_refund(previous, target)
            deadline = time.monotonic() + self.args.timeout
            while not {("charge", target), ("refund", "succeeded")} <= self.refund_events:
                check(time.monotonic() < deadline, "Timed out awaiting signed sandbox refund events")
                check(proc.poll() is None, "Stripe CLI stopped")
                server.handle_request()
                if self.failure:
                    raise self.failure
            self.verify_refund(target)

    def close(self):
        import payment_utils
        if self.sid and self.lookup()["status"] == "open":
            result = payment_utils.expire_stripe_checkout_session_api(self.sid)
            check(result["status"] == "expired", "Open sandbox session cleanup failed")
            report("Expired unused sandbox Checkout")


def serve(case, key):
    token = "/" + secrets.token_urlsafe(20)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, text=b"", location=None):
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=UTF-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(text)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == token:
                return self.reply(303, location=case.checkout_url)
            if url.path == token + "/return" and parse_qs(url.query).get("session_id") == [case.sid]:
                try:
                    case.returned_to_app()
                except Exception as exc:
                    case.failure = exc
                    return self.reply(500, b"Sandbox return failed.")
                return self.reply(200, b"EntropyDrop sandbox return confirmed. No real funds were used.")
            self.reply(404)

        def do_POST(self):
            if self.path != token + "/hook":
                return self.reply(404)
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 1_000_000:
                    return self.reply(400)
                code = case.event(self.rfile.read(size), self.headers.get("Stripe-Signature", ""))
            except Exception as exc:
                case.failure = exc
                code = 500
            self.reply(code)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 0.5
        origin = f"http://127.0.0.1:{server.server_port}"
        os.environ["CORS_ORIGINS"] = origin
        base = origin + token
        with listener(key, base + "/hook", refunds=case.args.refunds) as proc:
            try:
                case.create(base + "/return")
                report("Open local test link " + base)
                start = time.monotonic()
                while not (case.hook and case.returned):
                    check(time.monotonic() - start < case.args.timeout, "Timed out awaiting sandbox completion")
                    check(proc.poll() is None, "Stripe CLI stopped")
                    server.handle_request()
                    if case.failure:
                        raise case.failure
                case.verify()
                if case.args.refunds:
                    case.exercise_refunds(server, proc)
            finally:
                case.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("product", choices=("pro", "credits"))
    parser.add_argument("--method", default="auto", help="Assert the actual payment method without changing Checkout")
    parser.add_argument("--first", choices=("auto", "return", "worker"), default="auto",
                        help="Exercise normal delivery, browser-first or worker-first fulfillment")
    parser.add_argument("--refunds", action="store_true",
                        help="Refund only this new sandbox purchase in two steps and check both signed updates")
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()
    key = test_key()
    logging.disable(logging.CRITICAL)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        fixtures = isolate(key)
        with contextlib.contextmanager(fixtures.db.__wrapped__)() as db:
            with contextlib.contextmanager(fixtures.client.__wrapped__)(db) as client:
                serve(Checkout(args, db, client), key)


if __name__ == "__main__":
    try:
        main()
    except CheckFailed as exc:
        report(str(exc))
        sys.exit(1)
    except Exception as exc:
        # Neither raw HTTP errors nor SDK exceptions are safe to print.
        report("Sandbox failed (" + type(exc).__name__ + ")")
        sys.exit(1)
