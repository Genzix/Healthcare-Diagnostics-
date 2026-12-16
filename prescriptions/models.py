"""
Prescription upload -> AI reading -> catalogue match -> patient confirms -> tests go to the cart.

The AI only *reads*; the patient always confirms what goes into the cart, and anything the
system is unsure of is queued for an admin, whose fixes become TestAlias rows so the same
handwriting maps by itself next time.
"""
import uuid

from django.conf import settings
from django.db import models


def prescription_upload_to(instance, filename):
    ext = (filename.rsplit('.', 1)[-1] if '.' in filename else 'bin').lower()[:5]
    # Unguessable name: these are health records and MEDIA may be served without auth.
    return f'prescriptions/{instance.user_id}/{uuid.uuid4().hex}.{ext}'


class Prescription(models.Model):
    PROCESSING = 'PROCESSING'
    READY = 'READY'
    NEEDS_REVIEW = 'NEEDS_REVIEW'
    FAILED = 'FAILED'
    DISABLED = 'DISABLED'
    CONFIRMED = 'CONFIRMED'
    STATUS_CHOICES = (
        (PROCESSING, 'Reading the prescription'),
        (READY, 'Tests found'),
        (NEEDS_REVIEW, 'Some tests need checking by our team'),
        (FAILED, 'Could not read (will retry)'),
        (DISABLED, 'Prescription reading not configured'),
        (CONFIRMED, 'Patient confirmed the tests'),
    )
    RUNNABLE = (PROCESSING, FAILED, DISABLED)
    CONFIRMABLE = (READY, NEEDS_REVIEW, CONFIRMED)

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='prescriptions')
    file = models.FileField(upload_to=prescription_upload_to, max_length=255)
    original_name = models.CharField(max_length=255, blank=True)
    content_type = models.CharField(max_length=60)
    file_size = models.PositiveIntegerField()
    file_sha256 = models.CharField(max_length=64, db_index=True)
    consent_given_at = models.DateTimeField(help_text="Patient agreed to send this image to the AI provider")

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PROCESSING, db_index=True)
    is_prescription = models.BooleanField(null=True, blank=True)
    legibility = models.CharField(max_length=10, blank=True)
    prescription_date = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True, help_text="AI note to the patient, e.g. 'page cut off'")

    model_name = models.CharField(max_length=80, blank=True)
    prompt_version = models.CharField(max_length=20, blank=True)
    usage = models.JSONField(default=dict, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'file_sha256'])]

    def __str__(self):
        return f"Prescription {self.pk} · user {self.user_id} · {self.status}"


class PrescriptionItem(models.Model):
    """One test the AI read off the prescription, and what it maps to in our catalogue."""

    MATCH_ALIAS = 'ALIAS'        # an admin taught us this spelling (TestAlias)
    MATCH_EXACT = 'EXACT'        # same test name after normalisation
    MATCH_SHORTHAND = 'SHORTHAND'  # built-in Indian abbreviation table (FBS, CUE, TFT ...)
    MATCH_FUZZY = 'FUZZY'        # near spelling: suggested, never preselected
    MATCH_MANUAL = 'MANUAL'      # set by an admin on this item
    MATCH_NONE = 'NONE'
    MATCH_CHOICES = [(c, c.title()) for c in (MATCH_ALIAS, MATCH_EXACT, MATCH_SHORTHAND, MATCH_FUZZY, MATCH_MANUAL, MATCH_NONE)]

    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name='items')
    position = models.PositiveSmallIntegerField(default=0)
    raw_text = models.CharField(max_length=200)
    name = models.CharField(max_length=200)
    alt_names = models.JSONField(default=list, blank=True)
    kind = models.CharField(max_length=10, default='LAB')
    read_confidence = models.FloatField(default=0)

    match_type = models.CharField(max_length=10, choices=MATCH_CHOICES, default=MATCH_NONE)
    matched_test = models.ForeignKey('diagnostics.DiagnosticTest', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    alternative_ids = models.JSONField(default=list, blank=True, help_text="Other catalogue tests the patient may mean")
    preselected = models.BooleanField(default=False, help_text="Ticked by default on the confirm screen")
    selected_test = models.ForeignKey('diagnostics.DiagnosticTest', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                      help_text="What the patient finally put in the cart")
    reviewed = models.BooleanField(default=False)

    class Meta:
        ordering = ['position', 'id']

    @property
    def needs_review(self):
        return not self.reviewed and (self.matched_test_id is None or not self.preselected)

    def __str__(self):
        return f"{self.raw_text} -> {self.matched_test_id or '?'} ({self.match_type})"


class TestAlias(models.Model):
    """
    A spelling seen on prescriptions -> the catalogue test it means. Created when an admin
    fixes a match with remember=true, or by hand in Django admin.
    """
    alias_key = models.CharField(max_length=200, unique=True, help_text="Normalised spelling (diagnostics.dedupe.normalize)")
    alias_text = models.CharField(max_length=200, help_text="As first seen, for humans")
    test = models.ForeignKey('diagnostics.DiagnosticTest', on_delete=models.CASCADE, related_name='prescription_aliases')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = 'Test aliases'
        ordering = ['alias_text']

    def __str__(self):
        return f"{self.alias_text} -> {self.test_id}"


class PrescriptionMedicine(models.Model):
    """One medicine the AI read off the prescription. Becomes a Medication only when the patient adds it."""

    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name='medicines')
    position = models.PositiveSmallIntegerField(default=0)
    raw_text = models.CharField(max_length=200)
    name = models.CharField(max_length=120)
    generic_name = models.CharField(max_length=120, blank=True)
    form = models.CharField(max_length=12, default='OTHER')
    strength = models.CharField(max_length=40, blank=True)
    dose_morning = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    dose_afternoon = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    dose_night = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    frequency = models.CharField(max_length=12, default='DAILY')
    timing = models.CharField(max_length=16, default='UNKNOWN')
    instructions = models.CharField(max_length=200, blank=True)
    duration_days = models.PositiveSmallIntegerField(null=True, blank=True)
    quantity = models.PositiveSmallIntegerField(null=True, blank=True)
    read_confidence = models.FloatField(default=0)
    added_medication = models.ForeignKey('medications.Medication', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='+', help_text="Set once the patient adds it to their medicines")

    class Meta:
        ordering = ['position', 'id']

    def __str__(self):
        return f"{self.raw_text} -> {self.name}"
