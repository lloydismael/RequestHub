"""Optional, one-off device location offer for a successful web sign-in.

The offer is created from ``RoleLoginView`` against the exact row written by
``record_sign_in``. The authenticated session carries three short-lived values:
the prompt token (``device_location_offer``), the exact ``SignInLog`` primary
key (``device_location_log``) and the deadline in epoch milliseconds
(``device_location_expires``). The completion reference is bound to the same
log row and survives the prompt-token removal, so password-change session
rotation keeps the offer without falling back to a newest-log lookup.

Every state change is a single conditional database write, so concurrent tabs
and concurrent requests cannot both win. Middleware clears expired session
state from the stored timestamp without touching the database.
"""

from __future__ import annotations

import json
import logging
import math
import secrets
import time
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings
from django.db import DatabaseError, transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from accounts.models import SignInDeviceLocation, SignInLog

logger = logging.getLogger(__name__)

OFFER_SESSION_KEY = "device_location_offer"
LOG_SESSION_KEY = "device_location_log"
EXPIRES_SESSION_KEY = "device_location_expires"
REFERENCE_SESSION_KEY = "device_location_reference"
_SESSION_KEYS = (OFFER_SESSION_KEY, LOG_SESSION_KEY, EXPIRES_SESSION_KEY, REFERENCE_SESSION_KEY)

OFFER_LIFETIME = timedelta(minutes=5)
CLOCK_SKEW = timedelta(seconds=30)
MAX_OFFER_BYTES = 256
MAX_COMPLETE_BYTES = 1024
MAX_TOKEN_LENGTH = 128
_MAX_ACCURACY_METERS = 10**10

_READING_KEYS = frozenset({"latitude", "longitude", "accuracy", "timestamp"})
_CAPTURED_KEYS = frozenset({"reference", "status"}) | _READING_KEYS
_FAILURE_KEYS = frozenset({"reference", "status"})
_FAILURE_STATUSES = frozenset(status.value for status in SignInDeviceLocation.FAILURE_STATUSES)


def enabled() -> bool:
    """Whether new sign-ins may start an offer. Existing records stay readable."""
    return bool(getattr(settings, "SIGN_IN_DEVICE_LOCATION_ENABLED", False))


def _now_ms() -> int:
    return int(time.time() * 1000)


def _deadline_ms(expires_at: datetime) -> int:
    return int(expires_at.timestamp() * 1000)


def _response(status: int) -> HttpResponse:
    return HttpResponse(status=status, headers={'Referrer-Policy': 'no-referrer'})


def _valid_token(value) -> bool:
    return isinstance(value, str) and value.isascii() and 1 <= len(value) <= MAX_TOKEN_LENGTH


def _session_has_state(session) -> bool:
    return any(session.get(key) is not None for key in _SESSION_KEYS)


def _session_deadline(session) -> int | None:
    value = session.get(EXPIRES_SESSION_KEY)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def discard_offer(request: HttpRequest) -> None:
    """Forget the session-side offer only; a recorded result is never deleted."""
    session = getattr(request, "session", None)
    if session is None:
        return
    for key in _SESSION_KEYS:
        session.pop(key, None)


def clear_prompt(session) -> None:
    """The prompt token is single-use; the completion reference stays bound."""
    session.pop(OFFER_SESSION_KEY, None)


def start_offer(request: HttpRequest) -> None:
    """Start the five-minute offer for the row created by this login.

    Failures never block authentication or its sign-in log.
    """
    discard_offer(request)
    try:
        _start_offer(request)
    except DatabaseError:
        logger.error("Sign-in device location offer could not be created.")


def _start_offer(request: HttpRequest) -> None:
    if not enabled():
        return
    session = request.session
    user = request.user
    log = getattr(request, "_sign_in_log", None)
    if not user.is_authenticated or log is None:
        return
    expires_at = log.started_at + OFFER_LIFETIME
    if (
        log.outcome != SignInLog.Outcome.SIGNED_IN
        or log.user_id != user.pk
        or log.signed_out_at is not None
        or expires_at <= timezone.now()
    ):
        return
    with transaction.atomic():
        SignInDeviceLocation.objects.create(log=log, expires_at=expires_at)
    session[OFFER_SESSION_KEY] = secrets.token_urlsafe(32)
    session[LOG_SESSION_KEY] = log.pk
    session[EXPIRES_SESSION_KEY] = _deadline_ms(expires_at)
    # Created with the offer so the winning completion never needs a session write
    # that a concurrent page request could overwrite.
    session[REFERENCE_SESSION_KEY] = secrets.token_urlsafe(32)


def _bound_record(request: HttpRequest) -> SignInDeviceLocation | None:
    """Return the record for the log id held in this session, never a newest-row guess."""
    session = getattr(request, "session", None)
    user = getattr(request, "user", None)
    if session is None or user is None or not user.is_authenticated:
        return None
    log_id = session.get(LOG_SESSION_KEY)
    if isinstance(log_id, bool) or not isinstance(log_id, int) or log_id <= 0:
        return None
    return (
        SignInDeviceLocation.objects.filter(
            log_id=log_id,
            log__user=user,
            log__outcome=SignInLog.Outcome.SIGNED_IN,
            log__signed_out_at__isnull=True,
        )
        .select_related("log")
        .first()
    )


def _refresh_offer(request: HttpRequest) -> None:
    """Clear session state from the stored deadline only. Never queries."""
    session = request.session
    deadline = _session_deadline(session)
    if deadline is None or deadline <= _now_ms():
        discard_offer(request)
        return
    if not _valid_token(session.get(OFFER_SESSION_KEY)) and not _valid_token(
        session.get(REFERENCE_SESSION_KEY)
    ):
        discard_offer(request)


class DeviceLocationMiddleware:
    """Expire device-location session state without database lookups."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        session = getattr(request, "session", None)
        if session is not None and _session_has_state(session):
            user = getattr(request, "user", None)
            if not getattr(user, "is_authenticated", False) or not enabled():
                discard_offer(request)
            else:
                _refresh_offer(request)
                if session.get(OFFER_SESSION_KEY):
                    request.location_place_enabled = bool(settings.SIGN_IN_PLACE_DB)
                    request.location_map_enabled = bool(settings.SIGN_IN_MAP_MBTILES)
        return self.get_response(request)


def _json_body(request: HttpRequest, limit: int) -> dict | None:
    if request.content_type != "application/json":
        return None
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        return None
    if not 0 < length <= limit:
        return None
    try:
        data = json.loads(request.body)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _finite_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _coordinate(value: float, limit: int) -> Decimal | None:
    if not -limit <= value <= limit:
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def _captured_at(timestamp, started_at: datetime, now) -> datetime | None:
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        return None
    if isinstance(timestamp, float) and not timestamp.is_integer():
        return None
    try:
        captured_at = datetime.fromtimestamp(timestamp / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    if captured_at < started_at - CLOCK_SKEW or captured_at > now + CLOCK_SKEW:
        return None
    return captured_at


def _reading(data: dict, started_at: datetime, now) -> dict | None:
    latitude = _finite_number(data.get("latitude"))
    longitude = _finite_number(data.get("longitude"))
    accuracy = _finite_number(data.get("accuracy"))
    if latitude is None or longitude is None or accuracy is None:
        return None
    if not 0 < accuracy < _MAX_ACCURACY_METERS:
        return None
    latitude_value = _coordinate(latitude, 90)
    longitude_value = _coordinate(longitude, 180)
    captured_at = _captured_at(data.get("timestamp"), started_at, now)
    if latitude_value is None or longitude_value is None or captured_at is None:
        return None
    return {
        "latitude": latitude_value,
        "longitude": longitude_value,
        "accuracy": accuracy,
        "captured_at": captured_at,
        "received_at": now,
    }


def _transition(record, user, **fields):
    # Keep the expected status on the UPDATE itself, not inside a joined snapshot.
    open_log = SignInLog.objects.filter(
        pk=record.log_id, user=user, signed_out_at__isnull=True, outcome=SignInLog.Outcome.SIGNED_IN,
    )
    return SignInDeviceLocation.objects.filter(
        pk=record.pk, status=record.status, expires_at__gt=timezone.now(), log_id__in=open_log,
    ).update(**fields)


@never_cache
@require_POST
@csrf_protect
def offer(request: HttpRequest) -> HttpResponse:
    """Atomically move ``pending`` to ``offered`` and hand the winner a reference."""
    if not enabled() or not request.user.is_authenticated:
        return _response(404)
    data = _json_body(request, MAX_OFFER_BYTES)
    if data is None or data:
        return _response(404)
    session = request.session
    if not _valid_token(session.get(OFFER_SESSION_KEY)):
        return _response(404)
    reference = session.get(REFERENCE_SESSION_KEY)
    if not _valid_token(reference):
        discard_offer(request)
        return _response(404)
    deadline = _session_deadline(session)
    now = timezone.now()
    if deadline is None or deadline <= _now_ms():
        discard_offer(request)
        return _response(404)
    try:
        record = _bound_record(request)
        if record is None:
            discard_offer(request)
            return _response(404)
        if record.status != SignInDeviceLocation.Status.PENDING:
            # Another tab may have won; keep the bound reference and deadline.
            return _response(404)
        if record.expires_at <= now:
            discard_offer(request)
            return _response(404)
        won = _transition(record, request.user, status=SignInDeviceLocation.Status.OFFERED)
    except DatabaseError:
        return _response(503)
    if not won:
        return _response(404)
    clear_prompt(session)
    remaining_ms = max(int((record.expires_at - now).total_seconds() * 1000), 1)
    return JsonResponse({'reference': reference, 'remaining_ms': remaining_ms}, headers={'Referrer-Policy': 'no-referrer'})


@never_cache
@require_POST
@csrf_protect
def complete(request: HttpRequest) -> HttpResponse:
    """Finalize the offered record once, with a reading or one allowed outcome."""
    if not enabled() or not request.user.is_authenticated:
        return _response(404)
    data = _json_body(request, MAX_COMPLETE_BYTES)
    if data is None:
        return _response(404)
    session = request.session
    reference = data.get("reference")
    session_reference = session.get(REFERENCE_SESSION_KEY)
    if (
        not _valid_token(reference)
        or not _valid_token(session_reference)
        or not secrets.compare_digest(reference, session_reference)
    ):
        return _response(404)
    deadline = _session_deadline(session)
    now = timezone.now()
    if deadline is None or deadline <= _now_ms():
        discard_offer(request)
        return _response(404)
    try:
        record = _bound_record(request)
    except DatabaseError:
        return _response(503)
    if record is None:
        discard_offer(request)
        return _response(404)
    if record.status != SignInDeviceLocation.Status.OFFERED:
        return _response(404)
    if record.expires_at <= now:
        discard_offer(request)
        return _response(404)

    status = data.get("status")
    fields = {'status': status}
    if status == SignInDeviceLocation.Status.CAPTURED:
        if set(data) != _CAPTURED_KEYS:
            return _response(404)
        reading = _reading(data, record.log.started_at, now)
        if reading is None:
            return _response(404)
        fields.update(reading)
    elif isinstance(status, str) and status in _FAILURE_STATUSES:
        if set(data) != _FAILURE_KEYS:
            return _response(404)
    else:
        return _response(404)

    try:
        won = _transition(record, request.user, **fields)
    except DatabaseError:
        return _response(503)
    if not won:
        return _response(404)
    discard_offer(request)
    return _response(204)
