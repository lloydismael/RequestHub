import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from accounts.models import SignInLog
from accounts.observation_proof import sign_envelope
from accounts.test_sign_in_observation import ENABLED, ISSUER, ORIGIN, PRIVATE


@override_settings(**ENABLED)
@skipUnless(connection.vendor == 'postgresql', 'Requires independent PostgreSQL transactions')
class ObservationConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.client = Client(HTTP_HOST='127.0.0.1:8000', HTTP_ORIGIN=ORIGIN)
        self.reference = self.client.get('/').context['observation_reference']

    def submit(self):
        self.client.post('/', {'username': 'synthetic', 'password': 'wrong', 'include_browser_ip': 'on',
                               'observation_reference': self.reference})

    def challenge(self):
        return self.client.post(reverse('accounts:observation-challenge'), {'reference': self.reference},
                                content_type='application/json')

    def test_rollback_never_exposes_a_challenge(self):
        with transaction.atomic():
            self.submit()
            self.assertTrue(SignInLog.objects.exists())
            self.assertEqual(self.challenge().status_code, 404)
            transaction.set_rollback(True)
        self.assertFalse(SignInLog.objects.exists())
        self.assertEqual(self.challenge().status_code, 404)

    def test_simultaneous_results_cannot_overwrite_each_other(self):
        self.submit()
        nonce = self.challenge().json()['challenge']
        barrier = Barrier(2, timeout=5)

        def save(ip):
            try:
                client = Client(HTTP_HOST='127.0.0.1:8000', HTTP_ORIGIN=ORIGIN)
                client.cookies.update(self.client.cookies)
                now = int(time.time())
                proof = sign_envelope(private_key=PRIVATE, issuer=ISSUER, origin=ORIGIN, challenge=nonce,
                                      observed_at=now, expires_at=now + 60, ip=ip)
                barrier.wait()
                result = client.post(reverse('accounts:observation-complete'),
                                     {'reference': self.reference, 'envelope': proof}, content_type='application/json')
                return result.status_code, ip
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(pool.map(save, ['8.8.8.8', '1.1.1.1']))
        self.assertEqual(set(results), {204, 404})
        self.assertEqual(SignInLog.objects.get().browser_public_ip, results[204])
