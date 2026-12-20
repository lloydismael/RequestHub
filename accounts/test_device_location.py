"""Focused tests for the optional sign-in device location offer."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.device_location import (
    EXPIRES_SESSION_KEY,
    LOG_SESSION_KEY,
    OFFER_LIFETIME,
    OFFER_SESSION_KEY,
    REFERENCE_SESSION_KEY,
    DeviceLocationMiddleware,
    start_offer,
)
from accounts.models import SignInDeviceLocation, SignInLog, User

PASSWORD = "fixture-password-672"
ENABLED = {"SIGN_IN_DEVICE_LOCATION_ENABLED": True}
FAILURE_STATUSES = [status.value for status in SignInDeviceLocation.FAILURE_STATUSES]
POSTGRES_REQUIRED = "Requires independent PostgreSQL transactions"


def make_user(username="device-user", **extra):
    values = {
        "password": PASSWORD,
        "role": User.Roles.ENGINEER,
        "first_name": "Sam",
        "last_name": "Lee",
        "department": "ESS",
        "email": f"{username}@example.com",
        "phone_number": "+63 900 000 0000",
        "profile_photo": "profile_photos/test.png",
        "profile_completed": True,
    }
    values.update(extra)
    return User.objects.create_user(username=username, **values)


def sign_in(client, username, password=PASSWORD):
    return client.post(
        reverse("login"),
        {"username": username, "password": password},
        REMOTE_ADDR="10.0.0.5",
    )


def post_offer(client):
    return client.post(reverse("accounts:device-location-offer"), {}, content_type="application/json")


def post_complete(client, payload):
    return client.post(
        reverse("accounts:device-location-complete"), payload, content_type="application/json"
    )


def save_session(client, session):
    """Persist modified session data and keep the test client cookie in step."""
    session.save()
    client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key


def seed_offer_state(client, user, *, started_at=None):
    """Authenticate and recreate the state a successful eligible login produces."""
    client.force_login(user)
    # force_login emits user_logged_in, so reuse the sign-in row it recorded.
    log = (
        SignInLog.objects.filter(user=user, outcome=SignInLog.Outcome.SIGNED_IN)
        .order_by("-started_at", "-pk")
        .first()
    )
    now = timezone.now()
    if log is None:
        log = SignInLog.objects.create(
            user=user,
            username=user.get_username(),
            role=user.role,
            outcome=SignInLog.Outcome.SIGNED_IN,
            session_key=client.session.session_key,
            started_at=started_at or now,
            last_seen_at=now,
        )
    else:
        log.session_key = client.session.session_key or log.session_key
        if started_at is not None:
            log.started_at = started_at
        log.save(
            update_fields=["session_key", "started_at"]
            if started_at is not None
            else ["session_key"]
        )
    record = SignInDeviceLocation.objects.create(
        log=log,
        status=SignInDeviceLocation.Status.PENDING,
        expires_at=log.started_at + OFFER_LIFETIME,
    )
    session = client.session
    session[OFFER_SESSION_KEY] = "o" * 43
    session[LOG_SESSION_KEY] = log.pk
    session[EXPIRES_SESSION_KEY] = int(record.expires_at.timestamp() * 1000)
    session[REFERENCE_SESSION_KEY] = "r" * 43
    save_session(client, session)
    return log, record


@override_settings(**ENABLED)
class DeviceLocationLoginHookTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()

    def test_successful_login_starts_a_pending_offer_for_that_log(self):
        response = sign_in(self.client, self.user.username)

        self.assertEqual(response.status_code, 302)
        log = SignInLog.objects.get()
        record = SignInDeviceLocation.objects.get()
        self.assertEqual(record.log_id, log.pk)
        self.assertEqual(record.status, SignInDeviceLocation.Status.PENDING)
        self.assertEqual(record.expires_at, log.started_at + OFFER_LIFETIME)
        self.assertIsNone(record.latitude)
        self.assertIsNone(record.longitude)
        self.assertIsNone(record.accuracy)
        self.assertIsNone(record.captured_at)
        self.assertIsNone(record.received_at)
        self.assertTrue(self.client.session.get(OFFER_SESSION_KEY))
        self.assertTrue(self.client.session.get(REFERENCE_SESSION_KEY))

    def test_consent_mentions_only_configured_location_details(self):
        self.user.must_change_password = False
        self.user.save(update_fields=['must_change_password'])
        sign_in(self.client, self.user.username)
        for place, tiles, expected, absent in [
            ('places.sqlite', '', 'a place name', 'a map pin'),
            ('', 'map.mbtiles', 'a map pin', 'a place name'),
        ]:
            with self.subTest(expected=expected), override_settings(SIGN_IN_PLACE_DB=place, SIGN_IN_MAP_MBTILES=tiles):
                response = self.client.get(reverse('hub:dashboard'))
                self.assertContains(response, expected)
                self.assertNotContains(response, absent)

    def test_optional_write_failure_does_not_undo_login(self):
        with patch.object(SignInDeviceLocation.objects, 'create', side_effect=IntegrityError), self.assertLogs(
            'accounts.device_location', level='ERROR',
        ):
            response = sign_in(self.client, self.user.username)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(SignInLog.objects.filter(user=self.user, outcome='signed_in').exists())
        self.assertNotIn(OFFER_SESSION_KEY, self.client.session)

    def test_failed_login_never_starts_an_offer(self):
        response = sign_in(self.client, self.user.username, password="incorrect-password")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(SignInLog.objects.get().outcome, SignInLog.Outcome.FAILED)
        self.assertFalse(SignInDeviceLocation.objects.exists())
        self.assertNotIn(OFFER_SESSION_KEY, self.client.session)

    @override_settings(SIGN_IN_DEVICE_LOCATION_ENABLED=False)
    def test_disabled_feature_starts_no_offer(self):
        response = sign_in(self.client, self.user.username)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(SignInLog.objects.exists())
        self.assertFalse(SignInDeviceLocation.objects.exists())
        self.assertNotIn(OFFER_SESSION_KEY, self.client.session)

    def test_staff_admin_login_starts_no_offer(self):
        staff = make_user("device-staff", is_staff=True, role=User.Roles.ADMIN)

        response = self.client.post(
            reverse("admin:login"), {"username": staff.username, "password": PASSWORD}
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(SignInLog.objects.filter(user=staff).exists())
        self.assertFalse(SignInDeviceLocation.objects.exists())
        self.assertNotIn(OFFER_SESSION_KEY, self.client.session)

    def test_sign_out_keeps_the_record_and_ends_the_offer(self):
        sign_in(self.client, self.user.username)
        self.client.post(reverse("logout"))

        self.assertTrue(SignInDeviceLocation.objects.exists())
        self.assertIsNotNone(SignInLog.objects.get().signed_out_at)


@override_settings(**ENABLED)
class DeviceLocationOfferTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()

    def _seed(self, client=None, started_at=None):
        return seed_offer_state(client or self.client, self.user, started_at=started_at)

    def test_reference_is_created_with_the_offer_before_bootstrap(self):
        self._seed()

        self.assertIn(REFERENCE_SESSION_KEY, self.client.session)
        self.assertIn(LOG_SESSION_KEY, self.client.session)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "pending")

    def test_anonymous_request_is_rejected(self):
        self.assertEqual(post_offer(self.client).status_code, 404)
        self.assertFalse(SignInDeviceLocation.objects.exists())

    def test_get_is_not_allowed(self):
        self._seed()

        response = self.client.get(reverse("accounts:device-location-offer"))

        self.assertEqual(response.status_code, 405)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "pending")

    def test_form_encoded_body_is_rejected(self):
        self._seed()

        response = self.client.post(reverse("accounts:device-location-offer"), {"unexpected": "1"})

        self.assertEqual(response.status_code, 404)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "pending")

    def test_unknown_json_key_is_rejected(self):
        self._seed()

        response = self.client.post(
            reverse("accounts:device-location-offer"), {"unexpected": 1}, content_type="application/json"
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "pending")

    def test_offer_returns_reference_and_remaining_time_once(self):
        self._seed()

        response = post_offer(self.client)

        self.assertEqual(response.status_code, 200)
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        payload = response.json()
        self.assertEqual(set(payload), {"reference", "remaining_ms"})
        self.assertTrue(payload["reference"])
        self.assertGreaterEqual(payload["remaining_ms"], 1)
        self.assertLessEqual(payload["remaining_ms"], int(OFFER_LIFETIME.total_seconds() * 1000))
        record = SignInDeviceLocation.objects.get()
        self.assertEqual(record.status, SignInDeviceLocation.Status.OFFERED)
        self.assertEqual(self.client.session[REFERENCE_SESSION_KEY], payload["reference"])
        self.assertNotIn(OFFER_SESSION_KEY, self.client.session)
        self.assertEqual(self.client.session[LOG_SESSION_KEY], record.log_id)
        self.assertEqual(post_offer(self.client).status_code, 404)

    def test_offer_uses_the_exact_log_id_stored_in_the_session(self):
        bound_log, bound_record = self._seed()
        newer = SignInLog.objects.create(
            user=self.user,
            username=self.user.get_username(),
            role=self.user.role,
            outcome=SignInLog.Outcome.SIGNED_IN,
            session_key=bound_log.session_key,
            started_at=timezone.now() + timedelta(seconds=10),
            last_seen_at=timezone.now(),
        )
        newer_record = SignInDeviceLocation.objects.create(
            log=newer,
            status=SignInDeviceLocation.Status.PENDING,
            expires_at=newer.started_at + OFFER_LIFETIME,
        )

        response = post_offer(self.client)

        self.assertEqual(response.status_code, 200)
        bound_record.refresh_from_db()
        newer_record.refresh_from_db()
        self.assertEqual(bound_record.status, SignInDeviceLocation.Status.OFFERED)
        self.assertEqual(newer_record.status, SignInDeviceLocation.Status.PENDING)
        self.assertEqual(self.client.session[LOG_SESSION_KEY], bound_log.pk)

    def test_expired_offer_is_rejected_and_forgotten(self):
        self._seed()
        SignInDeviceLocation.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        response = post_offer(self.client)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "pending")
        self.assertNotIn(OFFER_SESSION_KEY, self.client.session)
        self.assertNotIn(REFERENCE_SESSION_KEY, self.client.session)

    def test_offer_window_comes_from_the_sign_in_instant(self):
        started_at = timezone.now() - OFFER_LIFETIME - timedelta(seconds=1)
        self._seed(started_at=started_at)

        self.assertEqual(post_offer(self.client).status_code, 404)
        self.assertNotIn(OFFER_SESSION_KEY, self.client.session)

    def test_a_losing_offer_keeps_the_bound_reference_for_completion(self):
        self._seed()
        winner = post_offer(self.client)
        self.assertEqual(winner.status_code, 200)
        reference = winner.json()["reference"]

        self.assertEqual(post_offer(self.client).status_code, 404)
        self.assertEqual(self.client.session[REFERENCE_SESSION_KEY], reference)
        self.assertEqual(
            post_complete(self.client, {"reference": reference, "status": "declined"}).status_code,
            204,
        )

    def test_missing_log_is_rejected_and_forgotten(self):
        self._seed()
        SignInLog.objects.all().delete()

        response = post_offer(self.client)

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(OFFER_SESSION_KEY, self.client.session)

    def test_missing_csrf_token_is_rejected(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)

        response = post_offer(client)

        self.assertEqual(response.status_code, 403)

    def test_middleware_discards_an_expired_session_offer_without_a_query(self):
        self._seed()
        session = self.client.session
        session[EXPIRES_SESSION_KEY] = int(time.time() * 1000) - 1
        save_session(self.client, session)
        request = RequestFactory().get("/")
        request.session = session
        request.user = self.user

        with self.assertNumQueries(0):
            DeviceLocationMiddleware(lambda current: None)(request)

        self.assertFalse(
            any(
                request.session.get(key) is not None
                for key in (
                    OFFER_SESSION_KEY,
                    LOG_SESSION_KEY,
                    EXPIRES_SESSION_KEY,
                    REFERENCE_SESSION_KEY,
                )
            )
        )

    def test_middleware_leaves_an_open_offer_alone_without_a_query(self):
        self._seed()
        session = self.client.session
        session.get(EXPIRES_SESSION_KEY)  # load before measuring
        request = RequestFactory().get("/")
        request.session = session
        request.user = self.user

        with self.assertNumQueries(0):
            DeviceLocationMiddleware(lambda current: None)(request)

        self.assertIn(OFFER_SESSION_KEY, request.session)
        self.assertEqual(request.session[LOG_SESSION_KEY], SignInLog.objects.get().pk)

    @override_settings(SIGN_IN_DEVICE_LOCATION_ENABLED=False)
    def test_middleware_discards_offers_when_disabled(self):
        self._seed()
        request = RequestFactory().get("/")
        request.session = self.client.session
        request.user = self.user

        DeviceLocationMiddleware(lambda current: None)(request)

        self.assertNotIn(OFFER_SESSION_KEY, request.session)
        self.assertNotIn(EXPIRES_SESSION_KEY, request.session)
        self.assertTrue(SignInDeviceLocation.objects.exists())


@override_settings(**ENABLED)
class DeviceLocationCompleteTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()

    def _start_offer(self, client=None):
        client = client or self.client
        seed_offer_state(client, self.user)
        response = post_offer(client)
        self.assertEqual(response.status_code, 200)
        return response.json()["reference"]

    def _captured(self, reference, **overrides):
        payload = {
            "reference": reference,
            "status": "captured",
            "latitude": 14.5995,
            "longitude": 120.9842,
            "accuracy": 25.0,
            "timestamp": int(time.time() * 1000),
        }
        payload.update(overrides)
        return payload

    def test_each_failure_outcome_is_stored_without_coordinates(self):
        for index, status in enumerate(FAILURE_STATUSES):
            with self.subTest(status=status):
                user = make_user(f"device-failure-{index}")
                client = Client()
                seed_offer_state(client, user)
                reference = post_offer(client).json()["reference"]

                response = post_complete(client, {"reference": reference, "status": status})

                self.assertEqual(response.status_code, 204)
                self.assertEqual(response.content, b"")
                self.assertIn("private", response["Cache-Control"])
                self.assertIn("no-store", response["Cache-Control"])
                record = SignInDeviceLocation.objects.get(log__user=user)
                self.assertEqual(record.status, status)
                self.assertIsNone(record.latitude)
                self.assertIsNone(record.longitude)
                self.assertIsNone(record.accuracy)
                self.assertIsNone(record.captured_at)
                self.assertIsNone(record.received_at)
                self.assertNotIn(OFFER_SESSION_KEY, client.session)
                self.assertNotIn(REFERENCE_SESSION_KEY, client.session)

    def test_captured_reading_is_stored_once(self):
        reference = self._start_offer()
        timestamp = int(time.time() * 1000)

        response = post_complete(self.client, self._captured(reference, timestamp=timestamp))

        self.assertEqual(response.status_code, 204)
        record = SignInDeviceLocation.objects.get()
        self.assertEqual(record.status, SignInDeviceLocation.Status.CAPTURED)
        self.assertAlmostEqual(float(record.latitude), 14.5995, places=6)
        self.assertAlmostEqual(float(record.longitude), 120.9842, places=6)
        self.assertEqual(record.accuracy, 25.0)
        self.assertEqual(int(record.captured_at.timestamp() * 1000), timestamp)
        self.assertIsNotNone(record.received_at)
        self.assertNotIn(REFERENCE_SESSION_KEY, self.client.session)
        self.assertEqual(post_complete(self.client, self._captured(reference)).status_code, 404)

    def test_password_change_session_rotation_keeps_the_completion_bound(self):
        reference = self._start_offer()
        session = self.client.session
        session.cycle_key()
        save_session(self.client, session)

        response = post_complete(self.client, self._captured(reference))

        self.assertEqual(response.status_code, 204)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "captured")

    def test_invalid_payloads_never_finalize_the_offer(self):
        reference = self._start_offer()
        log = SignInLog.objects.get()
        before_sign_in = int((log.started_at - timedelta(minutes=1)).timestamp() * 1000)
        future = int((timezone.now() + timedelta(minutes=2)).timestamp() * 1000)
        cases = {
            "boolean latitude": self._captured(reference, latitude=True),
            "latitude out of range": self._captured(reference, latitude=90.1),
            "longitude out of range": self._captured(reference, longitude=-180.1),
            "zero accuracy": self._captured(reference, accuracy=0),
            "negative accuracy": self._captured(reference, accuracy=-5),
            "boolean accuracy": self._captured(reference, accuracy=True),
            "string accuracy": self._captured(reference, accuracy="25"),
            "non finite latitude": self._captured(reference, latitude=float("inf")),
            "overflow latitude": self._captured(reference, latitude=10**400),
            "boolean timestamp": self._captured(reference, timestamp=True),
            "fractional timestamp": self._captured(reference, timestamp=1.5),
            "timestamp before sign-in": self._captured(reference, timestamp=before_sign_in),
            "timestamp in the future": self._captured(reference, timestamp=future),
            "overflow timestamp": self._captured(reference, timestamp=10**18),
            "missing reading key": {
                key: value for key, value in self._captured(reference).items() if key != "accuracy"
            },
            "extra reading key": {**self._captured(reference), "altitude": 5},
            "open status": {"reference": reference, "status": "pending"},
            "unknown status": {"reference": reference, "status": "expired"},
            "unhashable status": {"reference": reference, "status": []},
            "failure with coordinates": {
                "reference": reference,
                "status": "declined",
                "latitude": 14.5,
            },
            "foreign reference": {"reference": "a" * 43, "status": "declined"},
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                self.assertEqual(post_complete(self.client, payload).status_code, 404)
                self.assertEqual(SignInDeviceLocation.objects.get().status, "offered")
                self.assertIn(REFERENCE_SESSION_KEY, self.client.session)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "offered")

    def test_malformed_and_wrong_content_types_are_rejected(self):
        reference = self._start_offer()
        url = reverse("accounts:device-location-complete")

        self.assertEqual(
            self.client.post(url, "{", content_type="application/json").status_code, 404
        )
        self.assertEqual(
            self.client.post(url, {"reference": reference, "status": "declined"}).status_code, 404
        )
        self.assertEqual(SignInDeviceLocation.objects.get().status, "offered")

    def test_partial_reading_is_rejected(self):
        reference = self._start_offer()
        payload = self._captured(reference)
        payload.pop("timestamp")

        self.assertEqual(post_complete(self.client, payload).status_code, 404)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "offered")

    def test_pending_record_cannot_be_completed(self):
        seed_offer_state(self.client, self.user)
        session = self.client.session
        session[REFERENCE_SESSION_KEY] = "a" * 43
        save_session(self.client, session)

        response = post_complete(self.client, {"reference": "a" * 43, "status": "declined"})

        self.assertEqual(response.status_code, 404)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "pending")

    def test_expired_offer_cannot_be_completed(self):
        reference = self._start_offer()
        SignInDeviceLocation.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        response = post_complete(self.client, {"reference": reference, "status": "declined"})

        self.assertEqual(response.status_code, 404)
        self.assertEqual(SignInDeviceLocation.objects.get().status, "offered")
        self.assertNotIn(REFERENCE_SESSION_KEY, self.client.session)

    def test_capture_failure_preserves_the_sign_in_log(self):
        reference = self._start_offer()
        log = SignInLog.objects.get()

        response = post_complete(self.client, self._captured(reference, latitude=91))

        self.assertEqual(response.status_code, 404)
        self.assertTrue(SignInLog.objects.filter(pk=log.pk).exists())
        self.assertEqual(SignInDeviceLocation.objects.get().log_id, log.pk)

    def test_session_offer_is_isolated_across_users(self):
        reference = self._start_offer()
        other = make_user("device-other")
        other_client = Client()
        seed_offer_state(other_client, other)

        stolen = post_complete(other_client, self._captured(reference))

        self.assertEqual(stolen.status_code, 404)
        self.assertEqual(SignInDeviceLocation.objects.get(log__user=self.user).status, "offered")
        self.assertEqual(post_complete(self.client, self._captured(reference)).status_code, 204)

    def test_reading_captured_before_offer_is_rejected_but_recent_is_accepted(self):
        reference = self._start_offer()
        log = SignInLog.objects.get()
        too_old = int((log.started_at - timedelta(seconds=31)).timestamp() * 1000)
        recent = int((timezone.now() - timedelta(seconds=20)).timestamp() * 1000)

        self.assertEqual(
            post_complete(self.client, self._captured(reference, timestamp=too_old)).status_code, 404
        )
        self.assertEqual(
            post_complete(self.client, self._captured(reference, timestamp=recent)).status_code, 204
        )

    def test_get_is_not_allowed(self):
        seed_offer_state(self.client, self.user)

        response = self.client.get(reverse("accounts:device-location-complete"))

        self.assertEqual(response.status_code, 405)

    def test_missing_csrf_token_is_rejected(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)

        response = post_complete(client, {"reference": "a" * 43, "status": "declined"})

        self.assertEqual(response.status_code, 403)


class SignInDeviceLocationModelTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.log = SignInLog.objects.create(
            user=self.user, username=self.user.username, outcome=SignInLog.Outcome.SIGNED_IN
        )

    def _create(self, **fields):
        values = {"log": self.log, "expires_at": timezone.now() + OFFER_LIFETIME}
        values.update(fields)
        with transaction.atomic():
            return SignInDeviceLocation.objects.create(**values)

    def test_captured_requires_every_reading_field(self):
        with self.assertRaises(IntegrityError):
            self._create(status=SignInDeviceLocation.Status.CAPTURED)

    def test_open_status_rejects_coordinates(self):
        with self.assertRaises(IntegrityError):
            self._create(latitude=14.5, longitude=120.9)

    def test_accuracy_must_be_positive(self):
        with self.assertRaises(IntegrityError):
            self._create(
                status=SignInDeviceLocation.Status.CAPTURED,
                latitude=14.5,
                longitude=120.9,
                accuracy=0,
                captured_at=timezone.now(),
                received_at=timezone.now(),
            )

    def test_coordinates_must_be_in_range(self):
        for latitude, longitude in ((90.5, 120.9), (14.5, 180.5)):
            with self.subTest(latitude=latitude, longitude=longitude):
                with self.assertRaises(IntegrityError):
                    self._create(
                        status=SignInDeviceLocation.Status.CAPTURED,
                        latitude=latitude,
                        longitude=longitude,
                        accuracy=1,
                        captured_at=timezone.now(),
                        received_at=timezone.now(),
                    )

    def test_complete_reading_saves_and_deletes_with_the_log(self):
        record = self._create(
            status=SignInDeviceLocation.Status.CAPTURED,
            latitude=14.5,
            longitude=120.9,
            accuracy=1.5,
            captured_at=timezone.now(),
            received_at=timezone.now(),
        )

        self.log.delete()

        self.assertFalse(SignInDeviceLocation.objects.filter(pk=record.pk).exists())

    def test_user_deletion_keeps_the_sign_in_log_and_record(self):
        record = self._create()

        self.user.delete()

        self.assertTrue(SignInLog.objects.filter(pk=self.log.pk).exists())
        self.assertTrue(SignInDeviceLocation.objects.filter(pk=record.pk).exists())


@override_settings(**ENABLED)
class StartOfferTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("device-start")

    def test_start_offer_binds_the_exact_log_and_a_creation_time_reference(self):
        client = Client()
        client.force_login(self.user)
        log = SignInLog.objects.get(user=self.user)
        request = RequestFactory().post("/")
        request.user = self.user
        request.session = client.session
        request._sign_in_log = log

        start_offer(request)

        session = request.session
        self.assertEqual(session[LOG_SESSION_KEY], log.pk)
        self.assertTrue(session[OFFER_SESSION_KEY])
        self.assertTrue(session[REFERENCE_SESSION_KEY])
        self.assertGreater(session[EXPIRES_SESSION_KEY], int(time.time() * 1000))
        record = SignInDeviceLocation.objects.get()
        self.assertEqual(record.log_id, log.pk)
        self.assertEqual(record.status, SignInDeviceLocation.Status.PENDING)
        self.assertEqual(record.expires_at, log.started_at + OFFER_LIFETIME)

    @override_settings(SIGN_IN_DEVICE_LOCATION_ENABLED=False)
    def test_start_offer_is_a_noop_when_disabled(self):
        client = Client()
        client.force_login(self.user)
        request = RequestFactory().post("/")
        request.user = self.user
        request.session = client.session
        request.session[OFFER_SESSION_KEY] = "o" * 43
        request._sign_in_log = SignInLog.objects.get(user=self.user)

        start_offer(request)

        self.assertNotIn(OFFER_SESSION_KEY, request.session)
        self.assertFalse(SignInDeviceLocation.objects.exists())


@override_settings(**ENABLED)
@skipUnless(connection.vendor == "postgresql", POSTGRES_REQUIRED)
class DeviceLocationConcurrencyTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("device-race")
        self.client = Client()
        seed_offer_state(self.client, self.user)

    def _racing_clients(self):
        clients = []
        for _ in range(2):
            client = Client()
            client.cookies.update(self.client.cookies)
            clients.append(client)
        return clients

    def test_simultaneous_offers_have_one_winner(self):
        barrier = Barrier(2, timeout=10)

        def submit(client):
            try:
                barrier.wait()
                response = post_offer(client)
                return (
                    response.status_code,
                    response.json().get("reference") if response.status_code == 200 else None,
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, self._racing_clients()))

        self.assertEqual(sorted(code for code, _ in results), [200, 404])
        reference = next(value for code, value in results if code == 200)
        self.assertTrue(reference)
        record = SignInDeviceLocation.objects.get()
        self.assertEqual(record.status, SignInDeviceLocation.Status.OFFERED)
        self.assertEqual(self.client.session.get(REFERENCE_SESSION_KEY), reference)

    def test_simultaneous_completions_have_one_winner(self):
        reference = post_offer(self.client).json()["reference"]
        barrier = Barrier(2, timeout=10)
        payloads = [
            {
                "reference": reference,
                "status": "captured",
                "latitude": 14.5,
                "longitude": 120.9,
                "accuracy": 10,
                "timestamp": int(time.time() * 1000),
            },
            {"reference": reference, "status": "declined"},
        ]

        def submit(pair):
            client, payload = pair
            try:
                barrier.wait()
                return post_complete(client, payload).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(submit, zip(self._racing_clients(), payloads)))

        self.assertEqual(sorted(codes), [204, 404])
        record = SignInDeviceLocation.objects.get()
        self.assertIn(record.status, {"captured", "declined"})
        if record.status == "captured":
            self.assertIsNotNone(record.latitude)
        else:
            self.assertIsNone(record.latitude)
