"""
AI second-opinion on released lab reports, and the daily 1MinDoc check-in.

Everything here is decision SUPPORT for the patient, never a diagnosis: every payload
carries the disclaimer and steers the patient to a doctor.
"""
from django.conf import settings
from django.db import models


class AIPreference(models.Model):
    """
    The patient's explicit consent to send their report to the AI provider. Reports are
    health data going to a third-party processor, so nothing is sent until this exists.
    """
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='ai_preference')
    consent_given_at = models.DateTimeField(null=True, blank=True)
    consent_version = models.CharField(max_length=20, blank=True)
    consent_withdrawn_at = models.DateTimeField(null=True, blank=True)
    auto_review_reports = models.BooleanField(default=True, help_text="Review every new report automatically once released")
    daily_checkin_enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def has_consent(self):
        return bool(self.consent_given_at) and not self.consent_withdrawn_at

    def __str__(self):
        return f"AI preference · user {self.user_id} · {'consented' if self.has_consent else 'no consent'}"


class ReportInsight(models.Model):
    """One AI review per booking; answering follow-up questions produces a new revision."""

    CONSENT_REQUIRED = 'CONSENT_REQUIRED'
    QUEUED = 'QUEUED'
    PROCESSING = 'PROCESSING'
    NEEDS_INFO = 'NEEDS_INFO'
    READY = 'READY'
    FAILED = 'FAILED'
    DISABLED = 'DISABLED'
    STATUS_CHOICES = (
        (CONSENT_REQUIRED, 'Waiting for the patient’s consent'),
        (QUEUED, 'Queued'),
        (PROCESSING, 'Reading the report'),
        (NEEDS_INFO, 'Needs answers from the patient'),
        (READY, 'Ready'),
        (FAILED, 'Failed (will retry)'),
        (DISABLED, 'AI review not configured'),
    )
    RUNNABLE = (QUEUED, FAILED)

    booking = models.OneToOneField('bookings.Booking', on_delete=models.CASCADE, related_name='ai_insight')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='report_insights')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=QUEUED, db_index=True)
    revision = models.PositiveSmallIntegerField(default=0, help_text="0 = never generated; +1 per generation")

    # ── Result (validated + sanitised model output) ──
    data_quality = models.CharField(max_length=20, blank=True)       # SUFFICIENT | PARTIAL | INSUFFICIENT
    overall_status = models.CharField(max_length=20, blank=True)     # NORMAL | ATTENTION | URGENT
    summary = models.TextField(blank=True)
    findings = models.JSONField(default=list, blank=True)
    red_flags = models.JSONField(default=list, blank=True)
    suggestions = models.JSONField(default=list, blank=True)
    recommended_specialties = models.JSONField(default=list, blank=True)
    follow_up_tests = models.JSONField(default=list, blank=True)
    questions = models.JSONField(default=list, blank=True)
    answers = models.JSONField(default=dict, blank=True, help_text="{question_id: answer} from the patient")
    doctor_brief = models.TextField(blank=True, help_text="Concise clinical summary for a consulting doctor")

    # ── Bookkeeping ──
    model_name = models.CharField(max_length=80, blank=True)
    prompt_version = models.CharField(max_length=20, blank=True)
    input_fingerprint = models.CharField(max_length=64, blank=True, help_text="Report hash + answers + prompt version")
    usage = models.JSONField(default=dict, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True)
    queued_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    generated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'status'])]

    def __str__(self):
        return f"Insight {self.booking_id} r{self.revision} · {self.status}"


class DailyCheckIn(models.Model):
    """The one question 1MinDoc asks a patient each day, and their answer."""

    SOURCE_AI = 'AI'
    SOURCE_RULES = 'RULES'

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='daily_checkins')
    date = models.DateField(db_index=True)
    topic = models.CharField(max_length=40, blank=True)
    question = models.CharField(max_length=300)
    answer_type = models.CharField(max_length=20, default='YES_NO')   # YES_NO | SINGLE_CHOICE | SCALE | NUMBER | TEXT
    options = models.JSONField(default=list, blank=True)
    why = models.CharField(max_length=300, blank=True, help_text="Why we ask (shown under the question)")
    tip = models.TextField(blank=True, help_text="Shown once the patient answers")
    source = models.CharField(max_length=10, default=SOURCE_RULES)
    related_insight = models.ForeignKey(ReportInsight, on_delete=models.SET_NULL, null=True, blank=True, related_name='checkins')
    answer = models.JSONField(null=True, blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    notified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date']
        constraints = [models.UniqueConstraint(fields=['user', 'date'], name='uniq_daily_checkin_per_user')]

    def __str__(self):
        return f"{self.user_id} {self.date}: {self.question[:40]}"
