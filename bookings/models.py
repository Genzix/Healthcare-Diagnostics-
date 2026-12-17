import uuid
from decimal import Decimal
from django.db import models
from django.conf import settings
from django.utils import timezone

from . import workflow


def generate_booking_id():
    return f"BK-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"


def generate_group_ref():
    return f"GRP-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"


def generate_receipt_number():
    return f"RCP-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"


def report_upload_path(instance, filename):
    """Unguessable storage name — never reuse the uploader's filename (it often contains the patient's name)."""
    return f"booking_reports/{timezone.now():%Y/%m}/{uuid.uuid4().hex}.pdf"


class Booking(models.Model):
    PATIENT_TYPE_CHOICES = (
        ('SELF', 'Self (Account Holder)'),
        ('FAMILY_MEMBER', 'Family Member'),
    )

    SERVICE_MODE_CHOICES = (
        ('HOME_COLLECTION', 'Home Sample Collection'),
        ('CENTRE_VISIT', 'Diagnostic Centre Visit'),
    )

    BOOKING_STATUS_CHOICES = workflow.STATUS_CHOICES

    PAYMENT_PLAN_CHOICES = (
        ('PREPAID_ADVANCE', 'Online advance (30%) now, balance later'),
        ('PAY_AT_COLLECTION', 'Pay at collection (cash / UPI to collector or at centre)'),
    )

    PAYMENT_STATUS_CHOICES = (
        ('PENDING', 'Payment Pending'),
        ('ADVANCE_PAID', 'Advance 30% Paid'),
        ('FULLY_PAID', 'Fully Paid (100%)'),
        ('REFUNDED', 'Refunded'),
        ('FAILED', 'Payment Failed'),
    )

    # Identifiers
    booking_id = models.CharField(
        max_length=30,
        unique=True,
        default=generate_booking_id,
        db_index=True
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='bookings'
    )
    # Multi-patient order: one checkout, one address, one slot, one visit — but every
    # patient keeps their own booking (own sample label, report and lab workflow).
    # Blank for an ordinary single-patient booking.
    group_ref = models.CharField(max_length=30, blank=True, default='', db_index=True)
    partner = models.ForeignKey(
        'partners.DiagnosticPartner',
        on_delete=models.PROTECT,
        related_name='bookings'
    )

    # Patient Selection
    patient_type = models.CharField(
        max_length=20,
        choices=PATIENT_TYPE_CHOICES,
        default='SELF'
    )
    family_member = models.ForeignKey(
        'accounts.FamilyMember',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bookings'
    )

    # Patient Snapshot (Frozen at time of booking)
    patient_name = models.CharField(max_length=150)
    patient_age = models.PositiveIntegerField(null=True, blank=True)
    patient_gender = models.CharField(max_length=20)
    patient_phone = models.CharField(max_length=17)

    # Service Mode & Details
    service_mode = models.CharField(max_length=20, choices=SERVICE_MODE_CHOICES)

    # Home Collection Address (if HOME_COLLECTION)
    collection_address = models.TextField(blank=True)
    collection_city = models.CharField(max_length=100, blank=True)
    collection_pincode = models.CharField(max_length=10, blank=True)
    collection_landmark = models.CharField(max_length=150, blank=True)
    # Exact pin of the collection address (snapshot) + the saved address it came from.
    collection_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    collection_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    collection_address_ref = models.ForeignKey(
        'accounts.UserAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='bookings',
    )
    collection_contact_name = models.CharField(max_length=150, blank=True)
    collection_contact_phone = models.CharField(max_length=17, blank=True)

    # Diagnostic Centre Visit Snapshot (if CENTRE_VISIT)
    centre_name_snapshot = models.CharField(max_length=200, blank=True)
    centre_address_snapshot = models.TextField(blank=True)

    # Slot & Schedule
    booking_date = models.DateField(db_index=True)
    slot = models.ForeignKey(
        'partners.PartnerSlot',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bookings'
    )
    slot_start_time = models.TimeField()
    slot_end_time = models.TimeField()

    # Pricing & 30% / 70% Breakdown
    subtotal_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    home_collection_fee = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    partner_payout_amount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="What the partner earns for this booking (item payouts + home collection fee). "
                  "Blank when an item had no payout configured. Never shown to patients."
    )
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)  # final displayed booking amount

    advance_amount_due = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Exactly 30% of total booking amount required upfront"
    )
    advance_amount_paid = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    balance_amount_due = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Remaining 70% of total booking amount due after test completion"
    )
    balance_amount_paid = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    # Status Fields
    booking_status = models.CharField(
        max_length=40,
        choices=BOOKING_STATUS_CHOICES,
        default='AWAITING_ADVANCE_PAYMENT',
        db_index=True
    )
    payment_status = models.CharField(
        max_length=30,
        choices=PAYMENT_STATUS_CHOICES,
        default='PENDING',
        db_index=True
    )
    payment_plan = models.CharField(max_length=20, choices=PAYMENT_PLAN_CHOICES, default='PREPAID_ADVANCE', db_index=True)

    # Rejection & Cancellation
    partner_rejection_reason = models.TextField(blank=True)
    cancelled_by = models.CharField(max_length=20, blank=True)  # USER, PARTNER, ADMIN
    cancellation_reason = models.TextField(blank=True)
    cancellation_time = models.DateTimeField(null=True, blank=True)

    # Diagnostic Report (1MinDoc Branding)
    report_file = models.FileField(
        upload_to=report_upload_path,
        null=True,
        blank=True,
        help_text="Uploaded diagnostic lab test report"
    )
    report_uploaded_at = models.DateTimeField(null=True, blank=True)
    report_notes = models.TextField(blank=True, help_text="Clinical summary or lab technician notes")
    report_name = models.CharField(max_length=255, blank=True)
    report_file_size = models.PositiveIntegerField(null=True, blank=True)
    report_file_sha256 = models.CharField(max_length=64, blank=True)

    # Report verification (authorised laboratory personnel)
    report_verified_by_name = models.CharField(max_length=150, blank=True)
    report_verified_by_registration = models.CharField(max_length=60, blank=True, help_text="Pathologist / technologist registration no.")
    report_verified_at = models.DateTimeField(null=True, blank=True)

    # Release & patient access
    report_released_at = models.DateTimeField(null=True, blank=True)
    patient_notified_at = models.DateTimeField(null=True, blank=True)
    report_first_downloaded_at = models.DateTimeField(null=True, blank=True)
    report_last_downloaded_at = models.DateTimeField(null=True, blank=True)
    report_download_count = models.PositiveIntegerField(default=0)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    sample_collected_at = models.DateTimeField(null=True, blank=True)
    sample_received_at = models.DateTimeField(null=True, blank=True)
    status_changed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Booking'
        verbose_name_plural = 'Bookings'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['partner', 'booking_status'], name='booking_partner_status_idx')]

    @property
    def is_report_released(self):
        return self.booking_status in workflow.REPORT_RELEASED

    @property
    def amount_paid(self):
        return (self.advance_amount_paid or Decimal('0.00')) + (self.balance_amount_paid or Decimal('0.00'))

    @property
    def amount_outstanding(self):
        """What the patient still owes — the whole total on a pay-at-collection booking, the 70% on a prepaid one."""
        if self.booking_status in workflow.VOID:
            return Decimal('0.00')
        return max(self.total_amount - self.amount_paid, Decimal('0.00'))

    def __str__(self):
        return f"{self.booking_id} | {self.patient_name} | {self.partner.centre_name} - {self.booking_status}"


class BookingStatusLog(models.Model):
    """Append-only audit trail: one row per status change (who, when, from → to, why)."""
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name='status_logs')
    from_status = models.CharField(max_length=40, blank=True)
    to_status = models.CharField(max_length=40, choices=workflow.STATUS_CHOICES)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    actor_role = models.CharField(max_length=20, blank=True)  # PARTNER / PATIENT / ADMIN / SYSTEM
    notes = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Booking Status Log'
        verbose_name_plural = 'Booking Status Logs'
        ordering = ['created_at', 'id']

    def __str__(self):
        return f"{self.booking_id}: {self.from_status or '∅'} → {self.to_status}"


class BookingItem(models.Model):
    ITEM_TYPE_CHOICES = (
        ('TEST', 'Individual Diagnostic Test'),
        ('PACKAGE', 'Health Package'),
    )

    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name='items'
    )
    item_type = models.CharField(max_length=20, choices=ITEM_TYPE_CHOICES)
    test = models.ForeignKey(
        'diagnostics.DiagnosticTest',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='booking_items'
    )
    package = models.ForeignKey(
        'diagnostics.HealthPackage',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='booking_items'
    )
    item_name = models.CharField(max_length=200)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    # Snapshots at booking time, so later menu price changes never rewrite history.
    item_code = models.CharField(max_length=80, blank=True, default='', help_text="Partner item code at booking time")
    mrp = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    partner_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Partner payout for this item at booking time (internal: never shown to patients)"
    )

    class Meta:
        verbose_name = 'Booking Item'
        verbose_name_plural = 'Booking Items'

    def __str__(self):
        return f"{self.booking.booking_id} - {self.item_name} (₹{self.price})"


class Payment(models.Model):
    PAYMENT_TYPE_CHOICES = (
        ('ADVANCE_30', '30% Advance Payment'),
        ('BALANCE_70', '70% Balance Payment'),
        ('FULL', 'Full Payment (pay at collection)'),
        ('REFUND', 'Refund Payment'),
    )

    PAYMENT_MODE_CHOICES = (
        ('ONLINE', 'Online Gateway'),
        ('CASH', 'Cash'),
        ('UPI', 'UPI'),
        ('CARD', 'Debit/Credit Card'),
        ('WALLET', 'Digital Wallet'),
        ('NET_BANKING', 'Net Banking'),
    )

    STATUS_CHOICES = (
        ('INITIATED', 'Initiated'),
        ('SUCCESS', 'Success'),
        ('FAILED', 'Failed'),
        ('REFUNDED', 'Refunded'),
    )

    payment_id = models.CharField(max_length=50, unique=True, db_index=True)
    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        related_name='payments'
    )
    payment_type = models.CharField(max_length=20, choices=PAYMENT_TYPE_CHOICES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_mode = models.CharField(max_length=20, choices=PAYMENT_MODE_CHOICES, default='ONLINE')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='INITIATED')

    gateway_transaction_id = models.CharField(max_length=100, blank=True)
    receipt_number = models.CharField(max_length=50, unique=True, default=generate_receipt_number)
    offline_payment_reference = models.CharField(max_length=100, blank=True)
    recorded_by_partner = models.BooleanField(
        default=False,
        help_text="Designates if this was recorded by the diagnostic partner as approved offline collection"
    )
    # Online gateway linkage. For a gateway-paid row `gateway_transaction_id` is the
    # Razorpay payment id (pay_…); for a gateway refund it becomes the refund id (rfnd_…).
    gateway = models.CharField(max_length=20, blank=True, default='', db_index=True)
    gateway_order = models.ForeignKey(
        'GatewayOrder', on_delete=models.PROTECT, null=True, blank=True, related_name='payments',
    )
    refund_of = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True, related_name='refunds',
        help_text="For a REFUND row: the original payment being refunded.",
    )
    failure_reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        verbose_name = 'Payment'
        verbose_name_plural = 'Payments'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.payment_id} | {self.payment_type} | ₹{self.amount} - {self.status}"


class GatewayOrder(models.Model):
    """
    One Razorpay order = one checkout attempt for an amount the SERVER computed.
    A household advance is one order covering several bookings (one Payment row each).
    """
    PURPOSE_ADVANCE = 'ADVANCE'
    PURPOSE_BALANCE = 'BALANCE'
    PURPOSE_GROUP_ADVANCE = 'GROUP_ADVANCE'
    PURPOSE_CHOICES = (
        (PURPOSE_ADVANCE, '30% advance (single booking)'),
        (PURPOSE_BALANCE, 'Outstanding balance / full amount'),
        (PURPOSE_GROUP_ADVANCE, '30% advance (household order)'),
    )

    CREATED = 'CREATED'
    PAID = 'PAID'
    REFUND_PENDING = 'REFUND_PENDING'
    REFUNDED = 'REFUNDED'
    REFUND_FAILED = 'REFUND_FAILED'
    STATUS_CHOICES = (
        (CREATED, 'Created · awaiting payment'),
        (PAID, 'Paid · applied to booking'),
        (REFUND_PENDING, 'Paid but could not be applied · refund pending'),
        (REFUNDED, 'Paid but could not be applied · refunded'),
        (REFUND_FAILED, 'Paid but could not be applied · refund FAILED (needs attention)'),
    )

    gateway = models.CharField(max_length=20, default='RAZORPAY')
    order_id = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='gateway_orders')
    purpose = models.CharField(max_length=20, choices=PURPOSE_CHOICES)
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, null=True, blank=True, related_name='gateway_orders')
    group_ref = models.CharField(max_length=30, blank=True, default='', db_index=True)
    booking_ids = models.JSONField(default=list, blank=True, help_text="Bookings (pk) this order pays for, frozen at creation.")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    amount_paise = models.PositiveIntegerField()
    currency = models.CharField(max_length=3, default='INR')
    receipt = models.CharField(max_length=40)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=CREATED, db_index=True)

    gateway_payment_id = models.CharField(max_length=64, blank=True, default='', db_index=True)
    payment_method = models.CharField(max_length=30, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
    attempts = models.PositiveIntegerField(default=0, help_text="Failed checkout attempts reported by the gateway.")
    refund_id = models.CharField(max_length=64, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Gateway Order'
        verbose_name_plural = 'Gateway Orders'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.order_id} | {self.purpose} | ₹{self.amount} - {self.status}"


class PaymentWebhookEvent(models.Model):
    """Every verified gateway webhook, once (Razorpay retries deliveries) — the audit trail for reconciliation."""
    gateway = models.CharField(max_length=20, default='RAZORPAY')
    event_id = models.CharField(max_length=64, unique=True)
    event = models.CharField(max_length=60, db_index=True)
    payload = models.JSONField(default=dict)
    processed_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Payment Webhook Event'
        verbose_name_plural = 'Payment Webhook Events'
        ordering = ['-received_at']

    def __str__(self):
        return f"{self.event_id} {self.event}"


class Notification(models.Model):
    NOTIFICATION_TYPE_CHOICES = (
        ('OTP', 'OTP Verification'),
        ('PAYMENT_RESULT', 'Payment Result'),
        ('PARTNER_CONFIRMATION', 'Partner Confirmation'),
        ('PARTNER_REJECTION', 'Partner Rejection'),
        ('BOOKING_REMINDER', 'Booking Reminder'),
        ('LAB_ANALYSIS', 'Lab Analysis in Progress'),
        ('REPORT_READY', 'Report Ready / Generated'),
        ('TEST_COMPLETED', 'Test Completed'),
        ('BALANCE_PAYMENT_REMINDER', 'Balance Payment Reminder'),
        ('SAMPLE_COLLECTED', 'Sample Collected'),
        ('SAMPLE_RECEIVED', 'Sample Received at Lab'),
        ('REPORT_DOWNLOADED', 'Report Downloaded'),
        ('BOOKING_CANCELLED', 'Booking Cancelled'),
        ('DOCTOR_APPOINTMENT', 'Doctor Appointment'),
        ('AI_INSIGHT', 'AI Report Review'),
        ('DAILY_CHECKIN', 'Daily Check-in'),
        ('MEDICINE_REMINDER', 'Medicine Reminder'),
        ('MEDICINE_REFILL', 'Medicine Refill'),
        ('NEW_BOOKING', 'New Booking (partner)'),
        ('APPOINTMENT_REMINDER', 'Appointment Reminder'),
        ('SUPPORT', 'Support'),
        ('SUPPORT_INQUIRY', 'Support Question (admin)'),
        ('PARTNER_SIGNUP', 'Partner Sign-up (admin)'),
        ('ADMIN_BOOKING', 'New Booking (admin)'),
    )
    AUDIENCE_CHOICES = (
        ('PATIENT', 'Patient app'),
        ('PARTNER', 'Partner portal'),
        ('DOCTOR', 'Doctor portal'),
        ('ADMIN', 'Admin panel'),
    )

    PUSH_STATUS_CHOICES = (
        ('NOT_REQUESTED', 'In-app only'),
        ('PENDING', 'Push pending'),
        ('SENT', 'Push sent'),
        ('SKIPPED', 'Push skipped (no device / backend)'),
        ('FAILED', 'Push failed'),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications'
    )
    booking = models.ForeignKey(
        Booking,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications'
    )
    notification_type = models.CharField(max_length=40, choices=NOTIFICATION_TYPE_CHOICES)
    title = models.CharField(max_length=200)
    message = models.TextField()
    is_read = models.BooleanField(default=False)
    # Which portal the recipient acts in for this notification, and where tapping it goes.
    audience = models.CharField(max_length=10, choices=AUDIENCE_CHOICES, default='PATIENT', db_index=True)
    link = models.CharField(max_length=255, blank=True)
    push_status = models.CharField(max_length=20, choices=PUSH_STATUS_CHOICES, default='NOT_REQUESTED')
    push_error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Notification'
        verbose_name_plural = 'Notifications'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'audience', 'is_read', '-created_at'])]

    def __str__(self):
        return f"[{self.notification_type}] {self.user.phone_number}: {self.title}"

