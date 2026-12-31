import asyncio
import logging
import os
import signal
import socket
import time
import uuid

from redis import Redis

from config import pet_photo_development, settings
from routers import generate, order, ledger
import digital_checkout
import payment_alerts
import generation_priority
import signup_umami
import pet_photo
import subscription_billing

logger = logging.getLogger(__name__)


LOCK_KEY = os.getenv("BACKGROUND_LOCK_KEY", "ed:background:singleton")
LOCK_TTL_SECONDS = int(os.getenv("BACKGROUND_LOCK_TTL_SECONDS", "60"))
LOCK_RENEW_SECONDS = int(os.getenv("BACKGROUND_LOCK_RENEW_SECONDS", "20"))
LOCK_RENEW_RETRY_SECONDS = float(os.getenv("BACKGROUND_LOCK_RENEW_RETRY_SECONDS", "2"))
LOCK_RETRY_SECONDS = int(os.getenv("BACKGROUND_LOCK_RETRY_SECONDS", "10"))
TASK_RESTART_DELAY_SECONDS = float(os.getenv("BACKGROUND_TASK_RESTART_DELAY_SECONDS", "5"))

RENEW_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], ARGV[2])
end
return 0
"""

RELEASE_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


def get_redis_conn() -> Redis:
    return Redis.from_url(
        settings.REDIS_URL,
        health_check_interval=20,
        socket_timeout=12,
        socket_connect_timeout=12,
        retry_on_timeout=True,
    )


def acquire_lock(redis_conn: Redis, token: str) -> bool:
    return bool(redis_conn.set(LOCK_KEY, token, nx=True, ex=LOCK_TTL_SECONDS))


def renew_lock(redis_conn: Redis, token: str) -> bool:
    return bool(redis_conn.eval(RENEW_LOCK_SCRIPT, 1, LOCK_KEY, token, LOCK_TTL_SECONDS))


def release_lock(redis_conn: Redis, token: str) -> None:
    redis_conn.eval(RELEASE_LOCK_SCRIPT, 1, LOCK_KEY, token)


async def keep_lock_renewed(redis_conn: Redis, token: str) -> None:
    last_renewed_at = time.monotonic()
    sleep_seconds = LOCK_RENEW_SECONDS
    while True:
        await asyncio.sleep(sleep_seconds)
        try:
            renewed = await asyncio.to_thread(renew_lock, redis_conn, token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            elapsed = time.monotonic() - last_renewed_at
            remaining = LOCK_TTL_SECONDS - elapsed
            if remaining <= 0:
                raise RuntimeError(
                    f"Background singleton lock renewal failed past TTL: {exc}"
                ) from exc
            logger.warning(
                "Transient Redis error renewing background singleton lock (%.1fs TTL remaining): %s",
                remaining,
                exc,
            )
            sleep_seconds = min(LOCK_RENEW_RETRY_SECONDS, max(0.05, remaining))
            continue

        if not renewed:
            raise RuntimeError("Background singleton lock was lost")
        last_renewed_at = time.monotonic()
        sleep_seconds = LOCK_RENEW_SECONDS


async def _run_supervised_task(name: str, factory) -> None:
    while True:
        try:
            await factory()
            logger.warning(
                "Background task %s exited unexpectedly; restarting in %.1fs",
                name,
                TASK_RESTART_DELAY_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Background task %s crashed; restarting in %.1fs",
                name,
                TASK_RESTART_DELAY_SECONDS,
            )
        await asyncio.sleep(TASK_RESTART_DELAY_SECONDS)


async def run_background_tasks() -> None:
    try:
        await order.repair_unhandled_orders()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Startup repair_unhandled_orders failed; continuing with background jobs")

    from skin_withdrawal import start_withdrawal_job
    task_specs = [
        ("signup-daily", signup_umami.run),
        ("digital-checkout-job", digital_checkout.start_digital_checkout_job),
        ("payment-alert-job", payment_alerts.start_payment_alert_job),
        ("pro-credit-grant-job", subscription_billing.start_pro_credit_grant_job),
        ("pro-priority-job", generation_priority.start_pro_priority_job),
        ("skin-withdrawal-job", start_withdrawal_job),
        ("order-reconciliation-job", order.start_order_reconciliation_job),
        ("discovery-cache-job", generate.start_discovery_cache_job),
        ("generate-result-listener", generate.start_result_listener),
        ("pending-recovery-job", generate.start_pending_recovery_job),
        ("ledger-sync-job", ledger.start_ledger_sync_job),
    ]
    if pet_photo.enabled() and not pet_photo_development():
        task_specs.append(("pet-photo-reconciliation", pet_photo.reconcile_loop))
    tasks = [
        asyncio.create_task(_run_supervised_task(name, factory), name=name)
        for name, factory in task_specs
    ]

    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_with_lock(redis_conn: Redis, token: str) -> None:
    renew_task = asyncio.create_task(keep_lock_renewed(redis_conn, token), name="lock-renewer")
    worker_task = asyncio.create_task(run_background_tasks(), name="background-tasks")

    try:
        done, pending = await asyncio.wait(
            [renew_task, worker_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            exc = task.exception()
            if exc:
                raise exc
            raise RuntimeError(f"Background supervisor task exited unexpectedly: {task.get_name()}")
    finally:
        for task in [renew_task, worker_task]:
            task.cancel()
        await asyncio.gather(renew_task, worker_task, return_exceptions=True)


def _install_shutdown_handlers(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
    main_task: asyncio.Task | None,
) -> list[int]:
    installed: list[int] = []

    def _request_shutdown(sig_name: str) -> None:
        if not stop_event.is_set():
            logger.info("Received %s; shutting down background service gracefully.", sig_name)
            stop_event.set()
            if main_task is not None and not main_task.done():
                main_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            pass
    return installed


async def main() -> None:
    token = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
    redis_conn = get_redis_conn()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    current_task = asyncio.current_task()
    installed_signals = _install_shutdown_handlers(loop, stop_event, current_task)

    try:
        while not stop_event.is_set():
            lock_held = False
            try:
                acquired = await asyncio.to_thread(acquire_lock, redis_conn, token)
                if not acquired:
                    print(
                        f"[*] Background singleton lock is held by another instance. "
                        f"Retrying in {LOCK_RETRY_SECONDS}s."
                    )
                    await asyncio.sleep(LOCK_RETRY_SECONDS)
                    continue

                lock_held = True
                print(f"[*] Acquired background singleton lock: {LOCK_KEY}")
                await run_with_lock(redis_conn, token)
            except asyncio.CancelledError:
                if stop_event.is_set():
                    break
                raise
            except Exception as exc:
                print(f"[!] Background service loop error: {exc}")
                if not stop_event.is_set():
                    await asyncio.sleep(LOCK_RETRY_SECONDS)
            finally:
                if lock_held:
                    try:
                        await asyncio.shield(asyncio.to_thread(release_lock, redis_conn, token))
                    except asyncio.CancelledError:
                        try:
                            release_lock(redis_conn, token)
                        except Exception as exc:
                            print(f"[!] Failed to release background singleton lock: {exc}")
                    except Exception as exc:
                        print(f"[!] Failed to release background singleton lock: {exc}")
    finally:
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError):
                pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[*] Background service stopped.")
