from django.contrib import admin

from .models import PushDevice


@admin.register(PushDevice)
class PushDeviceAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'platform', 'last_seen_at', 'last_sent_at', 'failures')
    list_filter = ('platform',)
    search_fields = ('user__phone_number',)
    readonly_fields = ('token', 'created_at', 'last_seen_at', 'last_sent_at')
