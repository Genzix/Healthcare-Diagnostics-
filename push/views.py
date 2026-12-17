"""
POST /api/push/devices/             {token, platform?}  register this browser / app (idempotent)
POST /api/push/devices/unregister/  {token}             on logout: stop pushing to it
GET  /api/push/devices/                                  {configured, devices: n} for the settings UI
POST /api/push/test/                                     send a test push to my devices
GET  /api/push/preferences/?portal=PATIENT               push categories for this portal, on/off
POST /api/push/preferences/  {portal, category, enabled} turn one category on or off
"""
from django.db import transaction
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from bookings.notifications import CATEGORIES, PORTAL_CATEGORIES

from . import fcm
from .models import NotificationPreference, PushDevice

MAX_DEVICES_PER_USER = 10


class DeviceSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=512, min_length=20, trim_whitespace=True)
    platform = serializers.ChoiceField([p for p, _ in PushDevice.PLATFORMS], default=PushDevice.WEB)


class PushDeviceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({'success': True, 'configured': fcm.is_configured(),
                         'devices': PushDevice.objects.filter(user=request.user).count()})

    def post(self, request):
        s = DeviceSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        token, platform = s.validated_data['token'], s.validated_data['platform']
        with transaction.atomic():
            # A token belongs to one browser: if someone else signed in on it before, it moves to this user.
            PushDevice.objects.update_or_create(token=token, defaults={
                'user': request.user, 'platform': platform, 'failures': 0,
                'user_agent': request.META.get('HTTP_USER_AGENT', '')[:255],
            })
            # Keep the newest few: browsers rotate tokens and old ones linger until FCM rejects them.
            stale = PushDevice.objects.filter(user=request.user).order_by('-last_seen_at')[MAX_DEVICES_PER_USER:]
            PushDevice.objects.filter(pk__in=[d.pk for d in stale]).delete()
        return Response({'success': True, 'configured': fcm.is_configured()}, status=201)


class PushDeviceUnregisterView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        token = str(request.data.get('token') or '').strip()
        if token:
            PushDevice.objects.filter(user=request.user, token=token).delete()
        return Response({'success': True})


class PushTestView(APIView):
    """POST /api/push/test/  send a test push to this user's devices (rate-limited) -> {delivered}."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from django.core.cache import cache
        from bookings.notifications import _backend
        key = f'push:test:{request.user.pk}'
        if not cache.add(key, 1, timeout=20):
            return Response({'success': False, 'code': 'rate_limited', 'message': 'Wait a few seconds and try again.'}, status=429)
        portal = str(request.data.get('portal') or 'PATIENT').upper()
        link = {'PARTNER': '/partner', 'DOCTOR': '/doctor', 'ADMIN': '/admin'}.get(portal, '/profile#notifications')
        try:
            delivered = _backend().send(request.user, 'Notifications are on',
                                        'Updates from 1MinDoc will appear like this.',
                                        {'type': 'TEST', 'link': link, 'tag': 'test'})
        except Exception as exc:  # report, don't 500
            return Response({'success': False, 'code': 'push_failed', 'message': f'Could not send: {exc}'[:200]}, status=502)
        return Response({'success': True, 'delivered': bool(delivered), 'configured': fcm.is_configured()})


# Portal-specific wording for the shared categories.
PORTAL_WORDING = {
    ('PARTNER', 'BOOKINGS'): ('Bookings', 'New booking requests and cancellations for your centre'),
    ('DOCTOR', 'APPOINTMENTS'): ('Appointments', 'New, cancelled and rescheduled consultations, and shared reports'),
}


class PreferenceSerializer(serializers.Serializer):
    portal = serializers.ChoiceField(['PATIENT', 'PARTNER', 'DOCTOR', 'ADMIN'], default='PATIENT')
    category = serializers.CharField(max_length=40)
    enabled = serializers.BooleanField()


class NotificationPreferenceView(APIView):
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _portal(value):
        value = str(value or 'PATIENT').upper()
        return value if value in PORTAL_CATEGORIES else 'PATIENT'

    def _payload(self, user, portal):
        muted = NotificationPreference.muted_for(user)
        cats = []
        for key in PORTAL_CATEGORIES[portal]:
            label, description = PORTAL_WORDING.get((portal, key), CATEGORIES[key])
            cats.append({'key': key, 'label': label, 'description': description,
                         'enabled': f'{portal}:{key}' not in muted})
        return {'success': True, 'portal': portal, 'categories': cats,
                'configured': fcm.is_configured(),
                'devices': PushDevice.objects.filter(user=user).count()}

    def get(self, request):
        portal = self._portal(request.query_params.get('portal'))
        if portal == 'ADMIN' and not _is_admin(request.user):
            portal = 'PATIENT'
        return Response(self._payload(request.user, portal))

    def post(self, request):
        s = PreferenceSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        portal, category, enabled = s.validated_data['portal'], s.validated_data['category'], s.validated_data['enabled']
        if category not in PORTAL_CATEGORIES[portal]:
            return Response({'success': False, 'code': 'invalid_category',
                             'message': 'That notification type is not available here.'}, status=400)
        key = f'{portal}:{category}'
        with transaction.atomic():
            pref, _ = NotificationPreference.objects.select_for_update().get_or_create(user=request.user)
            muted = [k for k in pref.muted if k != key] + ([] if enabled else [key])
            pref.muted = sorted(set(muted))
            pref.save(update_fields=['muted', 'updated_at'])
        return Response(self._payload(request.user, portal))


def _is_admin(user):
    return bool(user.is_superuser or getattr(user, 'role', '') == 'ADMIN')
