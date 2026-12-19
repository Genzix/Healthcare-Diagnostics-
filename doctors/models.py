"""
Doctor consultations.

Doctors don't create slots one by one. They keep a weekly schedule
(e.g. Mon-Fri 09:00-13:00, video + clinic) plus time off, and bookable
slots are generated from it on the fly (see scheduling.py). That keeps the
data small, makes schedule changes instant, and means a booked appointment
is the only thing that "uses up" a slot.
"""
import secrets

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.text import slugify


MODE_VIDEO = 'VIDEO'
MODE_CLINIC = 'CLINIC'
MODE_BOTH = 'BOTH'
CONSULT_MODE_CHOICES = (
    (MODE_VIDEO, 'Video consultation'),
    (MODE_CLINIC, 'Clinic visit'),
)
WINDOW_MODE_CHOICES = CONSULT_MODE_CHOICES + ((MODE_BOTH, 'Video & clinic'),)

WEEKDAY_CHOICES = (
    (0, 'Monday'), (1, 'Tuesday'), (2, 'Wednesday'), (3, 'Thursday'),
    (4, 'Friday'), (5, 'Saturday'), (6, 'Sunday'),
)
WEEKDAY_CODES = ('MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')


def _unique_slug(model, base, exclude_pk=None, max_length=120):
    base = (slugify(base) or 'item')[: max_length - 6]
    slug, n = base, 2
    qs = model.objects.all()
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    while qs.filter(slug=slug).exists():
        slug = f"{base}-{n}"
        n += 1
    return slug


class Specialization(models.Model):
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    description = models.TextField(blank=True)
    icon = models.CharField(max_length=50, blank=True, help_text="Icon key used by the website / app (e.g. 'heart')")
    display_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['display_order', 'name']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.name = ' '.join((self.name or '').split())
        if not self.slug:
            self.slug = _unique_slug(Specialization, self.name, exclude_pk=self.pk)
        super().save(*args, **kwargs)


class Doctor(models.Model):
    STATUS_PENDING = 'PENDING'
    STATUS_ACTIVE = 'ACTIVE'
    STATUS_SUSPENDED = 'SUSPENDED'
    STATUS_CHOICES = (
        (STATUS_PENDING, 'Pending (not visible on website)'),
        (STATUS_ACTIVE, 'Active'),
        (STATUS_SUSPENDED, 'Suspended'),
    )
    GENDER_CHOICES = (('MALE', 'Male'), ('FEMALE', 'Female'), ('OTHER', 'Other'))
    SLOT_DURATION_CHOICES = tuple((m, f'{m} minutes') for m in (10, 15, 20, 30, 45, 60))

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='doctor_profile', help_text="Login account for the doctor portal",
    )

    # ── Profile shown on the website ──
    full_name = models.CharField(max_length=150, help_text="Without the 'Dr.' prefix")
    slug = models.SlugField(max_length=170, unique=True, blank=True)
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True)
    photo = models.ImageField(upload_to='doctors/photos/', blank=True, null=True)
    specializations = models.ManyToManyField(Specialization, related_name='doctors', blank=True)
    qualifications = models.CharField(max_length=255, blank=True, help_text="e.g. MBBS, MD (General Medicine)")
    registration_number = models.CharField(
        max_length=60, unique=True, help_text="Medical council registration number",
    )
    experience_years = models.PositiveSmallIntegerField(default=0)
    languages = models.JSONField(default=list, blank=True, help_text='e.g. ["English", "Hindi", "Telugu"]')
    bio = models.TextField(blank=True)

    # ── Contact (internal) ──
    phone = models.CharField(max_length=17, blank=True)
    email = models.EmailField(blank=True)

    # ── Clinic ──
    clinic_name = models.CharField(max_length=200, blank=True)
    clinic_address = models.TextField(blank=True)
    city = models.CharField(max_length=100, blank=True, db_index=True)
    pincode = models.CharField(max_length=10, blank=True)

    # ── Consultation settings ──
    offers_video = models.BooleanField(default=True)
    offers_clinic = models.BooleanField(default=True)
    video_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    clinic_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    slot_duration_minutes = models.PositiveSmallIntegerField(choices=SLOT_DURATION_CHOICES, default=15)
    buffer_minutes = models.PositiveSmallIntegerField(default=0, help_text="Break between two consultations")
    booking_window_days = models.PositiveSmallIntegerField(default=30, help_text="How far ahead patients can book")
    min_notice_minutes = models.PositiveSmallIntegerField(
        default=60, help_text="Slots starting sooner than this can't be booked",
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    is_featured = models.BooleanField(default=False, help_text="Show first on the website")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_featured', 'full_name']

    def __str__(self):
        return f"{self.display_name} ({self.get_status_display()})"

    def save(self, *args, **kwargs):
        self.full_name = ' '.join((self.full_name or '').split())
        if self.full_name.lower().startswith('dr.') or self.full_name.lower().startswith('dr '):
            self.full_name = self.full_name[3:].strip()
        from partners.cities import tidy_city
        self.city = tidy_city(self.city)
        if not self.slug:
            self.slug = _unique_slug(Doctor, f"dr {self.full_name} {self.city}", exclude_pk=self.pk, max_length=170)
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'slug'}
        super().save(*args, **kwargs)

    @property
    def display_name(self):
        return f"Dr. {self.full_name}"

    @property
    def is_bookable(self):
        return self.status == self.STATUS_ACTIVE and (self.offers_video or self.offers_clinic)

    def offered_modes(self):
        return [m for m, on in ((MODE_VIDEO, self.offers_video), (MODE_CLINIC, self.offers_clinic)) if on]

    def fee_for(self, mode):
        return self.video_fee if mode == MODE_VIDEO else self.clinic_fee


class DoctorAvailability(models.Model):
    """One weekly working window, e.g. every Monday 09:00-13:00, video + clinic."""
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name='availability')
    weekday = models.PositiveSmallIntegerField(choices=WEEKDAY_CHOICES)
    start_time = models.TimeField()
    end_time = models.TimeField()
    mode = models.CharField(max_length=10, choices=WINDOW_MODE_CHOICES, default=MODE_BOTH)
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Weekly availability'
        verbose_name_plural = 'Weekly availability'
        ordering = ['weekday', 'start_time']
        indexes = [models.Index(fields=['doctor', 'weekday'])]

    def __str__(self):
        return f"{self.doctor.display_name} {WEEKDAY_CODES[self.weekday]} {self.start_time:%H:%M}-{self.end_time:%H:%M}"

    def modes(self):
        return [MODE_VIDEO, MODE_CLINIC] if self.mode == MODE_BOTH else [self.mode]


class DoctorTimeOff(models.Model):
    """Leave / blocked time. No times = whole days off; with times = that part of each day."""
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name='time_off')
    start_date = models.DateField()
    end_date = models.DateField()
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Time off'
        verbose_name_plural = 'Time off'
        ordering = ['start_date', 'start_time']
        indexes = [models.Index(fields=['doctor', 'start_date', 'end_date'])]

    def __str__(self):
        return f"{self.doctor.display_name} off {self.start_date}..{self.end_date}"

    @property
    def is_full_day(self):
        return self.start_time is None or self.end_time is None


def new_appointment_reference():
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return 'APT-' + ''.join(secrets.choice(alphabet) for _ in range(7))


class DoctorAppointment(models.Model):
    STATUS_BOOKED = 'BOOKED'
    STATUS_COMPLETED = 'COMPLETED'
    STATUS_CANCELLED = 'CANCELLED'
    STATUS_NO_SHOW = 'NO_SHOW'
    STATUS_CHOICES = (
        (STATUS_BOOKED, 'Booked'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_CANCELLED, 'Cancelled'),
        (STATUS_NO_SHOW, 'No-show'),
    )
    PAYMENT_CHOICES = (
        ('UNPAID', 'Pay at consultation'),
        ('PAID', 'Paid'),
        ('REFUNDED', 'Refunded'),
        ('WAIVED', 'Waived'),
    )
    CANCELLED_BY_CHOICES = (('PATIENT', 'Patient'), ('DOCTOR', 'Doctor'), ('ADMIN', 'Admin'))

    reference = models.CharField(max_length=20, unique=True, default=new_appointment_reference, editable=False)
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name='appointments')
    patient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='doctor_appointments')
    family_member = models.ForeignKey(
        'accounts.FamilyMember', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='doctor_appointments', help_text="Blank = the account holder is the patient",
    )
    # Snapshot, so history stays readable if the profile changes later.
    patient_name = models.CharField(max_length=150)
    patient_phone = models.CharField(max_length=17, blank=True)
    patient_gender = models.CharField(max_length=10, blank=True)
    patient_age = models.PositiveSmallIntegerField(null=True, blank=True)

    date = models.DateField(db_index=True)
    start_time = models.TimeField()
    end_time = models.TimeField()
    mode = models.CharField(max_length=10, choices=CONSULT_MODE_CHOICES)
    fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    payment_status = models.CharField(max_length=10, choices=PAYMENT_CHOICES, default='UNPAID')

    reason = models.TextField(blank=True, help_text="Symptoms / reason for visit, from the patient")
    doctor_notes = models.TextField(blank=True, help_text="Private to the doctor and admins")
    meeting_link = models.URLField(blank=True, help_text="Video call link for video consultations")

    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_BOOKED, db_index=True)
    cancelled_by = models.CharField(max_length=10, choices=CANCELLED_BY_CHOICES, blank=True)
    cancellation_reason = models.CharField(max_length=255, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    reschedule_count = models.PositiveSmallIntegerField(default=0)

    # Second opinion: lab reports (and their AI review) the patient shares with this doctor.
    # The doctor can open them from AI_DOCTOR_ACCESS_MINUTES_BEFORE the slot (default 10).
    shared_bookings = models.ManyToManyField('bookings.Booking', blank=True, related_name='shared_with_appointments')
    # The patient's consent to show this doctor their health card, for this appointment only, in the same
    # window as shared reports. Blank = not shared. The card is the account holder's, never a family member's.
    health_card_shared_at = models.DateTimeField(null=True, blank=True)
    reports_prep_notified_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date', 'start_time']
        indexes = [
            models.Index(fields=['doctor', 'date', 'status']),
            models.Index(fields=['patient', 'date']),
        ]
        constraints = [
            # Last line of defence against double booking, even under races.
            models.UniqueConstraint(
                fields=['doctor', 'date', 'start_time'],
                condition=Q(status='BOOKED'),
                name='uniq_doctor_booked_slot',
            ),
        ]

    def __str__(self):
        return f"{self.reference} {self.doctor.display_name} {self.date} {self.start_time:%H:%M} ({self.status})"

    @property
    def starts_at(self):
        from partners.models import slot_start
        return slot_start(self.date, self.start_time)

    @property
    def ends_at(self):
        from partners.models import slot_start
        return slot_start(self.date, self.end_time)
