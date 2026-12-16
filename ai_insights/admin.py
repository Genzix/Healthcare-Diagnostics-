from django.contrib import admin

from .models import AIPreference, DailyCheckIn, ReportInsight


@admin.register(ReportInsight)
class ReportInsightAdmin(admin.ModelAdmin):
    list_display = ('booking', 'user', 'status', 'overall_status', 'revision', 'attempts', 'generated_at')
    list_filter = ('status', 'overall_status', 'data_quality')
    search_fields = ('booking__booking_id', 'user__phone_number')
    readonly_fields = ('usage', 'input_fingerprint', 'created_at', 'updated_at')


@admin.register(DailyCheckIn)
class DailyCheckInAdmin(admin.ModelAdmin):
    list_display = ('user', 'date', 'topic', 'source', 'answered_at')
    list_filter = ('source', 'topic')


@admin.register(AIPreference)
class AIPreferenceAdmin(admin.ModelAdmin):
    list_display = ('user', 'consent_given_at', 'consent_withdrawn_at', 'auto_review_reports', 'daily_checkin_enabled')
