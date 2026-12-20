"""Sign and verify bounded, versioned Ed25519 network-observation envelopes.

An envelope is a JSON object with exactly the fields below plus a detached
signature. The signature covers the compact, sorted JSON encoding of the
fields, so only this fixed server-side format can ever be signed. Verification
returns a small display estimate or ``None``; it never raises for untrusted
input and never proves a person or device identity.
"""

import base64
import binascii
import json
import re
import secrets
import time
from collections.abc import Mapping
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

VERSION = 1
CHALLENGE_LENGTH = 43
CLOCK_SKEW = 60
MAX_LIFETIME = 60
MAX_ENVELOPE_BYTES = 4096
MAX_ISSUER_LENGTH = 255
MAX_ORIGIN_LENGTH = 255
MAX_LOCATION_LENGTH = 255

_ENVELOPE_FIELDS = ("v", "iss", "origin", "challenge", "observed_at", "exp", "ip", "location")
_SIGNATURE_FIELD = "signature"
_CHALLENGE_PATTERN = re.compile(r"\A[A-Za-z0-9_-]{43}\Z")


def _decode(value: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError("Expected base64 text")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as error:
        raise ValueError("Invalid base64 value") from error


def _encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _private_key(value: str) -> Ed25519PrivateKey:
    raw = _decode(value)
    if len(raw) != 32:
        raise ValueError("An Ed25519 private key is 32 raw bytes")
    return Ed25519PrivateKey.from_private_bytes(raw)


def _public_key(value: str) -> Ed25519PublicKey:
    raw = _decode(value)
    if len(raw) != 32:
        raise ValueError("An Ed25519 public key is 32 raw bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def valid_public_key(value: str) -> bool:
    """Return whether ``value`` is a base64 raw Ed25519 public key."""
    try:
        _public_key(value)
    except (ValueError, TypeError):
        return False
    return True


def public_key_from_private(value: str) -> str:
    """Return the base64 public key for a base64 raw Ed25519 private key."""
    public = _private_key(value).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    return _encode(public)


def generate_keypair() -> tuple[str, str]:
    """Return ``(private, public)`` base64 raw Ed25519 keys for tests."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _encode(private), _encode(public)


def is_public_address(address: IPv4Address | IPv6Address) -> bool:
    """Match the sign-in resolver's existing rule for a usable public address."""
    return address.is_global and not address.is_multicast and not address.is_reserved


def _text(value: Any, *, limit: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected text")
    if not value and not allow_empty:
        raise ValueError("Expected non-empty text")
    if len(value) > limit:
        raise ValueError("Text exceeds its bound")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("Control characters are not allowed")
    return value


def _integer(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("Expected an integer")
    return value


def _canonical_public_ip(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 45 or "%" in value:
        raise ValueError("Expected a canonical IP address")
    address = ip_address(value)
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        raise ValueError("Mapped addresses are not canonical")
    if str(address) != value or not is_public_address(address):
        raise ValueError("Only canonical public addresses are observed")
    return value


def _signing_bytes(payload: Mapping[str, Any]) -> bytes:
    body = {name: payload[name] for name in _ENVELOPE_FIELDS}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _validated_shape(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping) or set(payload) != set(_ENVELOPE_FIELDS):
        raise ValueError("Unexpected envelope fields")
    version = _integer(payload["v"])
    if version != VERSION:
        raise ValueError("Unsupported envelope version")
    challenge = _text(payload["challenge"], limit=CHALLENGE_LENGTH)
    if not _CHALLENGE_PATTERN.fullmatch(challenge):
        raise ValueError("Invalid challenge")
    observed_at = _integer(payload["observed_at"])
    expires_at = _integer(payload["exp"])
    if observed_at <= 0 or expires_at <= observed_at or expires_at - observed_at > MAX_LIFETIME:
        raise ValueError("Invalid envelope lifetime")
    values = {
        "v": version,
        "iss": _text(payload["iss"], limit=MAX_ISSUER_LENGTH),
        "origin": _text(payload["origin"], limit=MAX_ORIGIN_LENGTH),
        "challenge": challenge,
        "observed_at": observed_at,
        "exp": expires_at,
        "ip": _canonical_public_ip(payload["ip"]),
        "location": _text(payload["location"], limit=MAX_LOCATION_LENGTH, allow_empty=True),
    }
    if len(_signing_bytes(values)) > MAX_ENVELOPE_BYTES:
        raise ValueError("Envelope is too large")
    return values


def sign_envelope(
    *,
    private_key: str,
    issuer: str,
    origin: str,
    challenge: str,
    ip: str,
    observed_at: int,
    expires_at: int,
    location: str = "",
) -> dict[str, Any]:
    """Return a signed envelope for validated server-side observation data.

    Raises ``ValueError`` for an unusable key or any field outside the fixed
    format; arbitrary payloads are never signed.
    """
    values = _validated_shape({
        "v": VERSION,
        "iss": issuer,
        "origin": origin,
        "challenge": challenge,
        "observed_at": observed_at,
        "exp": expires_at,
        "ip": ip,
        "location": location,
    })
    signature = _private_key(private_key).sign(_signing_bytes(values))
    return {**values, _SIGNATURE_FIELD: _encode(signature)}


def verify(
    envelope: Mapping[str, Any],
    *,
    public_key: str,
    issuer: str,
    origin: str,
    challenge: str,
) -> dict[str, Any] | None:
    """Return ``{"ip", "location", "observed_at"}`` or ``None`` when unusable."""
    try:
        if not isinstance(envelope, Mapping) or set(envelope) != {*_ENVELOPE_FIELDS, _SIGNATURE_FIELD}:
            return None
        values = _validated_shape({name: envelope[name] for name in _ENVELOPE_FIELDS})
        signature_text = envelope[_SIGNATURE_FIELD]
        if not isinstance(signature_text, str) or len(signature_text) > 128:
            return None
        signature = _decode(signature_text)
        _public_key(public_key).verify(signature, _signing_bytes(values))

        expected_challenge = _text(challenge, limit=CHALLENGE_LENGTH)
        if not _CHALLENGE_PATTERN.fullmatch(expected_challenge):
            return None
        expected = {
            "iss": _text(issuer, limit=MAX_ISSUER_LENGTH),
            "origin": _text(origin, limit=MAX_ORIGIN_LENGTH),
            "challenge": expected_challenge,
        }
        if not all(secrets.compare_digest(values[name], value) for name, value in expected.items()):
            return None

        now = int(time.time())
        if values["observed_at"] > now + CLOCK_SKEW:
            return None
        if values["exp"] <= now:
            return None
        return {
            "ip": values["ip"],
            "location": values["location"],
            "observed_at": values["observed_at"],
        }
    except (ValueError, TypeError, KeyError, InvalidSignature, UnicodeError):
        return None
