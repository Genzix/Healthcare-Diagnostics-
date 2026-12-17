from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from . import fcm
from .models import PushDevice

User = get_user_model()
TOKEN = 'f' * 40


def _res(status, body=None, headers=None):
    r = mock.Mock(status_code=status, headers=headers or {}, text='')
    r.json.return_value = body or {}
    return r


def _dead():
    return _res(404, {'error': {'status': 'NOT_FOUND', 'message': 'Requested entity was not found.',
                                'details': [{'errorCode': 'UNREGISTERED'}]}})


class DeviceApiTests(TestCase):
    def setUp(self):
        self.a = User.objects.create_user(phone_number='+919811100051', first_name='A', is_phone_verified=True)
        self.b = User.objects.create_user(phone_number='+919811100052', first_name='B', is_phone_verified=True)
        self.client = APIClient()

    def test_register_is_idempotent_and_moves_between_users(self):
        self.client.force_authenticate(self.a)
        for _ in range(2):
            self.assertEqual(self.client.post('/api/push/devices/', {'token': TOKEN}, format='json').status_code, 201)
        self.assertEqual(PushDevice.objects.get().user, self.a)
        self.client.force_authenticate(self.b)        # B signs in on the same browser
        self.client.post('/api/push/devices/', {'token': TOKEN}, format='json')
        self.assertEqual(PushDevice.objects.get().user, self.b)

    def test_unregister_only_own_token(self):
        PushDevice.objects.create(user=self.b, token=TOKEN)
        self.client.force_authenticate(self.a)
        self.client.post('/api/push/devices/unregister/', {'token': TOKEN}, format='json')
        self.assertTrue(PushDevice.objects.exists())
        self.client.force_authenticate(self.b)
        self.client.post('/api/push/devices/unregister/', {'token': TOKEN}, format='json')
        self.assertFalse(PushDevice.objects.exists())

    def test_rejects_junk(self):
        self.client.force_authenticate(self.a)
        self.assertEqual(self.client.post('/api/push/devices/', {'token': 'x'}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/push/devices/', {'token': TOKEN, 'platform': 'NOKIA'}, format='json').status_code, 400)


@override_settings(FCM_PROJECT_ID='demo-project')
@mock.patch.object(fcm, '_access_token', return_value='tok')
@mock.patch.object(fcm.time, 'sleep')
class SenderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(phone_number='+919811100053', first_name='C', is_phone_verified=True)

    def test_no_devices_is_skipped(self, *_):
        self.assertFalse(fcm.FCMPushBackend().send(self.user, 't', 'b', {'type': 'MEDICINE_REMINDER'}))

    def test_web_message_is_data_only_with_link_and_short_ttl(self, *_):
        PushDevice.objects.create(user=self.user, token=TOKEN)
        with mock.patch.object(fcm.requests, 'post', return_value=_res(200)) as post:
            self.assertTrue(fcm.FCMPushBackend().send(self.user, 'Time for Dolo', 'Take it', {'type': 'MEDICINE_REMINDER', 'notification_id': 7}))
        url, msg = post.call_args.args[0], post.call_args.kwargs['json']['message']
        self.assertIn('/projects/demo-project/messages:send', url)
        self.assertNotIn('notification', msg)
        self.assertEqual(msg['data']['link'], '/profile#medicines')
        self.assertEqual(msg['data']['notification_id'], '7')        # FCM data must be strings
        self.assertEqual(msg['webpush']['headers'], {'Urgency': 'high', 'TTL': str(fcm.REMINDER_TTL)})
        self.assertIsNotNone(PushDevice.objects.get().last_sent_at)

    def test_native_message_has_os_notification(self, *_):
        msg = fcm.build_message(TOKEN, 'ANDROID', 'T', 'B', {'type': 'MEDICINE_REMINDER'})['message']
        self.assertEqual(msg['notification'], {'title': 'T', 'body': 'B'})
        self.assertEqual(msg['android']['priority'], 'high')
        self.assertEqual(msg['android']['notification']['channel_id'], 'reminders')

    def test_dead_token_is_removed_and_others_still_get_it(self, *_):
        PushDevice.objects.create(user=self.user, token='dead' + TOKEN)
        PushDevice.objects.create(user=self.user, token='live' + TOKEN)

        def post(url, json, **kw):
            return _dead() if json['message']['token'].startswith('dead') else _res(200)
        with mock.patch.object(fcm.requests, 'post', side_effect=post):
            self.assertTrue(fcm.FCMPushBackend().send(self.user, 't', 'b', {}))
        self.assertEqual(list(PushDevice.objects.values_list('token', flat=True)), ['live' + TOKEN])

    def test_transient_errors_retry_then_raise(self, *_):
        PushDevice.objects.create(user=self.user, token=TOKEN)
        with mock.patch.object(fcm.requests, 'post', side_effect=[_res(503), _res(200)]) as post:
            self.assertTrue(fcm.FCMPushBackend().send(self.user, 't', 'b', {}))
            self.assertEqual(post.call_count, 2)
        with mock.patch.object(fcm.requests, 'post', return_value=_res(503)):
            with self.assertRaises(fcm.FCMError):
                fcm.FCMPushBackend().send(self.user, 't', 'b', {})
        self.assertEqual(PushDevice.objects.get().failures, 1)

    @override_settings(PUSH_NOTIFICATION_BACKEND='push.fcm.FCMPushBackend')
    def test_notify_marks_notification_sent(self, *_):
        from bookings.notifications import notify
        PushDevice.objects.create(user=self.user, token=TOKEN)
        with mock.patch.object(fcm.requests, 'post', return_value=_res(200)):
            with self.captureOnCommitCallbacks(execute=True):
                n = notify(self.user, 'MEDICINE_REMINDER', 'Time for Dolo', 'Take it', push=True)
        n.refresh_from_db()
        self.assertEqual(n.push_status, 'SENT')
