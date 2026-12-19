"""
Video / voice consultations, run on Exi (see consultations/exi.py), and what the doctor
gives the patient during or after one: a prescription with medicines and suggested tests.

    doctor taps "Call"  ->  Exi call (doctor in, patient ringing)  ->  push rings the patient app
    -> patient answers in the app (Exi participant API, LiveKit media)
    -> Exi webhooks: call.active / call.ended / recording.ready / transcript.ready
    -> transcript gets an AI draft summary for the doctor (never shown to the patient as advice)

A prescription is written by the doctor and is final once sent: a correction is a new one.
The patient adds its tests to the cart and its medicines to "My medicines" with one tap each.
"""
from django.conf import settings
from django.db import models

from medications.models import FORMS, FREQUENCIES, TIMINGS


def _choices(values):
    return [(v, v.replace('_', ' ').title()) for v in values]


class ConsultationCall(models.Model):
    RINGING, ACTIVE, ENDED, MISSED, REJECTED, CANCELLED = 'ringing', 'active', 'ended', 'missed', 'rejected', 'cancelled'
    STATUS_CHOICES = [(s, s.title()) for s in (RINGING, ACTIVE, ENDED, MISSED, REJECTED, CANCELLED)]
    LIVE = (RINGING, ACTIVE)

    appointment = models.ForeignKey('doctors.DoctorAppointment', on_delete=models.CASCADE, related_name='calls')
    exi_call_id = models.UUIDField(unique=True)
    call_type = models.CharField(max_length=5, choices=[('video', 'Video'), ('voice', 'Voice')], default='video')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=RINGING, db_index=True)
    record = models.BooleanField(default=False, help_text="Recording started on its own once both are in")
    transcribe = models.BooleanField(default=False, help_text="The doctor wants a transcript; it starts once the patient agrees")
    created_at = models.DateTimeField(auto_now_add=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Call {self.exi_call_id} · {self.appointment.reference} · {self.status}"

    @property
    def is_live(self):
        return self.status in self.LIVE


class ConsultationRecording(models.Model):
    call = models.ForeignKey(ConsultationCall, on_delete=models.CASCADE, related_name='recordings')
    exi_recording_id = models.UUIDField(unique=True)
    state = models.CharField(max_length=10)  # ready / failed
    audio_only = models.BooleanField(default=False)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    file_size = models.PositiveBigIntegerField(null=True, blank=True)
    error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class AINotesConsent(models.Model):
    """The patient's yes or no, per appointment, to being transcribed and to an AI (Google Gemini) reading
    it to write notes for their doctor. No row = not asked yet = no transcript and no AI."""
    appointment = models.OneToOneField('doctors.DoctorAppointment', on_delete=models.CASCADE, related_name='ai_notes_consent')
    agreed = models.BooleanField()
    decided_at = models.DateTimeField()


class ConsultationTranscript(models.Model):
    """What was said (from live captions on each phone), and the AI's draft notes for the doctor."""
    PENDING, READY, FAILED, DISABLED, SKIPPED = 'PENDING', 'READY', 'FAILED', 'DISABLED', 'SKIPPED'

    call = models.ForeignKey(ConsultationCall, on_delete=models.CASCADE, related_name='transcripts')
    exi_transcript_id = models.UUIDField(unique=True)
    # [{speaker: 'doctor'|'patient'|None, speaker_name, text, spoken_at}]
    lines = models.JSONField(default=list, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    stopped_at = models.DateTimeField(null=True, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    summary_status = models.CharField(max_length=10, default=PENDING)
    summary_error = models.CharField(max_length=300, blank=True)
    summary_requested_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class ConsultationPrescription(models.Model):
    appointment = models.ForeignKey('doctors.DoctorAppointment', on_delete=models.CASCADE, related_name='consult_prescriptions')
    doctor = models.ForeignKey('doctors.Doctor', on_delete=models.PROTECT, related_name='+')
    call = models.ForeignKey(ConsultationCall, on_delete=models.SET_NULL, null=True, blank=True, related_name='prescriptions',
                             help_text="The call it was sent during, if any")
    diagnosis = models.CharField(max_length=300, blank=True)
    advice = models.TextField(blank=True, help_text="Suggestions for the patient: diet, rest, warning signs…")
    follow_up_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Prescription {self.pk} · {self.appointment.reference}"


class ConsultationMedicine(models.Model):
    prescription = models.ForeignKey(ConsultationPrescription, on_delete=models.CASCADE, related_name='medicines')
    position = models.PositiveSmallIntegerField(default=0)
    name = models.CharField(max_length=120)
    generic_name = models.CharField(max_length=120, blank=True)
    form = models.CharField(max_length=12, choices=_choices(FORMS), default='TABLET')
    strength = models.CharField(max_length=40, blank=True)
    dose_morning = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    dose_afternoon = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    dose_night = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    frequency = models.CharField(max_length=12, choices=_choices(FREQUENCIES), default='DAILY')
    timing = models.CharField(max_length=16, choices=_choices(TIMINGS), default='UNKNOWN')
    instructions = models.CharField(max_length=200, blank=True)
    duration_days = models.PositiveSmallIntegerField(null=True, blank=True)
    quantity = models.PositiveSmallIntegerField(null=True, blank=True)
    added_medication = models.ForeignKey('medications.Medication', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='+', help_text="Set once the patient adds it to their medicines")

    class Meta:
        ordering = ['position', 'id']


class SuggestedTest(models.Model):
    prescription = models.ForeignKey(ConsultationPrescription, on_delete=models.CASCADE, related_name='suggested_tests')
    test = models.ForeignKey('diagnostics.DiagnosticTest', on_delete=models.PROTECT, related_name='+')
    note = models.CharField(max_length=200, blank=True, help_text="e.g. 'fasting, before next visit'")
    added_to_cart_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['id']
        unique_together = ('prescription', 'test')


class ExiWebhookDelivery(models.Model):
    """Exi retries webhooks: one row per delivery id, so each is applied once."""
    delivery_id = models.UUIDField(unique=True)
    event_type = models.CharField(max_length=40)
    received_at = models.DateTimeField(auto_now_add=True)
