"""Short-lived, opt-in observations for the single-process F5 login form."""

import hashlib
import json
import secrets
import time
from datetime import UTC, datetime

from django.conf import settings
from django.core import signing
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import DatabaseError, transaction
from django.http import HttpResponse, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from accounts.models import SignInLog
from accounts.observation_proof import valid_public_key, verify
from accounts.observer import OBSERVATION_PATH, loopback_origin

WINDOW = 60
FORM_LIFETIME = 900
_FORM_SALT = 'accounts.f5.observation'
# Never evict login quota counters when saving optional F5 references.
_pending = LocMemCache('f5-observations', {})
_validate_https = URLValidator(schemes=['https'])


def eligible(request) -> bool:
    if not (settings.DEBUG and settings.SIGN_IN_F5_ENABLED) or settings.TRUSTED_PROXY_CIDRS:
        return False
    if request.META.get('REMOTE_ADDR') not in ('127.0.0.1', '::1') or request.headers.get('X-Forwarded-For'):
        return False
    origin = settings.SIGN_IN_F5_ORIGIN
    if not loopback_origin(origin) or request.build_absolute_uri('/') != origin + '/':
        return False
    issuer = settings.SIGN_IN_F5_OBSERVER_URL
    if not issuer.startswith('https://') or len(issuer) > 255 or any(c in issuer[8:] for c in '/?#@\\'):
        return False
    try:
        _validate_https(issuer)
    except ValidationError:
        return False
    return valid_public_key(settings.SIGN_IN_F5_PUBLIC_KEY)


def browser_context(request):
    if not eligible(request):
        return {}
    return {'observation_issuer': settings.SIGN_IN_F5_OBSERVER_URL}


def form_reference() -> str:
    return signing.TimestampSigner(salt=_FORM_SALT).sign(secrets.token_urlsafe(32))


def _cookie(reference: str) -> str:
    return 'rh_observation_' + hashlib.sha256(reference.encode()).hexdigest()[:32]


def bind_attempt(request, log: SignInLog) -> None:
    if not getattr(request, '_observe_login', False) or log.ip_source != SignInLog.IPSource.PEER:
        return
    reference = request.POST.get('observation_reference', '')
    if not reference.isascii() or not 1 <= len(reference) <= 128:
        return
    try:
        signing.TimestampSigner(salt=_FORM_SALT).unsign(reference, max_age=FORM_LIFETIME)
    except signing.BadSignature:
        return
    marker = secrets.token_urlsafe(32)
    deadline = log.started_at.timestamp() + WINDOW
    row_id = log.pk
    request._observation_cookie = (_cookie(reference), marker)

    def remember():
        remaining = deadline - time.time()
        if remaining > 0 and _pending.add('used:' + reference, True, FORM_LIFETIME):
            _pending.set('attempt:' + reference, (marker, row_id, deadline), remaining)

    transaction.on_commit(remember, robust=True)


def attach_marker(request, response):
    # Successful login can rotate the session and CSRF token. Each form gets
    # its own short-lived, HTTP-only marker so simultaneous tabs cannot collide.
    cookie = getattr(request, '_observation_cookie', None)
    if cookie:
        response.set_cookie(*cookie, max_age=WINDOW, path=OBSERVATION_PATH,
                            secure=request.is_secure(), httponly=True, samesite='Strict')
    return response


def _attempt(request):
    if not eligible(request) or request.headers.get('Origin') != settings.SIGN_IN_F5_ORIGIN:
        return None
    try:
        if request.content_type != 'application/json' or not 0 < int(request.META.get('CONTENT_LENGTH') or 0) <= 5120:
            return None
        data = json.loads(request.body)
    except (ValueError, RecursionError):
        return None
    ref = data.get('reference') if isinstance(data, dict) else None
    if not isinstance(ref, str) or not 1 <= len(ref) <= 128 or not ref.isascii():
        return None
    record = _pending.get('attempt:' + ref)
    if not record:
        return None
    marker, row_id, deadline = record
    supplied = request.COOKIES.get(_cookie(ref), '')
    if deadline <= time.time() or not supplied.isascii() or not secrets.compare_digest(marker, supplied):
        return None
    return data, row_id, deadline


@never_cache
@require_POST
@csrf_protect
def challenge(request):
    attempt = _attempt(request)
    if attempt:
        data, _, deadline = attempt
        nonce = secrets.token_urlsafe(32)
        if _pending.add('challenge:' + data['reference'], nonce, deadline - time.time()):
            return JsonResponse({'challenge': nonce})
    return HttpResponse(status=404)


@never_cache
@require_POST
@csrf_protect
def complete(request):
    attempt = _attempt(request)
    if not attempt:
        return HttpResponse(status=404)
    data, row_id, deadline = attempt
    nonce = _pending.get('challenge:' + data['reference'])
    estimate = nonce and verify(
        data.get('envelope'), public_key=settings.SIGN_IN_F5_PUBLIC_KEY,
        issuer=settings.SIGN_IN_F5_OBSERVER_URL, origin=settings.SIGN_IN_F5_ORIGIN, challenge=nonce,
    )
    if not estimate or time.time() >= deadline:
        return HttpResponse(status=404)
    fields = {
        'browser_public_ip': estimate['ip'], 'browser_ip_location': estimate['location'],
        'browser_observed_at': datetime.fromtimestamp(estimate['observed_at'], UTC),
    }
    row = SignInLog.objects.filter(pk=row_id, ip_source=SignInLog.IPSource.PEER, ip_address__in=('127.0.0.1', '::1'))
    try:
        saved = row.filter(browser_public_ip='', browser_ip_location='', browser_observed_at__isnull=True).update(**fields)
        if saved or row.filter(**fields).exists():
            return HttpResponse(status=204)
    except DatabaseError:
        return HttpResponse(status=503)
    return HttpResponse(status=404)
