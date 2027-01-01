import os
from typing import Literal
from ipaddress import ip_address
from urllib.parse import unquote, urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Runtime mode. Production enables stricter startup validation.
    ENVIRONMENT: str = "development"
    CORS_ORIGINS: str = ""
    STRICT_CONFIG_VALIDATION: bool = False

    # Redis Config
    REDIS_URL: str = "redis://localhost:6379/0"
    GLOBAL_SOCKS_PROXY: str = ""
    # Deployment gate. Each Q8 entry point also needs its own Redis opt-in.
    SKIN_Q8_ENABLED: bool = False
    # Default values, should be configured in .env file
    # Format: postgresql://[user]:[password]@[host]:[port]/[db_name]
    DATABASE_URL: str = ""
    AUTO_CREATE_TABLES: bool = False
    DB_POOL_SIZE: int = 15
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 15
    DB_POOL_RECYCLE: int = 1800

    PET_LIMIT: int = Field(30, ge=1)
    # Raise only after the matching web bundle is available at all entry points.
    PET_MIN_CLIENT_VERSION: int = Field(1, ge=1, le=3)
    PET_PHOTO_ENABLED: bool | None = None
    PET_TEXT_ENABLED: bool = False
    PET_PHOTO_REDIS_URL: str = ""

    @field_validator("PET_PHOTO_ENABLED", "PET_TEXT_ENABLED", mode="before")
    @classmethod
    def explicit_photo_switch(cls, value, info):
        if value is not None and not isinstance(value, bool) and value not in ("true", "false"):
            raise ValueError(f"{info.field_name} must be true or false")
        return value

    # Per-instance API resource monitoring. Each API task publishes a short
    # heartbeat to Redis so the admin monitor can aggregate all replicas.
    BACKEND_METRICS_INTERVAL_SECONDS: int = 10
    BACKEND_METRICS_STALE_AFTER_SECONDS: int = 30
    BACKEND_METRICS_TTL_SECONDS: int = 120
    BACKEND_METRICS_HISTORY_HOURS: int = 12
    BACKEND_METRICS_HISTORY_BUCKET_SECONDS: int = 300
    
    # JWT Auth Config
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = ""
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    AUTH_SESSION_IDLE_DAYS: int = 7
    AUTH_SESSION_ABSOLUTE_DAYS: int = 90
    AUTH_SESSION_MAX_PER_USER: int = 10
    AUTH_SESSION_COOKIE_NAME: str = "ed_session"
    AUTH_SESSION_COOKIE_SECURE: bool = False
    AUTH_SESSION_COOKIE_DOMAIN: str = ""

    # Space uses the same JWT/users table. These settings identify the initial
    # persistent world and tune the integrated realtime WebSocket gateway.
    SPACE_DEFAULT_WORLD_ID: str = "00000000-0000-4000-8000-000000000001"
    SPACE_STANDALONE: bool = False
    SPACE_ACCOUNT_API_URL: str = ""
    SPACE_AGENT_VERIFICATION_URI: str = "https://entropydrop.com/space/authorize"
    SPACE_ACCOUNT_SERVICE_TOKEN: str = ""
    SPACE_IDENTITY_CACHE_SECONDS: int = 30
    SPACE_SERVICE_URL: str = ""
    SPACE_EDGE_TOKEN: str = ""
    SPACE_PUBLIC_API_URL: str = ""
    SPACE_OBJECT_DIR: str = "/var/lib/space/objects"
    SPACE_JOIN_TICKET_SECRET: str = ""
    # Paid hosting is not released. Both API access and worker execution require opt-in.
    SPACE_HOSTING_ENABLED: bool = False
    SPACE_WORLD_SEED: int = 20260827
    SPACE_WS_URL: str = "/space/ws/v2"
    SPACE_WS_ALLOWED_ORIGINS: str = ""
    SPACE_REALTIME_INPUT_HZ: int = 20
    SPACE_REALTIME_SNAPSHOT_HZ: int = 10
    SPACE_REALTIME_PERSIST_SECONDS: int = 5
    SPACE_REALTIME_AOI_RADIUS_CHUNKS: int = 16
    SPACE_REALTIME_REDIS_FANOUT_ENABLED: bool = True
    # Durable Space quotas. Short windows protect the shared write path while
    # the UTC-day budget is the player-facing allowance.
    SPACE_TERRAIN_BURST_LIMIT: int = 5_000
    SPACE_TERRAIN_HOURLY_LIMIT: int = 80_000
    SPACE_TERRAIN_DAILY_LIMIT: int = 100_000
    SPACE_TERRAIN_WORLD_SECOND_LIMIT: int = 5_000
    SPACE_TERRAIN_MAX_CHUNKS_PER_BATCH: int = 16
    SPACE_TERRAIN_MAX_ZONES_PER_BATCH: int = 4
    SPACE_TERRAIN_EDIT_RADIUS_CHUNKS: int = 8
    SPACE_TERRAIN_POSITION_GRACE_SECONDS: int = 30
    SPACE_TERRAIN_MAX_EVENT_BYTES: int = 16 * 1024 * 1024
    SPACE_TERRAIN_MAX_RESPONSE_BYTES: int = 16 * 1024 * 1024
    SPACE_ENTITY_MAX_TOTAL_BYTES_PER_OWNER: int = 128 * 1024 * 1024
    SPACE_ENTITY_MAX_RUNNING_PER_OWNER: int = 8
    SPACE_ENTITY_MAX_RUNNING_PER_WORLD: int = 64
    SPACE_ENTITY_MAX_RUNNING_PER_CHUNK: int = 16
    SPACE_ENTITY_CHECKPOINT_MINUTE_BYTES: int = 16 * 1024 * 1024
    SPACE_ENTITY_CHECKPOINT_DAILY_BYTES: int = 512 * 1024 * 1024
    SPACE_MARKET_MAX_RESOURCES_PER_OWNER: int = 100
    SPACE_MARKET_MAX_TOTAL_BYTES_PER_OWNER: int = 256 * 1024 * 1024
    SPACE_MARKET_DAILY_UPLOAD_BYTES: int = 64 * 1024 * 1024
    # Epoch-1 terrain batches carry a stable client timestamp. Their dedupe
    # receipts can be removed after this window; older epoch-0 receipts remain
    # indefinitely for compatibility with already-persisted browser outboxes.
    SPACE_TERRAIN_BATCH_RECEIPT_RETENTION_DAYS: int = 30
    
    # Google OAuth
    GOOGLE_CLIENT_ID: str = ""

    # AWS S3 / CDN
    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""
    AWS_REGION: str = ""
    AWS_BUCKET_NAME: str = ""
    AWS_PRIVATE_BUCKET_NAME: str = ""
    AWS_CDN_DOMAIN: str = ""
    AWS_CLOUDFRONT_DISTRIBUTION_ID: str = ""
    AWS_DOMAIN_NAME: str = ""

    # AWS Infrastructure (Self-managed)
    AWS_RDS_DB_IDENTIFIER: str = "ed-db"
    AWS_RDS_MASTER_USERNAME: str = "postgres"
    AWS_RDS_MASTER_PASSWORD: str = ""
    AWS_EC2_KEY_NAME: str = "ed-redis-key"
    AWS_EC2_SG_NAME: str = "ed-redis-sg"
    AWS_REDIS_PASSWORD: str = ""

    # Stripe Config
    STRIPE_SECRET_KEY: str = ""
    STRIPE_PUBLISHABLE_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_API_BASE: str = "https://api.stripe.com"
    # Enable after setting the Terms of Service URL in Stripe Dashboard -> Settings -> Public details.
    STRIPE_REQUIRE_TOS_CONSENT: bool = False
    # Digital products only. Set each product's tax classification before enabling Tax.
    STRIPE_DIGITAL_TAX_BEHAVIOR: Literal["disabled", "inclusive", "exclusive"] = "disabled"
    STRIPE_CREDITS_TAX_CODE: str = ""
    STRIPE_PRO_TAX_CODE: str = ""
    STRIPE_INVOICE_CREATION_ENABLED: bool = False

    # Fulfillment scope (comma-separated ISO-3166-1 alpha-2 country codes)
    SUPPORTED_SHIPPING_COUNTRIES: str = "*"

    # Public ledger sync
    LEDGER_SYNC_INTERVAL_SECONDS: int = 86400
    LEDGER_AWS_LOOKBACK_DAYS: int = 30

    ADMIN_EMAILS: str = "" # Comma separated list of admin emails
    TRUSTED_PROXY_CIDRS: str = "127.0.0.1/32,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16" # Comma separated CIDRs allowed to supply X-Forwarded-For/X-Real-IP
    RATELIMIT_ENABLED: bool = True

    model_config = SettingsConfigDict(
        env_file=os.getenv("ENV_FILE", ".env"), 
        env_file_encoding='utf-8',
        extra='ignore'
    )

settings = Settings()


def _production_validation_enabled() -> bool:
    env_file = os.getenv("ENV_FILE", "")
    environment = settings.ENVIRONMENT.strip().lower()
    return (
        settings.STRICT_CONFIG_VALIDATION
        or environment in {"prod", "production"}
        or "prod" in os.path.basename(env_file).lower()
    )


def pet_photo_development() -> bool:
    # Older ECS task definitions omit ENVIRONMENT. Never run the local sweep
    # on each replica or fall back to the developer tunnel on a managed task.
    if os.getenv("ECS_CONTAINER_METADATA_URI_V4") or os.getenv("AWS_EXECUTION_ENV", "").startswith("AWS_ECS_"):
        return False
    return settings.ENVIRONMENT.strip().lower() == "development" and not _production_validation_enabled()


def pet_photo_enabled() -> bool:
    if settings.SPACE_STANDALONE:
        return False
    if settings.PET_PHOTO_ENABLED is None:
        return pet_photo_development()
    return settings.PET_PHOTO_ENABLED


def _validate_photo_redis() -> None:
    # Different Redis databases still share persistence, so compare endpoints without credentials or DB numbers.
    def endpoint(url):
        return unquote(url.hostname or "").lower().rstrip("."), url.port if url.port is not None else 6379

    try:
        photo = urlsplit(settings.PET_PHOTO_REDIS_URL)
        host, port = endpoint(photo)
        primary = endpoint(urlsplit(settings.REDIS_URL))
    except ValueError:
        raise RuntimeError("Invalid PET_PHOTO_REDIS_URL") from None
    if (photo.scheme not in {"redis", "rediss"} or not host or not port or photo.query or photo.fragment
            or (photo.path not in ("", "/") and not photo.path[1:].isdecimal())):
        raise RuntimeError("PET_PHOTO_REDIS_URL must specify a dedicated Redis instance")
    if (host, port) == primary:
        raise RuntimeError("PET_PHOTO_REDIS_URL must use a different Redis instance from REDIS_URL")
    try:
        address = ip_address(host)
    except ValueError:
        local = host == "localhost" or host.endswith(".localhost")
    else:
        address = getattr(address, "ipv4_mapped", None) or address
        local = address.is_loopback or address.is_unspecified
    if local:
        raise RuntimeError("PET_PHOTO_REDIS_URL cannot use a loopback or unspecified address outside development")


def allowed_web_origins() -> list[str]:
    configured = [
        value.strip()
        for value in os.getenv("CORS_ORIGINS", settings.CORS_ORIGINS).split(",")
        if value.strip()
    ]
    if configured:
        return configured
    prod_origins = [
        "https://entropydrop.com",
        "https://www.entropydrop.com",
        "https://space.entropydrop.com",
    ]
    if _production_validation_enabled():
        return prod_origins
    return prod_origins + [
        "http://localhost:5173",
        "http://localhost:3000",
    ]


def validate_runtime_settings() -> None:
    if pet_photo_enabled() and not pet_photo_development():
        _validate_photo_redis()
    if not _production_validation_enabled():
        return

    errors = []
    placeholder_secrets = {
        "",
        "change-me",
        "change-me-to-a-long-random-secret",
        "secret",
        "jwt-secret",
    }

    if settings.SPACE_STANDALONE:
        if not settings.DATABASE_URL or settings.DATABASE_URL.startswith("sqlite"):
            errors.append("DATABASE_URL must point to local PostgreSQL")
        if not settings.REDIS_URL:
            errors.append("REDIS_URL must be configured")
        if not settings.SPACE_ACCOUNT_API_URL.startswith("https://"):
            errors.append("SPACE_ACCOUNT_API_URL must use HTTPS")
        for name in ("SPACE_ACCOUNT_SERVICE_TOKEN", "SPACE_JOIN_TICKET_SECRET"):
            if len(getattr(settings, name)) < 32:
                errors.append(f"{name} must contain at least 32 characters")
        if not settings.SPACE_PUBLIC_API_URL.startswith("https://"):
            errors.append("SPACE_PUBLIC_API_URL must use HTTPS")
        if errors:
            raise RuntimeError("Invalid Space configuration: " + "; ".join(errors))
        return

    jwt_secret = settings.JWT_SECRET_KEY.strip()
    if jwt_secret.lower() in placeholder_secrets or len(jwt_secret) < 32:
        errors.append("JWT_SECRET_KEY must be a non-placeholder secret of at least 32 characters")

    if settings.JWT_ALGORITHM not in {"HS256", "HS384", "HS512"}:
        errors.append("JWT_ALGORITHM must be one of HS256, HS384, or HS512")

    if settings.ACCESS_TOKEN_EXPIRE_MINUTES <= 0:
        errors.append("ACCESS_TOKEN_EXPIRE_MINUTES must be greater than 0")

    if settings.AUTH_SESSION_IDLE_DAYS <= 0:
        errors.append("AUTH_SESSION_IDLE_DAYS must be greater than 0")

    if settings.AUTH_SESSION_ABSOLUTE_DAYS < settings.AUTH_SESSION_IDLE_DAYS:
        errors.append("AUTH_SESSION_ABSOLUTE_DAYS must be at least AUTH_SESSION_IDLE_DAYS")

    if settings.AUTH_SESSION_MAX_PER_USER <= 0:
        errors.append("AUTH_SESSION_MAX_PER_USER must be greater than 0")

    if not settings.AUTH_SESSION_COOKIE_SECURE:
        errors.append("AUTH_SESSION_COOKIE_SECURE must be enabled in production")

    if not settings.DATABASE_URL or settings.DATABASE_URL.startswith("sqlite"):
        errors.append("DATABASE_URL must point to a production database")

    if not settings.REDIS_URL:
        errors.append("REDIS_URL must be configured")

    positive_space_limits = {
        "SPACE_TERRAIN_BURST_LIMIT": settings.SPACE_TERRAIN_BURST_LIMIT,
        "SPACE_TERRAIN_HOURLY_LIMIT": settings.SPACE_TERRAIN_HOURLY_LIMIT,
        "SPACE_TERRAIN_DAILY_LIMIT": settings.SPACE_TERRAIN_DAILY_LIMIT,
        "SPACE_TERRAIN_WORLD_SECOND_LIMIT": settings.SPACE_TERRAIN_WORLD_SECOND_LIMIT,
        "SPACE_TERRAIN_MAX_CHUNKS_PER_BATCH": settings.SPACE_TERRAIN_MAX_CHUNKS_PER_BATCH,
        "SPACE_TERRAIN_MAX_ZONES_PER_BATCH": settings.SPACE_TERRAIN_MAX_ZONES_PER_BATCH,
        "SPACE_TERRAIN_EDIT_RADIUS_CHUNKS": settings.SPACE_TERRAIN_EDIT_RADIUS_CHUNKS,
        "SPACE_TERRAIN_MAX_EVENT_BYTES": settings.SPACE_TERRAIN_MAX_EVENT_BYTES,
        "SPACE_TERRAIN_MAX_RESPONSE_BYTES": settings.SPACE_TERRAIN_MAX_RESPONSE_BYTES,
        "SPACE_ENTITY_MAX_TOTAL_BYTES_PER_OWNER": settings.SPACE_ENTITY_MAX_TOTAL_BYTES_PER_OWNER,
        "SPACE_ENTITY_MAX_RUNNING_PER_OWNER": settings.SPACE_ENTITY_MAX_RUNNING_PER_OWNER,
        "SPACE_ENTITY_MAX_RUNNING_PER_WORLD": settings.SPACE_ENTITY_MAX_RUNNING_PER_WORLD,
        "SPACE_ENTITY_MAX_RUNNING_PER_CHUNK": settings.SPACE_ENTITY_MAX_RUNNING_PER_CHUNK,
        "SPACE_ENTITY_CHECKPOINT_MINUTE_BYTES": settings.SPACE_ENTITY_CHECKPOINT_MINUTE_BYTES,
        "SPACE_ENTITY_CHECKPOINT_DAILY_BYTES": settings.SPACE_ENTITY_CHECKPOINT_DAILY_BYTES,
        "SPACE_MARKET_MAX_RESOURCES_PER_OWNER": settings.SPACE_MARKET_MAX_RESOURCES_PER_OWNER,
        "SPACE_MARKET_MAX_TOTAL_BYTES_PER_OWNER": settings.SPACE_MARKET_MAX_TOTAL_BYTES_PER_OWNER,
        "SPACE_MARKET_DAILY_UPLOAD_BYTES": settings.SPACE_MARKET_DAILY_UPLOAD_BYTES,
    }
    for name, value in positive_space_limits.items():
        if value <= 0:
            errors.append(f"{name} must be greater than 0")

    if not settings.GOOGLE_CLIENT_ID:
        errors.append("GOOGLE_CLIENT_ID must be configured")

    space_service_token = settings.SPACE_ACCOUNT_SERVICE_TOKEN.strip()
    if space_service_token and (
        space_service_token.lower() in placeholder_secrets or len(space_service_token) < 32
    ):
        errors.append(
            "SPACE_ACCOUNT_SERVICE_TOKEN must be a non-placeholder secret of at least 32 characters"
        )

    if settings.AWS_CDN_DOMAIN.strip() and not settings.AWS_CLOUDFRONT_DISTRIBUTION_ID.strip():
        errors.append(
            "AWS_CLOUDFRONT_DISTRIBUTION_ID must be configured when AWS_CDN_DOMAIN is set"
        )

    if errors:
        raise RuntimeError("Invalid production configuration: " + "; ".join(errors))


validate_runtime_settings()
