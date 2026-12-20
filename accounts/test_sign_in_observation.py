import time
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.models import SignInLog, User
from accounts.observation_proof import generate_keypair, sign_envelope

PRIVATE, PUBLIC = generate_keypair()
ORIGIN = 'http://127.0.0.1:8000'
ISSUER = 'https://observer.example'
ENABLED = dict(
    DEBUG=True, SIGN_IN_F5_ENABLED=True, SIGN_IN_F5_ORIGIN=ORIGIN,
    SIGN_IN_F5_OBSERVER_URL=ISSUER, SIGN_IN_F5_PUBLIC_KEY=PUBLIC, TRUSTED_PROXY_CIDRS=[],
)


@override_settings(**ENABLED)
class EligibilityTests(TestCase):
    def setUp(self):
        self.client = Client(HTTP_HOST='127.0.0.1:8000')

    def test_consent_only_on_configured_loopback_login(self):
        page = self.client.get('/')
        self.assertContains(page, 'name="include_browser_ip"')
        self.assertContains(page, ISSUER)
        for changes in (
            {'SIGN_IN_F5_ENABLED': False}, {'DEBUG': False}, {'SIGN_IN_F5_PUBLIC_KEY': 'invalid'},
            {'SIGN_IN_F5_OBSERVER_URL': 'http://observer.example'}, {'SIGN_IN_F5_OBSERVER_URL': ISSUER + '/path'},
            {'SIGN_IN_F5_ORIGIN': 'http://127.0.0.1:8001'}, {'TRUSTED_PROXY_CIDRS': ['127.0.0.1']},
        ):
            with self.subTest(changes=changes), self.settings(**changes):
                self.assertNotContains(self.client.get('/'), 'sign-in-observation.js')
        self.assertNotContains(self.client.get('/', REMOTE_ADDR='10.0.0.3'), 'include_browser_ip')

    def test_observer_route_is_disabled_by_default(self):
        self.assertEqual(self.client.get(reverse('accounts:network-observation')).status_code, 404)


class AttemptMixin:
    def setUp(self):
        super().setUp()
        cache.clear()
        self.client = Client(HTTP_HOST='127.0.0.1:8000', enforce_csrf_checks=True)
        self.user = User.objects.create_user(username='synthetic', password='synthetic-pass', role=User.Roles.ENGINEER)

    def submit(self, *, success=False, consent=True, ref=None):
        page = self.client.get('/')
        ref = ref or page.context['observation_reference']
        data = {'username': self.user.username, 'password': 'synthetic-pass' if success else 'wrong',
                'observation_reference': ref, 'csrfmiddlewaretoken': page.context['csrf_token']}
        if consent:
            data['include_browser_ip'] = 'on'
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post('/', data, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 302 if success else 200)
        return ref

    def post_local(self, ref, envelope=None):
        data = {'reference': ref}
        route = 'observation-challenge'
        if envelope is not None:
            data['envelope'] = envelope
            route = 'observation-complete'
        return self.client.post(reverse('accounts:' + route), data, content_type='application/json',
                                HTTP_ORIGIN=ORIGIN, HTTP_X_CSRFTOKEN=self.client.cookies['csrftoken'].value)

    def signed(self, ref):
        challenge = self.post_local(ref).json()['challenge']
        now = int(time.time())
        return sign_envelope(private_key=PRIVATE, issuer=ISSUER, origin=ORIGIN, challenge=challenge,
                             observed_at=now, expires_at=now + 60, ip='8.8.8.8', location='Example City')


@override_settings(**ENABLED)
class AttemptTests(AttemptMixin, TestCase):
    def test_unchecked_and_missing_cache_never_create_a_challenge(self):
        unchecked = self.submit(consent=False)
        self.assertEqual(self.post_local(unchecked).status_code, 404)
        with patch('accounts.sign_in_observation._pending.add', side_effect=OSError('offline')):
            with self.assertLogs('django.test', level='ERROR'):
                ref = self.submit(success=True)
        self.assertEqual(self.post_local(ref).status_code, 404)
        self.assertEqual(SignInLog.objects.count(), 2)

    def test_invalid_or_reused_form_does_not_qualify_another_attempt(self):
        self.assertEqual(self.post_local(self.submit(ref='invalid')).status_code, 404)
        ref = self.submit()
        self.submit(ref=ref)
        self.assertEqual(self.post_local(ref).status_code, 404)
        self.assertFalse(SignInLog.objects.exclude(browser_public_ip='').exists())

    def test_required_password_change_still_takes_priority(self):
        self.user.must_change_password = True
        self.user.save(update_fields=['must_change_password'])
        ref = self.submit(success=True)
        self.assertEqual(self.post_local(ref).status_code, 302)
        self.assertEqual(SignInLog.objects.get().browser_public_ip, '')

    def test_only_submitting_browser_can_request_challenge_once(self):
        ref = self.submit()
        url = reverse('accounts:observation-challenge')
        self.assertEqual(self.client.post(url, {}, content_type='application/json').status_code, 403)
        other = Client(HTTP_HOST='127.0.0.1:8000', HTTP_ORIGIN=ORIGIN)
        self.assertEqual(other.post(url, {'reference': ref}, content_type='application/json').status_code, 404)
        self.assertEqual(self.post_local(ref).status_code, 200)
        self.assertEqual(self.post_local(ref).status_code, 404)


@override_settings(**ENABLED)
class CompletionTests(AttemptMixin, TestCase):
    def test_estimates_are_separate_for_success_and_failure_after_session_rotation(self):
        failed = self.submit()
        success = self.submit(success=True)
        proof = self.signed(success)
        self.assertEqual(self.post_local(failed, proof).status_code, 404)
        self.assertEqual(self.post_local(success, proof).status_code, 204)
        self.assertEqual(self.post_local(success, proof).status_code, 204)
        self.assertEqual(self.post_local(success, {**proof, 'ip': '1.1.1.1'}).status_code, 404)
        self.assertEqual(SignInLog.objects.get(outcome='failed').browser_public_ip, '')
        self.assertEqual(self.post_local(failed, self.signed(failed)).status_code, 204)
        for log in SignInLog.objects.all():
            self.assertEqual((log.ip_address, log.ip_source, log.ip_location), ('127.0.0.1', 'peer', ''))
            self.assertEqual((log.browser_public_ip, log.browser_ip_location), ('8.8.8.8', 'Example City'))
            self.assertIsNotNone(log.browser_observed_at)

    def test_no_update_after_expiration_or_for_different_attempt(self):
        ref = self.submit()
        proof = self.signed(ref)
        second = self.submit()
        self.signed(second)
        self.assertEqual(self.post_local(second, proof).status_code, 404)
        with patch('time.time', return_value=time.time() + 61):
            self.assertEqual(self.post_local(ref, proof).status_code, 404)
        self.assertFalse(SignInLog.objects.exclude(browser_public_ip='').exists())
