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
        today = today or timezone.localdate()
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
        today = today or timezone.localdate()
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
