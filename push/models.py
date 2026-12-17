"""Devices that receive push notifications (an FCM registration token per browser / app install)."""
from django.conf import settings
from django.db import models


class PushDevice(models.Model):
    WEB, ANDROID, IOS = 'WEB', 'ANDROID', 'IOS'
    PLATFORMS = [(WEB, 'Web browser'), (ANDROID, 'Android app'), (IOS, 'iOS app')]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='push_devices')
    # FCM tokens are ~160-200 chars today; Google documents no maximum, so leave room.
    token = models.CharField(max_length=512, unique=True)
    platform = models.CharField(max_length=8, choices=PLATFORMS, default=WEB)
    user_agent = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    failures = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['-last_seen_at']
        indexes = [models.Index(fields=['user', 'last_seen_at'])]

    def __str__(self):
        return f'{self.platform} device · user {self.user_id}'
