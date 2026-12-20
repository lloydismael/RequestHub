import base64
import json
import time
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.test import SimpleTestCase

from accounts.observation_proof import (
    CHALLENGE_LENGTH,
    CLOCK_SKEW,
    MAX_LIFETIME,
    MAX_LOCATION_LENGTH,
    generate_keypair,
    public_key_from_private,
    sign_envelope,
    valid_public_key,
    verify,
)

ISSUER = "https://hub.example"
ORIGIN = "http://127.0.0.1:8000"
CHALLENGE = "b" * CHALLENGE_LENGTH
PUBLIC_IPV4 = "93.184.216.34"
PUBLIC_IPV6 = "2606:4700:4700::1111"


class ObservationProofTests(SimpleTestCase):
    def setUp(self):
        self.private, self.public = generate_keypair()
        self.now = int(time.time())
        self.payload = {
            "v": 1,
            "iss": ISSUER,
            "origin": ORIGIN,
            "challenge": CHALLENGE,
            "observed_at": self.now,
            "exp": self.now + 60,
            "ip": PUBLIC_IPV4,
            "location": "Toronto, Ontario, Canada",
        }

    def _signed(self, **overrides):
        values = {**self.payload, **overrides}
        return sign_envelope(
            private_key=self.private,
            issuer=values["iss"],
            origin=values["origin"],
            challenge=values["challenge"],
            ip=values["ip"],
            observed_at=values["observed_at"],
            expires_at=values["exp"],
            location=values["location"],
        )

    def _raw_signed(self, **overrides):
        """Pin the wire format independently of sign_envelope validation."""
        payload = {**self.payload, **overrides}
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(self.private))
        signature = base64.b64encode(key.sign(body)).decode("ascii")
        return {**payload, "signature": signature}

    def _verify(self, envelope, **overrides):
        return verify(
            envelope,
            public_key=overrides.pop("public_key", self.public),
            issuer=overrides.pop("issuer", ISSUER),
            origin=overrides.pop("origin", ORIGIN),
            challenge=overrides.pop("challenge", CHALLENGE),
            **overrides,
        )

    def test_ipv4_round_trip_preserves_location_and_time(self):
        envelope = self._signed()
        self.assertEqual(set(envelope), {*self.payload, "signature"})
        self.assertEqual(
            self._verify(envelope),
            {"ip": PUBLIC_IPV4, "location": "Toronto, Ontario, Canada", "observed_at": self.now},
        )

    def test_ipv6_round_trip_without_city_returns_empty_location(self):
        envelope = self._signed(ip=PUBLIC_IPV6, location="")
        self.assertEqual(
            self._verify(envelope),
            {"ip": PUBLIC_IPV6, "location": "", "observed_at": self.now},
        )

    def test_wrong_public_key_is_rejected(self):
        _, other_public = generate_keypair()
        self.assertIsNone(self._verify(self._signed(), public_key=other_public))

    def test_tampered_field_invalidates_signature(self):
        envelope = self._signed()
        envelope["ip"] = "1.1.1.1"
        self.assertIsNone(self._verify(envelope))

    def test_wrong_signature_bytes_are_rejected(self):
        envelope = self._signed()
        envelope["signature"] = base64.b64encode(b"\x00" * 64).decode("ascii")
        self.assertIsNone(self._verify(envelope))

    def test_signature_must_decode_as_base64(self):
        envelope = self._signed()
        envelope["signature"] = "not base64!"
        self.assertIsNone(self._verify(envelope))

    def test_mismatched_bindings_are_rejected(self):
        envelope = self._signed()
        for overrides in (
            {"issuer": "https://elsewhere.example"},
            {"origin": "http://127.0.0.1:8001"},
            {"challenge": "c" * CHALLENGE_LENGTH},
            {"challenge": "短" * CHALLENGE_LENGTH},
        ):
            with self.subTest(overrides=overrides):
                self.assertIsNone(self._verify(envelope, **overrides))

    def test_expired_envelope_is_rejected(self):
        envelope = self._raw_signed(observed_at=self.now - 120, exp=self.now - 60)
        self.assertIsNone(self._verify(envelope))

    def test_future_observation_beyond_skew_is_rejected(self):
        envelope = self._raw_signed(
            observed_at=self.now + CLOCK_SKEW + 5,
            exp=self.now + CLOCK_SKEW + 65,
        )
        self.assertIsNone(self._verify(envelope))

    def test_observation_within_clock_skew_is_accepted(self):
        envelope = self._raw_signed(observed_at=self.now + 30, exp=self.now + 90)
        self.assertIsNotNone(self._verify(envelope))

    def test_impossible_lifetimes_are_rejected(self):
        for exp in (self.now, self.now - 1, self.now + MAX_LIFETIME + 1):
            with self.subTest(exp=exp):
                self.assertIsNone(self._verify(self._raw_signed(exp=exp)))

    def test_non_public_or_non_canonical_addresses_are_rejected(self):
        for address in (
            "127.0.0.1",
            "::1",
            "10.1.2.3",
            "169.254.1.1",
            "fe80::1",
            "192.0.2.1",
            "224.0.0.1",
            "::ffff:93.184.216.34",
            "93.184.216.34 ",
        ):
            with self.subTest(address=address):
                self.assertIsNone(self._verify(self._raw_signed(ip=address)))

    def test_unsupported_version_and_types_are_rejected(self):
        for overrides in (
            {"v": 2},
            {"v": True},
            {"observed_at": True},
            {"exp": "soon"},
            {"challenge": "short"},
            {"iss": ""},
            {"location": "x" * (MAX_LOCATION_LENGTH + 1)},
            {"location": "Toronto\nOntario"},
        ):
            with self.subTest(overrides=overrides):
                self.assertIsNone(self._verify(self._raw_signed(**overrides)))

    def test_missing_or_extra_fields_are_rejected(self):
        envelope = self._signed()
        for mutate in (
            lambda value: {key: item for key, item in value.items() if key != "location"},
            lambda value: {**value, "scope": "extra"},
            lambda value: {**value, "signature": None},
            lambda value: {**value, "issuer": ISSUER},
        ):
            with self.subTest():
                self.assertIsNone(self._verify(mutate(envelope)))

    def test_non_mapping_envelopes_return_none(self):
        for envelope in (None, "", [], ["signature"], 1, b"bytes"):
            with self.subTest(envelope=envelope):
                self.assertIsNone(self._verify(envelope))

    def test_unusable_expected_values_return_none(self):
        envelope = self._signed()
        for overrides in (
            {"challenge": ""},
            {"challenge": "not a challenge"},
            {"issuer": ""},
            {"public_key": ""},
            {"public_key": "invalid"},
        ):
            with self.subTest(overrides=overrides):
                self.assertIsNone(self._verify(envelope, **overrides))

    def test_signing_rejects_untrusted_or_malformed_payloads(self):
        for overrides in (
            {"ip": "127.0.0.1"},
            {"ip": "not-an-ip"},
            {"challenge": "short"},
            {"exp": self.now - 10},
            {"location": "x" * (MAX_LOCATION_LENGTH + 1)},
            {"iss": ""},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    self._signed(**overrides)

    def test_invalid_private_key_cannot_sign(self):
        with self.assertRaises(ValueError):
            sign_envelope(
                private_key="not-a-key",
                issuer=ISSUER,
                origin=ORIGIN,
                challenge=CHALLENGE,
                ip=PUBLIC_IPV4,
                observed_at=self.now,
                expires_at=self.now + 60,
            )

    def test_valid_public_key_accepts_only_raw_ed25519_public_keys(self):
        self.assertTrue(valid_public_key(self.public))
        self.assertFalse(valid_public_key(""))
        self.assertFalse(valid_public_key("not-base64"))
        self.assertFalse(valid_public_key(base64.b64encode(b"short").decode("ascii")))
        self.assertFalse(valid_public_key(base64.b64encode(b"p" * 31).decode("ascii")))
        self.assertFalse(valid_public_key(b"bytes"))

    def test_public_key_from_private_matches_generated_pair(self):
        self.assertEqual(public_key_from_private(self.private), self.public)
        with self.assertRaises(ValueError):
            public_key_from_private("invalid")

    def test_verify_does_not_accept_a_clock_race_beyond_expiry(self):
        envelope = self._signed()
        with patch("accounts.observation_proof.time.time", return_value=self.now + 60):
            self.assertIsNone(self._verify(envelope))
