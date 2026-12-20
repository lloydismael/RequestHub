import json
import time
from unittest.mock import patch

from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, override_settings

from accounts import observer
from accounts.observation_proof import CHALLENGE_LENGTH, generate_keypair, verify
from accounts.observer import OBSERVATION_PATH, observe
from accounts.sign_in_network import IPSource

PRIVATE_KEY, PUBLIC_KEY = generate_keypair()
ORIGIN = "http://127.0.0.1:54321"
ISSUER = "https://hub.example"
CHALLENGE = "z" * CHALLENGE_LENGTH
PUBLIC_IPV4 = "93.184.216.34"
PUBLIC_IPV6 = "2606:4700:4700::1111"


@override_settings(
    PUBLIC_BASE_URL=f"{ISSUER}/",
    SIGN_IN_OBSERVER_PRIVATE_KEY=PRIVATE_KEY,
    SIGN_IN_OBSERVER_ORIGINS=(ORIGIN,),
    TRUSTED_PROXY_CIDRS=[],
)
class ObserverTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        location = patch("accounts.observer.approximate_location", return_value="Toronto, Ontario, Canada")
        self.approximate_location = location.start()
        self.addCleanup(location.stop)

    def _get(self, *, peer=PUBLIC_IPV4, forwarded="", origin=ORIGIN, challenge=CHALLENGE):
        request = self.factory.get(
            OBSERVATION_PATH,
            REMOTE_ADDR=peer,
            HTTP_ORIGIN=origin,
            HTTP_X_OBSERVATION_CHALLENGE=challenge,
            HTTP_X_FORWARDED_FOR=forwarded,
        )
        return observe(request)

    def _verified(self, response):
        return verify(
            json.loads(response.content),
            public_key=PUBLIC_KEY,
            issuer=ISSUER,
            origin=ORIGIN,
            challenge=CHALLENGE,
        )

    def test_no_query_parameters_or_noncanonical_origin(self):
        request = self.factory.get(
            OBSERVATION_PATH, {'ip': PUBLIC_IPV4}, REMOTE_ADDR=PUBLIC_IPV4,
            HTTP_ORIGIN=ORIGIN, HTTP_X_OBSERVATION_CHALLENGE=CHALLENGE,
        )
        self.assertEqual(observe(request).status_code, 400)
        self.assertEqual(self._get(origin=ORIGIN + '/').status_code, 403)
        with self.settings(PUBLIC_BASE_URL='http://observer.example'):
            self.assertEqual(self._get().status_code, 404)

    def test_observation_is_disabled_without_a_signing_key(self):
        with self.settings(SIGN_IN_OBSERVER_PRIVATE_KEY=""):
            response = self._get()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.content, b"")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_observation_is_disabled_without_origins(self):
        with self.settings(SIGN_IN_OBSERVER_ORIGINS=()):
            self.assertEqual(self._get().status_code, 404)

    def test_observation_is_disabled_for_an_unusable_private_key(self):
        with self.settings(SIGN_IN_OBSERVER_PRIVATE_KEY="not-a-key"):
            with self.assertLogs("accounts.observer", "WARNING"):
                self.assertEqual(self._get().status_code, 404)

    def test_non_loopback_configuration_is_ignored(self):
        with self.settings(SIGN_IN_OBSERVER_ORIGINS=("https://hub.example",)):
            response = self._get(origin="https://hub.example")
        self.assertEqual(response.status_code, 404)

    def test_options_preflight_allows_only_the_configured_origin(self):
        response = observe(
            self.factory.options(
                OBSERVATION_PATH,
                REMOTE_ADDR=PUBLIC_IPV4,
                HTTP_ORIGIN=ORIGIN,
                HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
                HTTP_ACCESS_CONTROL_REQUEST_HEADERS="X-Observation-Challenge",
            )
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Methods"], "GET, OPTIONS")
        self.assertEqual(response["Access-Control-Allow-Headers"], "X-Observation-Challenge")
        self.assertNotIn("Access-Control-Allow-Credentials", response)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["Vary"], "Origin")

    def test_options_from_another_origin_is_forbidden(self):
        response = observe(
            self.factory.options(OBSERVATION_PATH, HTTP_ORIGIN="http://127.0.0.1:9999"),
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_get_returns_a_verifiable_envelope_with_no_store_headers(self):
        response = self._get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertIn("Origin", response["Vary"])
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertNotIn("Set-Cookie", response)
        self.approximate_location.assert_called_once_with(PUBLIC_IPV4, IPSource.PEER)

        envelope = json.loads(response.content)
        self.assertEqual(
            set(envelope),
            {"v", "iss", "origin", "challenge", "observed_at", "exp", "ip", "location", "signature"},
        )
        self.assertEqual(envelope["challenge"], CHALLENGE)
        self.assertEqual(envelope["iss"], ISSUER)
        self.assertEqual(envelope["origin"], ORIGIN)
        self.assertEqual(envelope["exp"] - envelope["observed_at"], 60)

        now = int(time.time())
        self.assertLessEqual(abs(envelope["observed_at"] - now), 2)
        self.assertEqual(
            self._verified(response),
            {"ip": PUBLIC_IPV4, "location": "Toronto, Ontario, Canada", "observed_at": envelope["observed_at"]},
        )

    def test_ipv6_peer_is_observed(self):
        response = self._get(peer=PUBLIC_IPV6)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._verified(response)["ip"], PUBLIC_IPV6)

    def test_missing_city_keeps_the_public_address(self):
        self.approximate_location.return_value = ""
        response = self._get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._verified(response),
            {"ip": PUBLIC_IPV4, "location": "", "observed_at": json.loads(response.content)["observed_at"]},
        )

    def test_trusted_forwarding_uses_the_server_resolved_address(self):
        with self.settings(TRUSTED_PROXY_CIDRS=["10.0.0.5"]):
            response = self._get(peer="10.0.0.5", forwarded=f"198.51.100.9, {PUBLIC_IPV4}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._verified(response)["ip"], PUBLIC_IPV4)
        self.approximate_location.assert_called_once_with(PUBLIC_IPV4, IPSource.FORWARDED)

    def test_requests_without_a_public_observation_return_no_content(self):
        cases = (
            {"peer": "127.0.0.1"},
            {"peer": "::1"},
            {"peer": "10.1.2.3"},
            {"peer": "169.254.1.1"},
            {"peer": "fe80::1"},
            {"peer": "192.0.2.7"},
            {"peer": "unknown"},
            {"peer": PUBLIC_IPV4, "forwarded": "1.1.1.1"},
            {"peer": "10.0.0.5"},
        )
        for case in cases:
            with self.subTest(case=case):
                response = self._get(**case)
                self.assertEqual(response.status_code, 204)
                self.assertEqual(response.content, b"")
                self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)
                self.assertEqual(response["Cache-Control"], "no-store")

    def test_proxy_only_connection_returns_no_observation(self):
        with self.settings(TRUSTED_PROXY_CIDRS=["10.0.0.5"]):
            response = self._get(peer="10.0.0.5")
        self.assertEqual(response.status_code, 204)

    def test_unknown_origin_is_forbidden_without_cors_headers(self):
        for origin in ("http://127.0.0.1:1", "https://hub.example", ""):
            with self.subTest(origin=origin):
                response = self._get(origin=origin)
                self.assertEqual(response.status_code, 403)
                self.assertNotIn("Access-Control-Allow-Origin", response)
                self.assertEqual(response["Cache-Control"], "no-store")

    def test_malformed_challenge_is_rejected(self):
        for challenge in ("", "short", "a" * 42, "a" * 44, "!" * CHALLENGE_LENGTH, f"{CHALLENGE},{CHALLENGE}"):
            with self.subTest(challenge=challenge):
                response = self._get(challenge=challenge)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.content, b"")
                self.assertEqual(response["Access-Control-Allow-Origin"], ORIGIN)

    def test_unsupported_method_is_not_allowed(self):
        request = self.factory.post(OBSERVATION_PATH, REMOTE_ADDR=PUBLIC_IPV4, HTTP_ORIGIN=ORIGIN)
        response = observe(request)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "GET, OPTIONS")

    def test_observation_limit_is_independent_and_reports_retry_after(self):
        with patch.object(observer, "RATE_LIMIT", 2), patch.object(observer, "RATE_WINDOW", 60):
            self.assertEqual(self._get().status_code, 200)
            self.assertEqual(self._get().status_code, 200)
            limited = self._get()
            self.assertEqual(limited.status_code, 429)
            self.assertEqual(limited["Retry-After"], "60")
            self.assertEqual(limited["Access-Control-Allow-Origin"], ORIGIN)
            self.assertEqual(self._get(peer="1.1.1.1").status_code, 200)

    def test_observation_does_not_read_credentials_or_sessions(self):
        request = self.factory.get(
            OBSERVATION_PATH,
            REMOTE_ADDR=PUBLIC_IPV4,
            HTTP_ORIGIN=ORIGIN,
            HTTP_X_OBSERVATION_CHALLENGE=CHALLENGE,
            HTTP_COOKIE="sessionid=unused; csrftoken=unused",
        )
        with patch.object(request, "session", create=True) as session:
            response = observe(request)
        self.assertEqual(response.status_code, 200)
        session.get.assert_not_called()

    def test_loopback_hostname_origin_is_supported(self):
        with self.settings(SIGN_IN_OBSERVER_ORIGINS=("http://localhost:8000/",)):
            request = self.factory.get(
                OBSERVATION_PATH,
                REMOTE_ADDR=PUBLIC_IPV4,
                HTTP_ORIGIN="http://localhost:8000",
                HTTP_X_OBSERVATION_CHALLENGE=CHALLENGE,
            )
            self.assertEqual(observe(request).status_code, 200)
