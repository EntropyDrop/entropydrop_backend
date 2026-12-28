from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from redis import Redis
from sqlalchemy import text

from database import engine
import models
import pet_photo
from routers import (
    address,
    figure_admin,
    figure_catalog,
    auth,
    collections,
    credit,
    forum,
    generate,
    ledger,
    monitor,
    order,
    pets,
    space_billing,
    space_accounts,
    space_agent_auth,
    webhooks,
)
from config import _production_validation_enabled, allowed_web_origins, pet_photo_development, settings
from instance_monitor import run_backend_instance_heartbeat

from slowapi.errors import RateLimitExceeded
from http_middleware import (
    PET_CODEX_REQUEST_BODY_LIMIT_BYTES, is_pet_codex_upload, log_path, redact_codex_access_log,
)
from rate_limit import ApplicationLimitMiddleware, limiter, ensure_rate_limit_headers
from space.proxy import router as space_proxy_router, validate_space_path
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)
logging.getLogger("uvicorn.access").addFilter(redact_codex_access_log)

if settings.AUTO_CREATE_TABLES:
    models.Base.metadata.create_all(bind=engine)


readiness_redis = Redis.from_url(
    settings.REDIS_URL,
    health_check_interval=20,
    socket_timeout=3,
    socket_connect_timeout=3,
    retry_on_timeout=True,
)


def check_readiness_dependencies():
    status = {
        "database": "ok",
        "redis": "ok",
    }

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        status["database"] = f"error: {exc.__class__.__name__}"

    try:
        readiness_redis.ping()
    except Exception as exc:
        status["redis"] = f"error: {exc.__class__.__name__}"

    return status


@asynccontextmanager
async def lifespan(app: FastAPI):
    interval_seconds = max(2, settings.BACKEND_METRICS_INTERVAL_SECONDS)
    stale_after_seconds = max(1, settings.BACKEND_METRICS_STALE_AFTER_SECONDS)
    task = asyncio.create_task(
        run_backend_instance_heartbeat(
            readiness_redis,
            interval_seconds,
            max(
                settings.BACKEND_METRICS_TTL_SECONDS,
                interval_seconds * 3,
                stale_after_seconds + 1,
            ),
            check_readiness_dependencies,
            max(1, settings.BACKEND_METRICS_HISTORY_HOURS),
            max(60, settings.BACKEND_METRICS_HISTORY_BUCKET_SECONDS),
        )
    )
    # Outside local development only the background singleton sweeps pending receipts.
    photo_task = None
    if pet_photo.enabled() and pet_photo_development():
        photo_task = asyncio.create_task(pet_photo.reconcile_loop())
    app.state.backend_instance_monitor_task = task
    try:
        yield
    finally:
        if photo_task:
            photo_task.cancel()
            await asyncio.gather(photo_task, return_exceptions=True)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass



app = FastAPI(
    title="ED Backend API",
    description="Backend services for the ED project",
    version="0.1.0",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)

app.state.limiter = limiter

DEFAULT_REQUEST_BODY_LIMIT_BYTES = 512 * 1024
SPACE_MARKET_REQUEST_BODY_LIMIT_BYTES = 9 * 1024 * 1024
SPACE_ENTITY_REQUEST_BODY_LIMIT_BYTES = 17 * 1024 * 1024


def _safe_space_path(request: Request) -> str | None:
    try:
        return validate_space_path(request.url.path, request.scope.get("raw_path"))
    except ValueError:
        return None


def _is_space_market_publish(request: Request) -> bool:
    path = _safe_space_path(request)
    return (
        path is not None
        and request.method == "POST"
        and path.rstrip("/") == "/space/api/v2/market/resources"
    )


def _is_space_entity_definition_write(request: Request) -> bool:
    safe_path = _safe_space_path(request)
    if safe_path is None:
        return False
    path = safe_path.rstrip("/")
    return (
        path.startswith("/space/api/v2/worlds/")
        and (
            (
                request.method == "POST"
                and (path.endswith("/entities") or path.endswith("/entities/browser"))
            )
            or (request.method == "PUT" and path.endswith("/checkpoint"))
        )
    )


def _request_too_large_response(request_kind: str) -> JSONResponse:
    if request_kind == "codex":
        return JSONResponse(status_code=413, content={"detail": "codex_atlas_too_large"})
    if request_kind == "market":
        return JSONResponse(
            status_code=413,
            content={"detail": {
                "code": "MARKET_RESOURCE_TOO_LARGE",
                "message": "Market resources may not exceed 8 MiB after canonicalization.",
            }},
        )
    if request_kind == "entity":
        return JSONResponse(
            status_code=413,
            content={"detail": {
                "code": "ENTITY_DEFINITION_TOO_LARGE",
                "message": "The entity definition or checkpoint exceeds the request limit.",
            }},
        )
    return JSONResponse(
        status_code=413,
        content={"detail": "Request entity too large (Max 512KB)"},
    )

def log_unhandled_exception(exc):
    logger.error(
        "Unhandled request error",
        exc_info=(type(exc), exc, exc.__traceback__),
    )

@app.middleware("http")
async def limit_upload_size(request: Request, call_next):
    is_market_publish = _is_space_market_publish(request)
    is_entity_write = _is_space_entity_definition_write(request)
    if request.method in ["POST", "PUT", "PATCH"]:
        request_kind = "market" if is_market_publish else "entity" if is_entity_write else "default"
        if is_pet_codex_upload(request):
            request_kind = "codex"
        limit = {
            "codex": PET_CODEX_REQUEST_BODY_LIMIT_BYTES,
            "market": SPACE_MARKET_REQUEST_BODY_LIMIT_BYTES,
            "entity": SPACE_ENTITY_REQUEST_BODY_LIMIT_BYTES,
            "default": DEFAULT_REQUEST_BODY_LIMIT_BYTES,
        }[request_kind]
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                declared_length = int(content_length)
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header"})
            if declared_length < 0:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header"})
            if declared_length > limit:
                return _request_too_large_response(request_kind)

        received = 0
        buffered_messages = []
        original_receive = request._receive
        while True:
            message = await original_receive()
            if message.get("type") != "http.request":
                buffered_messages.append(message)
                break
            received += len(message.get("body", b""))
            if received > limit:
                return _request_too_large_response(request_kind)
            buffered_messages.append(message)
            if not message.get("more_body", False):
                break

        message_index = 0

        async def replay_receive():
            nonlocal message_index
            if message_index < len(buffered_messages):
                message = buffered_messages[message_index]
                message_index += 1
                return message
            return await original_receive()

        request._receive = replay_receive
    try:
        return await call_next(request)
    except Exception as exc:
        log_unhandled_exception(exc)
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"}
        )

def rate_limit_exceeded_handler(request, exc):
    from rate_limit import get_real_remote_address
    client_ip = get_real_remote_address(request)
    logger.warning("Rate limit exceeded: client_ip=%s path=%s detail=%s", client_ip, log_path(request.url.path), exc)
    response = JSONResponse(
        status_code=429,
        content={"detail": "Too many requests."}
    )
    return request.app.state.limiter._inject_headers(
        response,
        getattr(request.state, "view_rate_limit", None),
    )

app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc):
    log_unhandled_exception(exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"}
    )

# Middleware registration order matters in Starlette: the last registered
# middleware runs outermost. Register rate limiting inside CORS so 429/413/500
# responses always receive CORS and security headers.
app.add_middleware(ApplicationLimitMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)
app.middleware("http")(ensure_rate_limit_headers)


@app.middleware("http")
async def agent_authorization_no_store(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path.rstrip("/")
    if (
        path == "/space/api/v2/agent-authorizations"
        or path.startswith("/space/api/v2/agent-authorizations/")
    ):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


@app.middleware("http")
async def security_response_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if _production_validation_enabled():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


# CORS configuration — registered last (outermost) so 429s and error responses carry CORS headers.
_cors_origins = allowed_web_origins()

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "Retry-After",
        "Server-Timing",
    ],
)



# Core routers providing /api/... endpoints
core_routers = [
    auth.router,
    generate.router,
    collections.router,
    *([pet_photo.router] if pet_photo.enabled() else []),
    pets.router,
    address.router,
    order.router,
    figure_admin.router,
    figure_catalog.router,
    webhooks.router,
    monitor.router,
    ledger.router,
    ledger.legacy_open_router,
    forum.router,
    credit.router,
]

# Standard API routes (e.g. /api/auth/..., /api/generate, /api/credits/...)
for router in core_routers:
    app.include_router(router)

# Legacy compatibility routes (e.g. /skin/api/...)
for router in core_routers:
    app.include_router(router, prefix="/skin")

app.include_router(space_billing.router)
# Account-owned API keys and billing stay here; world requests always cross the gateway.
app.include_router(space_accounts.api_key_router)
app.include_router(space_agent_auth.router)
app.include_router(space_proxy_router)



@app.get("/")
@app.get("/api")
@app.get("/skin")
@limiter.exempt
async def root():
    return {"message": "Welcome to ED Backend API!"}

@app.get("/health")
@app.get("/api/health")
@app.get("/skin/api/health")
@limiter.exempt
async def health_check():
    return {"status": "ok", "service": "ed_backend"}

@app.get("/ready")
@app.get("/api/ready")
@app.get("/skin/api/ready")
@limiter.exempt
async def readiness_check():
    dependencies = await asyncio.to_thread(check_readiness_dependencies)
    ready = all(value == "ok" for value in dependencies.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "dependencies": dependencies,
        }
    )

@app.get("/version")
@app.get("/api/version")
@app.get("/skin/api/version")
@limiter.exempt
async def get_version():
    return {
        "version": app.version,
        "deploy_time": os.getenv("DEPLOY_TIME", "unknown"),
        "git_commit": os.getenv("GIT_COMMIT", "unknown")
    }
