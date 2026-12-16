from django.db import models
from django.conf import settings


class DiagnosticPartner(models.Model):
    STATUS_CHOICES = (
        ('PENDING', 'Pending Approval'),
        ('ACTIVE', 'Active'),
        ('SUSPENDED', 'Suspended'),
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='partner_profile',
        null=True,
        blank=True,
        help_text="Associated partner user account for dashboard login"
    )
    centre_name = models.CharField(max_length=200, db_index=True)
    license_number = models.CharField(max_length=100, unique=True)
    contact_person = models.CharField(max_length=150)
    contact_phone = models.CharField(max_length=17)
    contact_email = models.EmailField()

    address_line = models.TextField()
    city = models.CharField(max_length=100, db_index=True)
    state = models.CharField(max_length=100)
    pincode = models.CharField(max_length=10, db_index=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    offers_home_collection = models.BooleanField(
        default=True,
        help_text="Designates if this centre offers doorstep sample collection"
    )
    home_collection_fee = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0.00,
        help_text="Flat fee charged for home collection"
    )
    accepts_pay_at_collection = models.BooleanField(
        default=True,
        help_text="Allow patients to book without an online advance and pay cash / UPI to the collector or at the centre"
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING')

    # ── Menu: what this centre sells, and the money split ──
    MENU_FULL = 'FULL'
    MENU_CUSTOM = 'CUSTOM'
    MENU_MODE_CHOICES = (
        (MENU_FULL, 'Whole catalogue (overrides optional)'),
        (MENU_CUSTOM, 'Only selected tests & packages'),
    )
    code = models.CharField(
        max_length=20, unique=True, null=True, blank=True,
        help_text="Short partner code, auto-generated from the centre name and city (e.g. 1MD-HYD)"
    )
    menu_mode = models.CharField(
        max_length=10, choices=MENU_MODE_CHOICES, default=MENU_FULL,
        help_text="FULL: every catalogue item is offered at catalogue prices unless overridden. "
                  "CUSTOM: only the items added to this partner's menu are offered."
    )
    payout_percent = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        help_text="Default partner payout as % of the patient price, used when an item has no "
                  "partner price of its own and the catalogue has no lab-to-lab price"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Diagnostic Partner'
        verbose_name_plural = 'Diagnostic Partners'
        ordering = ['centre_name']

    def __str__(self):
        return f"{self.centre_name} ({self.city}) - {self.status}"

    def save(self, *args, **kwargs):
        # Stray spaces in the stored city made centres invisible to the patient search.
        from .cities import tidy_city
        self.city = tidy_city(self.city)
        if not self.code:
            from .menu import generate_partner_code
            self.code = generate_partner_code(self.centre_name, self.city, exclude_pk=self.pk)
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'code'}
        super().save(*args, **kwargs)

    def is_serviceable(self, pincode):
        """Checks whether the partner services the provided pincode for home collection."""
        if not self.offers_home_collection:
            return False
        return self.service_areas.filter(pincode=str(pincode).strip(), is_active=True).exists()


class PartnerServiceArea(models.Model):
    """
    Pincodes serviced by a diagnostic partner for home sample collection.
    """
    partner = models.ForeignKey(
        DiagnosticPartner,
        on_delete=models.CASCADE,
        related_name='service_areas'
    )
    city = models.CharField(max_length=100)
    pincode = models.CharField(max_length=10, db_index=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Partner Service Area'
        verbose_name_plural = 'Partner Service Areas'
        unique_together = ('partner', 'pincode')

    def __str__(self):
        return f"{self.partner.centre_name} -> {self.pincode} ({self.city})"


def business_tz():
    from zoneinfo import ZoneInfo
    from django.conf import settings
    return ZoneInfo(getattr(settings, 'BUSINESS_TIME_ZONE', 'Asia/Kolkata'))


def business_today():
    from django.utils import timezone
    return timezone.now().astimezone(business_tz()).date()


def slot_start(date, start_time):
    import datetime as _dt
    if isinstance(date, str):
        date = _dt.date.fromisoformat(date)
    return _dt.datetime.combine(date, start_time, tzinfo=business_tz())


def booking_cutoff():
    """Slots starting at or before this instant can no longer be booked."""
    import datetime as _dt
    from django.conf import settings
    from django.utils import timezone
    return timezone.now() + _dt.timedelta(minutes=getattr(settings, 'BOOKING_LEAD_MINUTES', 30))


class PartnerSlot(models.Model):
    SERVICE_MODE_CHOICES = (
        ('ALL', 'All Modes'),
        ('HOME_COLLECTION', 'Home Sample Collection'),
        ('CENTRE_VISIT', 'Diagnostic Centre Visit'),
    )

    partner = models.ForeignKey(
        DiagnosticPartner,
        on_delete=models.CASCADE,
        related_name='slots'
    )
    date = models.DateField(db_index=True)
    start_time = models.TimeField()
    end_time = models.TimeField()
    service_mode = models.CharField(
        max_length=20,
        choices=SERVICE_MODE_CHOICES,
        default='ALL'
    )
    max_capacity = models.PositiveIntegerField(
        default=5,
        help_text="Maximum bookings allowed in this time slot"
    )
    booked_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Partner Time Slot'
        verbose_name_plural = 'Partner Time Slots'
        ordering = ['date', 'start_time']
        indexes = [
            models.Index(fields=['partner', 'date', 'is_active']),
        ]

    def __str__(self):
        return f"{self.partner.centre_name} | {self.date} {self.start_time.strftime('%H:%M')} - {self.end_time.strftime('%H:%M')} ({self.booked_count}/{self.max_capacity})"

    @property
    def starts_at(self):
        """Aware datetime of the slot start, read in the centre's (business) time zone."""
        return slot_start(self.date, self.start_time)

    @property
    def has_started(self):
        """True once the slot is inside the booking lead time (or already over)."""
        return self.starts_at <= booking_cutoff()

    @property
    def is_available(self):
        return self.is_active and (self.booked_count < self.max_capacity) and not self.has_started


class PartnerOfferingBase(models.Model):
    """Shared shape of a partner's test / package offering."""
    code = models.CharField(
        max_length=80, blank=True, default='', db_index=True,
        help_text="Partner-specific item code; generated as <partner code>-<catalogue code> when blank"
    )
    mrp = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Actual price shown struck-through to patients (blank = catalogue MRP)"
    )
    price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Discounted price the patient pays (blank = catalogue price)"
    )
    partner_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="What the partner earns for this item (blank = catalogue lab price / partner payout %)"
    )
    is_available = models.BooleanField(
        default=True,
        help_text="Admin: on the partner's menu. Off = removed from this partner (prices kept)"
    )
    partner_paused = models.BooleanField(
        default=False,
        help_text="Partner has temporarily paused this item (e.g. reagent out of stock)"
    )
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self.code:
            from .menu import offering_code
            self.code = offering_code(self.partner, self.item)
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'code'}
        super().save(*args, **kwargs)


class PartnerTestPricing(PartnerOfferingBase):
    """
    One test on a partner's menu, with this partner's own code and prices.

    Every price is optional: blank means "follow the catalogue", so a catalogue
    price change flows through to every partner that hasn't overridden it.
    """
    partner = models.ForeignKey(
        DiagnosticPartner,
        on_delete=models.CASCADE,
        related_name='test_pricings'
    )
    test = models.ForeignKey(
        'diagnostics.DiagnosticTest',
        on_delete=models.CASCADE,
        related_name='partner_pricings'
    )

    class Meta:
        verbose_name = 'Partner Test Pricing'
        verbose_name_plural = 'Partner Test Pricings'
        unique_together = ('partner', 'test')
        constraints = [
            models.UniqueConstraint(
                fields=['partner', 'code'],
                condition=~models.Q(code=''),
                name='uniq_partner_test_code',
            ),
        ]

    @property
    def item(self):
        return self.test

    def __str__(self):
        return f"{self.partner.centre_name} - {self.test.name}: ₹{self.price if self.price is not None else 'catalogue'}"


class PartnerPackagePricing(PartnerOfferingBase):
    """
    One package on a partner's menu, with this partner's own code and prices.

    Every price is optional: blank means "follow the catalogue", so a catalogue
    price change flows through to every partner that hasn't overridden it.
    """
    partner = models.ForeignKey(
        DiagnosticPartner,
        on_delete=models.CASCADE,
        related_name='package_pricings'
    )
    package = models.ForeignKey(
        'diagnostics.HealthPackage',
        on_delete=models.CASCADE,
        related_name='partner_pricings'
    )

    class Meta:
        verbose_name = 'Partner Package Pricing'
        verbose_name_plural = 'Partner Package Pricings'
        unique_together = ('partner', 'package')
        constraints = [
            models.UniqueConstraint(
                fields=['partner', 'code'],
                condition=~models.Q(code=''),
                name='uniq_partner_package_code',
            ),
        ]

    @property
    def item(self):
        return self.package

    def __str__(self):
        return f"{self.partner.centre_name} - {self.package.name}: ₹{self.price if self.price is not None else 'catalogue'}"
