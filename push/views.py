"""
POST /api/push/devices/             {token, platform?}  register this browser / app (idempotent)
POST /api/push/devices/unregister/  {token}             on logout: stop pushing to it
GET  /api/push/devices/                                  {configured, devices: n} for the settings UI
POST /api/push/test/                                     send a test push to my devices
"""
from django.db import transaction
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import fcm
from .models import PushDevice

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
        try:
            delivered = _backend().send(request.user, 'Notifications are on',
                                        'Medicine reminders will appear like this.', {'type': 'TEST', 'link': '/profile#medicines'})
        except Exception as exc:  # report, don't 500
            return Response({'success': False, 'code': 'push_failed', 'message': f'Could not send: {exc}'[:200]}, status=502)
        return Response({'success': True, 'delivered': bool(delivered), 'configured': fcm.is_configured()})
