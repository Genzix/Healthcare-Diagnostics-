"""
The patient's own medicine list ("My medicines"): added by hand, or from a prescription they
uploaded (prescriptions app), always after the patient confirms. We only record what the
doctor wrote; nothing here suggests or changes a dose.
"""
import datetime as dt
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

FORMS = ['TABLET', 'CAPSULE', 'SYRUP', 'SACHET', 'INJECTION', 'DROPS', 'OINTMENT', 'INHALER', 'OTHER']
FREQUENCIES = ['DAILY', 'WEEKLY', 'AS_NEEDED', 'OTHER']
TIMINGS = ['BEFORE_FOOD', 'AFTER_FOOD', 'WITH_FOOD', 'EMPTY_STOMACH', 'BEDTIME', 'UNKNOWN']
SLOTS = ['MORNING', 'AFTERNOON', 'NIGHT']
ANY_SLOT = 'ANY'     # a daily / weekly medicine without a written time of day
TIMING_LABELS = {
    'BEFORE_FOOD': 'Before food', 'AFTER_FOOD': 'After food', 'WITH_FOOD': 'With food',
    'EMPTY_STOMACH': 'Empty stomach', 'BEDTIME': 'At bedtime', 'UNKNOWN': '',
}


def local_today():
    """Today in the business time zone (patients are in India; settings.TIME_ZONE is UTC)."""
    from partners.models import business_today
    return business_today()


def _choices(values):
    return [(v, v.replace('_', ' ').title()) for v in values]


FRACTIONS = {Decimal('0.25'): '¼', Decimal('0.5'): '½', Decimal('0.75'): '¾'}


def format_dose(v):
    """1 -> '1', 0.5 -> '½', 1.5 -> '1½', None -> '0' (as written in 1-0-1 notation)."""
    if not v:
        return '0'
    v = Decimal(v)
    whole = int(v)
    symbol = FRACTIONS.get(v - whole)
    if symbol:
        return f"{whole or ''}{symbol}"
    return f'{v:f}'.rstrip('0').rstrip('.')


class Medication(models.Model):
    SOURCE_MANUAL = 'MANUAL'
    SOURCE_PRESCRIPTION = 'PRESCRIPTION'

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='medications')
    name = models.CharField(max_length=120, help_text="As on the strip / prescription, e.g. 'Dolo 650'")
    generic_name = models.CharField(max_length=120, blank=True, help_text="e.g. Paracetamol")
    form = models.CharField(max_length=12, choices=_choices(FORMS), default='TABLET')
    strength = models.CharField(max_length=40, blank=True, help_text="e.g. 650 mg, 60000 IU")

    # Indian 1-0-1 notation: how many units in the morning / afternoon / night (½ allowed).
    dose_morning = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    dose_afternoon = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    dose_night = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    frequency = models.CharField(max_length=12, choices=_choices(FREQUENCIES), default='DAILY')
    timing = models.CharField(max_length=16, choices=_choices(TIMINGS), default='UNKNOWN')
    instructions = models.CharField(max_length=200, blank=True, help_text="e.g. 'Once a week on Sunday'")

    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True, help_text="Last day; empty = ongoing")
    quantity = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Units bought / prescribed")

    source = models.CharField(max_length=14, default=SOURCE_MANUAL,
                              choices=[(SOURCE_MANUAL, 'Added by patient'), (SOURCE_PRESCRIPTION, 'From a prescription')])
    prescription = models.ForeignKey('prescriptions.Prescription', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='medications')
    stopped_at = models.DateTimeField(null=True, blank=True)

    # Reminders (see medications/reminders.py). Times default to a suggestion from the patient's
    # meal routine and this medicine's timing; reminder_times holds per-slot overrides {"MORNING": "07:45"}.
    reminders_enabled = models.BooleanField(default=True)
    reminder_times = models.JSONField(default=dict, blank=True)
    refill_notified_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-start_date', 'name']
        indexes = [models.Index(fields=['user', 'stopped_at'])]

    def __str__(self):
        return f"{self.name} ({self.dose_pattern}) · user {self.user_id}"

    @property
    def dose_pattern(self):
        doses = (self.dose_morning, self.dose_afternoon, self.dose_night)
        if all(d is None for d in doses):
            return ''
        return '-'.join(format_dose(d) for d in doses)

    def is_active(self, today=None):
        today = today or local_today()
        return self.stopped_at is None and (self.end_date is None or self.end_date >= today)

    def due_slots(self, day):
        """Slots to take on `day` ([] if not due)."""
        if not self.is_active(day) or day < self.start_date or self.frequency in ('AS_NEEDED', 'OTHER'):
            return []
        if self.frequency == 'WEEKLY' and day.weekday() != self.start_date.weekday():
            return []
        doses = dict(zip(SLOTS, (self.dose_morning, self.dose_afternoon, self.dose_night)))
        slots = [s for s in SLOTS if doses[s]]
        return slots or [ANY_SLOT]

    def days_left(self, today=None):
        if not self.end_date:
            return None
        today = today or local_today()
        return max((self.end_date - max(today, self.start_date)).days + 1, 0)

    @staticmethod
    def end_for(start, duration_days):
        return start + dt.timedelta(days=duration_days - 1) if duration_days else None


class MedicationDose(models.Model):
    """One 'taken' tick: medicine x day x slot."""
    medication = models.ForeignKey(Medication, on_delete=models.CASCADE, related_name='doses')
    date = models.DateField()
    slot = models.CharField(max_length=10)
    taken_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-date', 'slot']
        constraints = [models.UniqueConstraint(fields=['medication', 'date', 'slot'], name='uniq_medication_dose')]


class ReminderSettings(models.Model):
    """The patient's routine; reminder times are suggested from it. One row per user, created on first change."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='medication_reminder_settings')
    enabled = models.BooleanField(default=True)
    breakfast_time = models.TimeField(default=dt.time(8, 30))
    lunch_time = models.TimeField(default=dt.time(13, 30))
    dinner_time = models.TimeField(default=dt.time(20, 30))
    bedtime = models.TimeField(default=dt.time(22, 30))
    follow_up = models.BooleanField(default=True, help_text='Nudge once more if a dose is still not ticked an hour later')
    refill_alerts = models.BooleanField(default=True)
    # Push / lock-screen text says "Time for your morning medicines (2)" instead of the names.
    # On by default: anyone can read a lock screen, and push text passes through the push provider.
    hide_medicine_names = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Reminder settings · user {self.user_id}'

    @classmethod
    def for_user(cls, user):
        """Saved settings, or unsaved defaults (no row until the patient changes something)."""
        return cls.objects.filter(user=user).first() or cls(user=user)


class MedicationReminder(models.Model):
    """One reminder sent for medicine x day x slot. The unique row is what makes sending idempotent."""
    medication = models.ForeignKey(Medication, on_delete=models.CASCADE, related_name='reminders')
    date = models.DateField()
    slot = models.CharField(max_length=10)
    due_at = models.DateTimeField()
    sent_at = models.DateTimeField(default=timezone.now)
    follow_up_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-due_at']
        constraints = [models.UniqueConstraint(fields=['medication', 'date', 'slot'], name='uniq_medication_reminder')]
        indexes = [models.Index(fields=['follow_up_sent_at', 'due_at'])]
