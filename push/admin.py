from django.contrib import admin

from .models import NotificationPreference, PushDevice, SentReminder


@admin.register(PushDevice)
class PushDeviceAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'platform', 'last_seen_at', 'last_sent_at', 'failures')
    list_filter = ('platform',)
    search_fields = ('user__phone_number',)
    readonly_fields = ('token', 'created_at', 'last_seen_at', 'last_sent_at')


@admin.register(NotificationPreference)
class NotificationPreferenceAdmin(admin.ModelAdmin):
    list_display = ('user', 'muted', 'updated_at')
    search_fields = ('user__phone_number',)


@admin.register(SentReminder)
class SentReminderAdmin(admin.ModelAdmin):
    list_display = ('key', 'created_at')
    search_fields = ('key',)
