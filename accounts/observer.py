"""Deployed first-party network observation endpoint.

The endpoint is disabled unless a dedicated signing key and
at least one exact loopback origin are configured. Responses never carry
credentials, login data or caller-supplied addresses.

The rate limit below is process-local. A multi-worker deployment needs an
approved ingress limit or a shared limiter before activation; the Django cache
alone is not deployment-wide.
"""

import logging
import re
import time
from ipaddress import ip_address
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse, JsonResponse

from accounts.observation_proof import (
    MAX_LIFETIME,
    is_public_address,
    public_key_from_private,
    sign_envelope,
)
from accounts.sign_in_network import IPSource, approximate_location, resolve_ip

logger = logging.getLogger(__name__)

OBSERVATION_PATH = "/accounts/network-observation/"
CHALLENGE_HEADER = "X-Observation-Challenge"
RATE_LIMIT = 30
RATE_WINDOW = 60
_RATE_CACHE_PREFIX = "accounts.observer.rate."
_CHALLENGE_PATTERN = re.compile(r"\A[A-Za-z0-9_-]{43}\Z")


def _response(status: int) -> HttpResponse:
    response = HttpResponse(status=status)
    response["Cache-Control"] = "no-store"
    response["Vary"] = "Origin"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _cors(response: HttpResponse, origin: str) -> HttpResponse:
    response["Access-Control-Allow-Origin"] = origin
    return response


def loopback_origin(value: str) -> bool:
    if not re.fullmatch(r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[1-9][0-9]{0,4})?", value):
        return False
    try:
        return urlsplit(value).port != 0
    except ValueError:
        return False


def _configuration() -> tuple[str, tuple[str, ...], str] | None:
    private_key = getattr(settings, "SIGN_IN_OBSERVER_PRIVATE_KEY", "") or ""
    configured = getattr(settings, "SIGN_IN_OBSERVER_ORIGINS", ()) or ()
    issuer = (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    if not private_key or not issuer.startswith("https://") or not isinstance(configured, (list, tuple)):
        return None
    origins = tuple(
        dict.fromkeys(
            value.strip().rstrip("/")
            for value in configured
            if isinstance(value, str) and loopback_origin(value.strip().rstrip("/"))
        )
    )
    if not origins:
        return None
    try:
        public_key_from_private(private_key)
    except (ValueError, TypeError):
        logger.warning("SIGN_IN_OBSERVER_PRIVATE_KEY is not a raw Ed25519 key; observation is disabled.")
        return None
    return private_key, origins, issuer


def _rate_limited(address: str) -> bool:
    window = int(time.time() // RATE_WINDOW)
    key = f"{_RATE_CACHE_PREFIX}{address}:{window}"
    if cache.add(key, 1, RATE_WINDOW * 2):
        return False
    try:
        count = cache.incr(key)
    except ValueError:
        cache.set(key, 1, RATE_WINDOW * 2)
        return False
    return count > RATE_LIMIT


def _observed_address(request: HttpRequest) -> tuple[str, IPSource] | None:
    address, source = resolve_ip(request)
    if source not in (IPSource.PEER, IPSource.FORWARDED):
        return None
    try:
        parsed = ip_address(address)
    except ValueError:
        return None
    if str(parsed) != address or not is_public_address(parsed):
        return None
    return address, source


def observe(request: HttpRequest) -> HttpResponse:
    """Return a signed observation envelope for an allowed loopback page."""
    configuration = _configuration()
    if configuration is None:
        return _response(404)
    private_key, origins, issuer = configuration

    method = request.method.upper()
    origin = request.headers.get("Origin", "")
    allowed = bool(origin) and origin in origins
    if not allowed:
        return _response(403)

    if request.META.get('QUERY_STRING'):
        return _cors(_response(400), origin)

    if method == "OPTIONS":
        response = _cors(_response(204), origin)
        response["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        response["Access-Control-Allow-Headers"] = CHALLENGE_HEADER
        response["Access-Control-Max-Age"] = "600"
        return response

    if method != "GET":
        response = _cors(_response(405), origin)
        response["Allow"] = "GET, OPTIONS"
        return response

    challenge = (request.headers.get(CHALLENGE_HEADER) or "").strip()
    if not _CHALLENGE_PATTERN.fullmatch(challenge):
        return _cors(_response(400), origin)

    observed = _observed_address(request)
    if observed is None:
        return _cors(_response(204), origin)
    address, source = observed

    if _rate_limited(address):
        response = _cors(_response(429), origin)
        response["Retry-After"] = str(RATE_WINDOW)
        return response

    observed_at = int(time.time())
    try:
        envelope = sign_envelope(
            private_key=private_key,
            issuer=issuer,
            origin=origin,
            challenge=challenge,
            ip=address,
            observed_at=observed_at,
            expires_at=observed_at + MAX_LIFETIME,
            location=approximate_location(address, source),
        )
    except (ValueError, TypeError):
        logger.warning("Network observation could not be signed; check observer configuration.")
        return _cors(_response(404), origin)

    response = JsonResponse(envelope)
    response["Cache-Control"] = "no-store"
    response["Vary"] = "Origin"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Content-Type-Options"] = "nosniff"
    return _cors(response, origin)
