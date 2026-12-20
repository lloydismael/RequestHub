from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import SignInLog, User


@override_settings(SIGN_IN_PLACE_DB='', SIGN_IN_MAP_MBTILES='')
class ActivityLocationTests(TestCase):
    def setUp(self):
        self.viewer = User.objects.create_user(username='log-viewer', role=User.Roles.ADMIN, must_change_password=False)
        self.client.force_login(self.viewer)
        self.log = SignInLog.objects.get(user=self.viewer)
        self.activity = reverse('hub:management') + '?tab=activity'
        self.detail = reverse('hub:activity-location', args=[self.log.pk])

    def attach(self, status='captured', **kwargs):
        from accounts.models import SignInDeviceLocation

        now = timezone.now()
        if status == 'captured':
            kwargs.update(latitude=14.56321, longitude=121.02345, accuracy=32.5, captured_at=now, received_at=now)
        return SignInDeviceLocation.objects.create(
            log=self.log, status=status, expires_at=now + timedelta(minutes=5), **kwargs,
        )

    def test_uncollected_expired_and_declined_are_distinct_and_not_mappable(self):
        self.assertContains(self.client.get(self.activity), 'Not collected')
        location = self.attach('offered')
        self.assertContains(self.client.get(self.activity), 'Awaiting response')
        location.expires_at = timezone.now() - timedelta(seconds=1)
        location.save()
        self.assertContains(self.client.get(self.activity), 'No response received')
        location.status = 'declined'
        location.save()
        response = self.client.get(self.activity)
        self.assertContains(response, 'Not shared')
        self.assertNotContains(response, self.detail)
        self.assertEqual(self.client.get(self.detail).status_code, 404)

    def test_only_expansion_loads_reading_and_missing_packs_preserve_position(self):
        self.attach()
        with patch('hub.offline_location.location_detail') as lookup:
            response = self.client.get(self.activity)
            lookup.assert_not_called()
        self.assertContains(response, self.detail)
        self.assertNotContains(response, '14.56321')
        self.assertIn('no-store', response['Cache-Control'])
        with patch('hub.offline_location.location_detail') as lookup:
            response = self.client.get(self.detail)
            lookup.assert_not_called()
        self.assertIn('private', response['Cache-Control'])
        self.assertIn('no-store', response['Cache-Control'])
        data = response.json()
        self.assertEqual((data['latitude'], data['longitude'], data['accuracy']), (14.56321, 121.02345, 32.5))
        self.assertIn('PHT', data['captured'])
        self.assertFalse(data['place'])
        self.assertFalse(data['image'])
        self.assertFalse(data['map_note'])
        self.assertFalse(data['attribution'])
        self.log.delete()
        self.assertEqual(self.client.get(self.detail).status_code, 404)

    def test_access_rechecked_after_role_change_and_logout(self):
        self.attach()
        self.viewer.role = User.Roles.PM_ESG
        self.viewer.save(update_fields=['role'])
        self.assertEqual(self.client.get(self.detail).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.detail).status_code, 302)
