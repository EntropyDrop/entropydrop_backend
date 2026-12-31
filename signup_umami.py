"""One mutable, aggregate-only event per Shanghai day in a private Umami site.

The background service is the only exporter. No requests pass through the public
tracker, and no account/session identifiers or individual IP buckets are read.
"""
import asyncio
from datetime import date, datetime, time, timezone
from decimal import Decimal
import logging
import os
import re
from uuid import UUID, uuid5

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from signup_stats import BEIJING, cleanup_signup_ips, daily_signups

log = logging.getLogger(__name__)
NAME = "EntropyDrop · 每日注册 IP（北京时间）"
DOMAIN = "signup-daily.invalid"
FIELDS = ("signups", "covered", "unique_ips", "unknown", "duplicates",
          "ips_3plus", "ips_5plus", "max_per_ip")
GUARDED = ("session", "session_data", "website_event", "event_data")


def target_id(source: UUID) -> UUID:
    return uuid5(source, "registration-totals-v1")


def destination():
    """The two DBs share a server and service identity. Never accept a destination URL."""
    from database import engine
    name = os.environ["SIGNUP_UMAMI_DATABASE"]
    source = UUID(os.environ["SIGNUP_UMAMI_SOURCE"])
    url = make_url(engine.url)
    if (url.get_backend_name() != "postgresql" or name == url.database
            or not re.fullmatch(r"[a-zA-Z0-9_]{1,63}", name)):
        raise ValueError("Invalid reporting database")
    return source, create_engine(url.set(database=name), hide_parameters=True,
                                 pool_pre_ping=True, pool_size=1, max_overflow=0,
                                 connect_args={"connect_timeout": 5})


def _site(conn, source):
    site = target_id(source)
    row = conn.execute(text("""
        SELECT w.user_id IS NOT NULL AND w.user_id=coalesce(s.user_id,s.created_by)
            AND w.team_id IS NULL AND w.name=:name AND w.domain=:domain
            AND NOT w.recorder_enabled AND w.deleted_at IS NULL
        FROM public.website w JOIN public.website s ON s.website_id=:source
        WHERE w.website_id=:site AND s.deleted_at IS NULL
    """), dict(site=site, source=source, name=NAME, domain=DOMAIN)).scalar_one_or_none()
    if row is not True:
        raise RuntimeError("Private registration site or owner mismatch")
    return site


def install(conn, source: UUID):
    """Explicit deployment step only. Caller owns the transaction."""
    site = target_id(source)
    conn.execute(text("SET LOCAL lock_timeout='2s'"))
    conn.execute(text("""
        INSERT INTO public.website(website_id, name, domain, user_id, created_by, updated_at)
        SELECT :site, :name, :domain, coalesce(user_id,created_by), coalesce(user_id,created_by), now()
        FROM public.website WHERE website_id=:source AND deleted_at IS NULL
          AND domain='entropydrop.com' AND coalesce(user_id,created_by) IS NOT NULL
        ON CONFLICT (website_id) DO NOTHING
    """), dict(site=site, source=source, name=NAME, domain=DOMAIN))
    _site(conn, source)
    # Collector writes cannot set a transaction-local PostgreSQL setting.
    conn.execute(text("""
        CREATE OR REPLACE FUNCTION public.ed_guard_signup_site()
        RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $body$
        BEGIN
          IF current_setting('ed.signup_writer',true) IS DISTINCT FROM NEW.website_id::text
          THEN RAISE EXCEPTION 'Private aggregate site' USING ERRCODE='42501'; END IF;
          RETURN NEW;
        END
        $body$
    """))
    for table in GUARDED:
        conn.execute(text(f"""
            CREATE OR REPLACE TRIGGER ed_guard_signup_site
            BEFORE INSERT OR UPDATE ON public.{table}
            FOR EACH ROW WHEN (NEW.website_id='{site}'::uuid)
            EXECUTE FUNCTION public.ed_guard_signup_site()
        """))
    return verify(conn, source)


def verify(conn, source):
    site = _site(conn, source)
    guarded = conn.execute(text("""
        SELECT c.relname FROM pg_catalog.pg_trigger t
        JOIN pg_catalog.pg_class c ON t.tgrelid=c.oid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND t.tgname='ed_guard_signup_site'
          AND t.tgenabled='O' AND position(:site in pg_get_triggerdef(t.oid))>0
    """), dict(site=str(site))).scalars()
    if set(guarded) != set(GUARDED):
        raise RuntimeError("Private registration site guard mismatch")
    return site


def properties(row):
    # Fail closed on invalid counts. Extra source columns are never copied.
    day = date.fromisoformat(row["date"])
    props = {key: row[key] for key in FIELDS}
    if any(type(v) is not int or v < 0 for v in props.values()) or type(row["partial"]) is not bool:
        raise ValueError("Invalid registration metrics")
    if (props["signups"] != props["covered"] + props["unknown"]
            or props["duplicates"] != props["covered"] - props["unique_ips"]
            or not props["ips_5plus"] <= props["ips_3plus"] <= props["unique_ips"]
            or props["max_per_ip"] > props["covered"]):
        raise ValueError("Inconsistent registration metrics")
    if props["covered"]:
        props["duplicate_pct"] = round(Decimal(100 * props["duplicates"]) / props["covered"], 2)
    return {"report_day": day.isoformat(), "period": "partial" if row["partial"] else "complete", **props}


def export(conn, source, rows):
    """Upsert a stable event, visit, session and properties per day, atomically."""
    conn.execute(text("SET LOCAL statement_timeout='8s'"))
    site = verify(conn, source)
    conn.execute(text("SELECT set_config('ed.signup_writer',:site,true)"), {"site": str(site)})
    # This synthetic session represents the publisher alone, never a visitor.
    session = uuid5(site, "daily-publisher")
    conn.execute(text("""
        INSERT INTO public.session(session_id,website_id) VALUES (:session,:site)
        ON CONFLICT (session_id) DO NOTHING
    """), dict(session=session, site=site))
    for row in rows:
        data = properties(row)
        day = data["report_day"]
        event = uuid5(site, day)
        # Each event belongs to its reporting day, including retries after midnight.
        when = min(datetime.now(timezone.utc), datetime.combine(date.fromisoformat(day), time(12), tzinfo=BEIJING))
        args = dict(site=site, session=session, event=event, visit=uuid5(event, "visit"),
                    path="/signups/" + day, stamp=when)
        conn.execute(text("""
            INSERT INTO public.website_event(event_id,website_id,session_id,visit_id,
                created_at,url_path,event_type,event_name)
            VALUES (:event,:site,:session,:visit,:stamp,:path,2,'signup_daily')
            ON CONFLICT (event_id) DO NOTHING
        """), args)
        items = []
        for key, value in data.items():
            numeric = not isinstance(value, str)
            items.append(dict(args, prop=uuid5(event, key), key=key, kind=2 if numeric else 1,
                              value=str(value), number=value if numeric else None))
        conn.execute(text("""
            INSERT INTO public.event_data AS d(event_data_id,website_id,website_event_id,
                data_key,data_type,string_value,number_value,created_at)
            VALUES (:prop,:site,:event,:key,:kind,:value,:number,:stamp)
            ON CONFLICT (event_data_id) DO UPDATE SET
                string_value=excluded.string_value, number_value=excluded.number_value
            WHERE d.website_id=excluded.website_id AND d.website_event_id=excluded.website_event_id
              AND d.string_value IS DISTINCT FROM excluded.string_value
        """), items)


def collect(days):
    from database import SessionLocal
    with SessionLocal.begin() as db:
        cleanup_signup_ips(db)
        return daily_signups(db, days)["rows"]


async def run():
    """Keep cleanup independent of the analytics database. Retry on the next tick."""
    report = None
    previous = None
    tick = 0
    while True:
        try:
            rows = await asyncio.to_thread(collect, 30 if tick == 0 else 2)
            if os.getenv("SIGNUP_UMAMI_DATABASE") and rows and (tick == 0 or rows != previous):
                if report is None:
                    report = await asyncio.to_thread(destination)
                source, engine = report

                def sync():
                    with engine.begin() as conn:
                        export(conn, source, rows)

                await asyncio.to_thread(sync)
                previous = rows[:2]
            tick = (tick + 1) % 60
        except Exception as exc:
            # Never log DSNs, SQL arguments or exception text.
            log.warning("Daily signup maintenance retry (%s)", type(exc).__name__)
        await asyncio.sleep(60)
