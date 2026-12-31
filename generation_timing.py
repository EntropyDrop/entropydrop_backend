"""Short-lived, optional stage timings from the existing worker receipts.

The API and result listener run on different instances. Use one Redis clock for
both. Never persist a user, source or model in this cache. Only the submitting
account can request duration bands. A cache miss must not affect generation.
"""
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from config import settings

# Keep the timing client independent of the blocking result queue connection.
_cache = Redis.from_url(
    settings.REDIS_URL, socket_connect_timeout=0.1, socket_timeout=0.1,
    retry=Retry(NoBackoff(), 0),
)
_TTL = 2 * 60 * 60
_PHASES = ("queued", "processing", "pending_skin", "processing_skin", "success")
_MARK = """
if ARGV[1] ~= 'queued' and redis.call('exists', KEYS[1]) == 0 then return 0 end
local t = redis.call('time')
local ms = t[1] * 1000 + math.floor(t[2] / 1000)
local first = redis.call('hsetnx', KEYS[1], ARGV[1], ms)
if first == 1 and ARGV[1] == 'queued' then redis.call('expire', KEYS[1], ARGV[2]) end
return first
"""


def _key(job_id: str) -> str:
    return 'ed:skin:timing:v1:' + job_id


def mark(job_id: str, phase: str) -> None:
    """First applied receipt wins, including across progress retries and listener restarts."""
    if phase not in _PHASES:
        return
    try:
        _cache.eval(_MARK, 1, _key(job_id), phase, _TTL)
    except Exception:
        # Telemetry cannot interrupt an enqueue, refund, acknowledgement or retry.
        return


def _band(ms: int) -> str:
    for end, band in (
        (1, 'lt1'), (3, '1to3'), (5, '3to5'), (15, '5to15'), (30, '15to30'),
        (60, '30to60'), (120, '60to120'), (300, '120to300'),
    ):
        if ms < end * 1000:
            return band
    return 'gte300'


def _bands(values, now: int) -> dict[str, str]:
    try:
        queued, started, handed_off, resumed, ready = map(int, values)
    except (TypeError, ValueError, OverflowError):
        return {}
    if not 0 < queued <= started <= handed_off <= resumed <= ready <= now:
        return {}
    # Include both the render and UV queues. Processing covers the workers'
    # full busy periods, including transfers, retries and result persistence.
    return {
        "queue_wait": _band((started - queued) + (resumed - handed_off)),
        "processing": _band((handed_off - started) + (ready - resumed)),
        "poll_delay": _band(now - ready),
    }


def read(job_ids: list[str]) -> dict[str, dict[str, str]]:
    """Fetch all terminal jobs on one owner-only history page in one roundtrip."""
    if not job_ids:
        return {}
    try:
        with _cache.pipeline(transaction=False) as pipe:
            for job_id in job_ids:
                pipe.hmget(_key(job_id), _PHASES)
            pipe.time()
            *rows, (seconds, micros) = pipe.execute()
        now = seconds * 1000 + micros // 1000
        return {key: timing for key, row in zip(job_ids, rows) if (timing := _bands(row, now))}
    except Exception:
        return {}
