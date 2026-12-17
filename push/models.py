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


class NotificationPreference(models.Model):
    """
    Push categories this user has turned off, per portal: ['PATIENT:MEDICINES', 'PARTNER:BOOKINGS'].
    Keyed by portal because one account can be a patient *and* a partner: muting the lab's new-booking
    alerts must not silence their own booking updates. In-app notifications are unaffected.
    """
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='notification_preference')
    muted = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'push prefs · user {self.user_id} · muted {self.muted}'

    @classmethod
    def muted_for(cls, user):
        row = cls.objects.filter(user=user).only('muted').first()
        return set(row.muted) if row else set()

    @classmethod
    def is_muted(cls, user, audience, category):
        return f'{audience}:{category}' in cls.muted_for(user)


class SentReminder(models.Model):
    """
    One row per reminder sent (e.g. 'booking:BK123:day-before'). Created *before* sending so two
    overlapping cron runs can never send the same reminder twice.
    """
    key = models.CharField(max_length=120, unique=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        return self.key
