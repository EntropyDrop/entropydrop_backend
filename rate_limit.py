from fastapi import Request
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware, _get_route_name, sync_check_limits
from starlette.routing import Match
import inspect
import ipaddress
import itertools
import jwt
from config import settings


def _find_first_route_handler(routes, scope):
    """Match Starlette's first-match routing order (avoids catch-all masking)."""
    for route in routes:
        match, _ = route.matches(scope)
        if match == Match.FULL and hasattr(route, "endpoint"):
            return route.endpoint
    return None


def _is_account_owned_space_path(path: str) -> bool:
    trimmed = path.rstrip("/")
    return (
        trimmed == "/space/api/v2/api-keys"
        or trimmed.startswith("/space/api/v2/api-keys/")
        or trimmed == "/space/api/v2/agent-authorizations"
        or trimmed.startswith("/space/api/v2/agent-authorizations/")
    )


class HeaderSafeLimiter(Limiter):
    """Let middleware add headers when an endpoint returns a plain JSON value."""

    def _check_application_limits(self, request, endpoint_func=None):
        """Enforce application-wide limits before dependencies/validation run."""
        if not self.enabled or not self._application_limits:
            return
        endpoint_func_name = (
            f"{endpoint_func.__module__}.{endpoint_func.__name__}"
            if endpoint_func
            else ""
        )
        if (
            (
                endpoint_func_name
                and endpoint_func_name in self._exempt_routes
                and not _is_account_owned_space_path(request.url.path)
            )
            or any(fn() for fn in self._request_filters)
        ):
            return
        try:
            if self._storage_dead and self._fallback_limiter:
                if self._Limiter__should_check_backend() and self._storage.check():
                    self.logger.info("Rate limit storage recovered")
                    self._storage_dead = False
                    self._Limiter__check_backend_count = 0
                else:
                    fallback_limits = list(itertools.chain(*self._in_memory_fallback))
                    self._Limiter__evaluate_limits(request, "global", fallback_limits)
                    return
            app_limits = list(itertools.chain(*self._application_limits))
            self._Limiter__evaluate_limits(request, "global", app_limits)
        except Exception as exc:
            if isinstance(exc, RateLimitExceeded):
                raise
            if self._in_memory_fallback_enabled and not self._storage_dead:
                self.logger.warning(
                    "Rate limit storage unreachable - falling back to in-memory storage"
                )
                self._storage_dead = True
                self._check_application_limits(request, endpoint_func)
            elif self._swallow_errors:
                self.logger.exception("Failed to rate limit. Swallowing error")
            else:
                raise

    def _check_request_limit(self, request, endpoint_func, in_middleware=True):
        # SlowAPI's middleware skips routes that use @limit, and its decorator
        # normally checks route/default limits only. Enforce application limits
        # here only if ApplicationLimitMiddleware has not already checked them
        # (for example, in tests mounting vanilla SlowAPIMiddleware).
        if (
            not in_middleware
            and not getattr(request.state, "_application_limits_checked", False)
            and self.enabled
            and self._application_limits
        ):
            self._check_application_limits(request, endpoint_func)
            request.state._application_limits_checked = True
        return super()._check_request_limit(request, endpoint_func, in_middleware)

    def _inject_headers(self, response, current_limit):
        # SlowAPI's decorator tries to inject into an explicit ``response``
        # argument before FastAPI has converted a dict/model to a Response. The
        # outer middleware performs the same injection on the real Response.
        if response is None:
            return response
        try:
            return super()._inject_headers(response, current_limit)
        except Exception:
            # Header telemetry must never turn a successfully handled request
            # into a 500 when the rate-limit backend cannot report its window.
            self.logger.warning("Could not add rate-limit response headers", exc_info=True)
            return response


class ApplicationLimitMiddleware(SlowAPIMiddleware):
    """Enforce application_limits on all non-exempt routes before 401/422 validation."""

    async def dispatch(self, request: Request, call_next):
        app = request.app
        limiter_instance = app.state.limiter

        if not limiter_instance.enabled:
            return await call_next(request)

        handler = _find_first_route_handler(app.routes, request.scope)
        handler_name = _get_route_name(handler) if handler is not None else ""

        if (
            handler is not None
            and handler_name in limiter_instance._exempt_routes
            and not _is_account_owned_space_path(request.url.path)
        ):
            return await call_next(request)

        # Routes with @limiter.limit, unmatched paths, or account-owned Space
        # fallthroughs (which hit the @limiter.exempt catch-all proxy handler)
        # cannot use stock sync_check_limits. Enforce application_limits here
        # before FastAPI runs auth dependencies or body validation.
        if (
            handler is None
            or handler_name in limiter_instance._route_limits
            or handler_name in limiter_instance._exempt_routes
        ):
            if limiter_instance._auto_check and not getattr(
                request.state, "_application_limits_checked", False
            ):
                try:
                    limiter_instance._check_application_limits(request, handler)
                    request.state._application_limits_checked = True
                except RateLimitExceeded as exc:
                    exception_handler = app.exception_handlers.get(
                        type(exc), _rate_limit_exceeded_handler
                    )
                    if inspect.iscoroutinefunction(exception_handler):
                        return await exception_handler(request, exc)
                    return exception_handler(request, exc)
            return await call_next(request)

        error_response, should_inject_headers = sync_check_limits(
            limiter_instance, request, handler, app
        )
        request.state._application_limits_checked = True
        if error_response is not None:
            return error_response

        response = await call_next(request)
        current_limit = getattr(request.state, "view_rate_limit", None)
        if should_inject_headers and current_limit is not None:
            response = limiter_instance._inject_headers(response, current_limit)
        return response


def _trusted_proxy_networks():
    networks = []
    for raw_cidr in settings.TRUSTED_PROXY_CIDRS.split(","):
        cidr = raw_cidr.strip()
        if not cidr:
            continue
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return networks


def _client_host(request: Request) -> str:
    if request.client:
        return request.client.host
    return "127.0.0.1"


def _is_trusted_proxy(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in network for network in _trusted_proxy_networks())


def _valid_ip(value: str | None) -> str | None:
    if not value:
        return None
    candidate = value.strip()
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    return str(address)


def _forwarded_client_ip(value: str | None) -> str | None:
    """Return the first untrusted hop in a validated X-Forwarded-For chain."""
    if not value:
        return None

    addresses = []
    for raw_address in value.split(","):
        address = _valid_ip(raw_address)
        if address is None:
            # Do not partially trust a malformed chain. A trusted proxy may still
            # provide a separately validated X-Real-IP fallback.
            return None
        addresses.append(address)

    # Proxies append addresses on the right. Peeling trusted hops from that end
    # prevents a client-supplied prefix from becoming the rate-limit identity.
    for address in reversed(addresses):
        if not _is_trusted_proxy(address):
            return address
    return addresses[0] if addresses else None


def get_real_remote_address(request: Request) -> str:
    """
    Get the client IP address, only trusting proxy headers from configured proxies.
    """
    client_host = _client_host(request)
    if not _is_trusted_proxy(client_host):
        return client_host

    forwarded_ip = _forwarded_client_ip(request.headers.get("X-Forwarded-For"))
    if forwarded_ip:
        return forwarded_ip

    real_ip = _valid_ip(request.headers.get("X-Real-IP"))
    if real_ip:
        return real_ip

    return client_host


def get_authenticated_or_remote_address(request: Request) -> str:
    """Use the authenticated account principal or verified Bearer JWT, otherwise the IP."""
    principal = getattr(request.state, "rate_limit_principal", None)
    if principal:
        return str(principal)

    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token:
        try:
            payload = jwt.decode(
                token,
                settings.JWT_SECRET_KEY,
                algorithms=[settings.JWT_ALGORITHM],
            )
            if payload.get("type") in (None, "access") and payload.get("sub"):
                return f"user:{payload['sub']}"
        except jwt.PyJWTError:
            pass

    return get_real_remote_address(request)


async def ensure_rate_limit_headers(request: Request, call_next):
    """Add headers for decorated routes that return dicts or Pydantic models."""
    response = await call_next(request)
    current_limit = getattr(request.state, "view_rate_limit", None)
    if current_limit is not None and "X-RateLimit-Limit" not in response.headers:
        return request.app.state.limiter._inject_headers(response, current_limit)
    return response


limiter = HeaderSafeLimiter(
    key_func=get_real_remote_address,
    default_limits=["60/minute", "1000/hour", "4000/day"],
    application_limits=["300/minute", "10000/hour"],
    headers_enabled=True,
    storage_uri=settings.REDIS_URL,
    in_memory_fallback_enabled=True,
    enabled=settings.RATELIMIT_ENABLED,
    key_style="endpoint",
)
