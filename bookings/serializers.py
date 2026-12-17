from decimal import Decimal

from rest_framework import serializers

from . import workflow as wf
from .models import Booking, BookingItem, BookingStatusLog, Payment, Notification


def _audience(serializer):
    """PATIENT (default, least privilege) | PARTNER | ADMIN — set by the view via context."""
    return (serializer.context or {}).get('audience', wf.PATIENT)


def group_members(obj, context):
    """
    Siblings on a household order, cached per group in the serializer context so a
    list of N bookings costs one query per order, not one per row.
    """
    if not obj.group_ref:
        return []
    cache = context.setdefault('_group_members', {}) if context is not None else {}
    if obj.group_ref not in cache:
        rows = Booking.objects.filter(group_ref=obj.group_ref, user_id=obj.user_id).order_by('pk').values(
            'id', 'booking_id', 'patient_name', 'patient_type', 'booking_status', 'partner_id', 'partner__centre_name',
        )
        cache[obj.group_ref] = [
            {
                **{k: v for k, v in r.items() if k != 'partner__centre_name'},
                'partner_name': r['partner__centre_name'],
                'status_label': wf.LABELS.get(r['booking_status'], r['booking_status']),
            }
            for r in rows
        ]
    members = cache[obj.group_ref]
    if (context or {}).get('audience', wf.PATIENT) == wf.PARTNER:
        # A lab on a split order sees only its own bookings, never the other labs'.
        members = [m for m in members if m['partner_id'] == obj.partner_id]
    return members


def _money(value):
    return str(Decimal(value).quantize(Decimal('0.01')))


def group_summary(bookings, user=None):
    """Order-level view of a household booking: who, where, when, and what is owed now."""
    from .services import pay_at_collection_eligibility
    lead = bookings[0]
    live = [b for b in bookings if b.booking_status not in wf.VOID]
    pending = [b for b in bookings if b.booking_status == wf.AWAITING_ADVANCE_PAYMENT]

    def total(rows, field):
        return sum((getattr(b, field) for b in rows), Decimal('0.00'))

    plans = {b.payment_plan for b in live}
    by_lab = {}
    for b in bookings:
        by_lab.setdefault(b.partner_id, []).append(b)
    multi_lab = len(by_lab) > 1

    pay_later = None
    if pending:
        pay_later = {'available': True, 'reason': ''}
        for rows in by_lab.values():
            mine = [b for b in rows if b.booking_status == wf.AWAITING_ADVANCE_PAYMENT]
            if not mine:
                continue
            ok, reason = pay_at_collection_eligibility(mine[0].partner, total(mine, 'total_amount'), user)
            if not ok:
                pay_later = {'available': False, 'reason': f"{mine[0].partner.centre_name}: {reason}" if multi_lab else reason}
                break
    statuses = {}
    for b in bookings:
        statuses[b.booking_status] = statuses.get(b.booking_status, 0) + 1

    patients = list(dict.fromkeys(
        ('FAMILY_MEMBER', b.family_member_id) if b.patient_type == 'FAMILY_MEMBER' else ('SELF', 0) for b in bookings
    ))
    labs = []
    for rows in by_lab.values():
        first = rows[0]
        mine_live = [b for b in rows if b.booking_status not in wf.VOID]
        labs.append({
            'partner': first.partner_id,
            'partner_name': first.partner.centre_name,
            'partner_address': first.centre_address_snapshot or first.partner.address_line,
            'partner_phone': first.partner.contact_phone,
            'booking_date': first.booking_date,
            'slot_start_time': first.slot_start_time,
            'slot_end_time': first.slot_end_time,
            'booking_ids': [b.booking_id for b in rows],
            'bookings': [b.pk for b in rows],
            'items': [i.item_name for i in first.items.all()],
            'home_collection_fee': _money(total(mine_live, 'home_collection_fee')),
            'total_amount': _money(total(mine_live, 'total_amount')),
            'advance_amount_due': _money(total(mine_live, 'advance_amount_due')),
        })

    return {
        'group_ref': lead.group_ref,
        'patient_count': len(patients),
        'booking_count': len(bookings),
        'active_count': len(live),
        'is_multi_lab': multi_lab,
        'lab_count': len(by_lab),
        'labs': labs,
        'partner': lead.partner_id,
        'partner_name': ' + '.join(lab['partner_name'] for lab in labs) if multi_lab else lead.partner.centre_name,
        'service_mode': lead.service_mode,
        'booking_date': lead.booking_date,
        'slot_start_time': lead.slot_start_time,
        'slot_end_time': lead.slot_end_time,
        'collection_address': lead.collection_address,
        'collection_city': lead.collection_city,
        'collection_pincode': lead.collection_pincode,
        'collection_landmark': lead.collection_landmark,
        'centre_address_snapshot': lead.centre_address_snapshot,
        'subtotal_amount': _money(total(live, 'subtotal_amount')),
        'home_collection_fee': _money(total(live, 'home_collection_fee')),
        'total_amount': _money(total(live, 'total_amount')),
        'advance_amount_due': _money(total(live, 'advance_amount_due')),
        'balance_amount_due': _money(total(live, 'balance_amount_due')),
        'amount_paid': _money(sum((b.amount_paid for b in live), Decimal('0.00'))),
        'amount_outstanding': _money(sum((b.amount_outstanding for b in bookings), Decimal('0.00'))),
        'payment_plan': plans.pop() if len(plans) == 1 else ('MIXED' if plans else ''),
        'status_counts': statuses,
        'payment_options': {
            'can_pay_advance': bool(pending),
            'advance_due_now': _money(total(pending, 'advance_amount_due')),
            'total_due_at_collection': _money(total(pending, 'total_amount')),
            'pay_at_collection': pay_later,
        },
        'created_at': lead.created_at,
    }


class BookingStatusLogSerializer(serializers.ModelSerializer):
    from_label = serializers.SerializerMethodField()
    to_label = serializers.SerializerMethodField()
    status = serializers.CharField(source='to_status', read_only=True)

    class Meta:
        model = BookingStatusLog
        fields = ['id', 'status', 'from_status', 'to_status', 'from_label', 'to_label', 'actor_role', 'notes', 'created_at']

    def get_from_label(self, obj):
        return wf.LABELS.get(obj.from_status, obj.from_status)

    def get_to_label(self, obj):
        return wf.LABELS.get(obj.to_status, obj.to_status)


class BookingItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = BookingItem
        fields = ['id', 'item_type', 'item_name', 'item_code', 'mrp', 'price', 'partner_price', 'test', 'package']

    def to_representation(self, obj):
        data = super().to_representation(obj)
        if _audience(self) == wf.PATIENT:
            data.pop('partner_price', None)  # partner payouts are never shown to patients
        return data


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = [
            'id',
            'payment_id',
            'payment_type',
            'amount',
            'payment_mode',
            'status',
            'gateway_transaction_id',
            'receipt_number',
            'offline_payment_reference',
            'recorded_by_partner',
            'created_at',
        ]


class BookingDetailSerializer(serializers.ModelSerializer):
    items = BookingItemSerializer(many=True, read_only=True)
    payments = PaymentSerializer(many=True, read_only=True)
    partner_name = serializers.CharField(source='partner.centre_name', read_only=True)
    partner_address = serializers.CharField(source='partner.address_line', read_only=True)
    collection_maps_url = serializers.SerializerMethodField()

    def get_collection_maps_url(self, obj):
        lat, lng = getattr(obj, 'collection_latitude', None), getattr(obj, 'collection_longitude', None)
        if lat is None or lng is None:
            return ''
        return f"https://www.google.com/maps/dir/?api=1&destination={lat},{lng}"
    partner_phone = serializers.CharField(source='partner.contact_phone', read_only=True)
    status_label = serializers.SerializerMethodField()
    lab_progress = serializers.SerializerMethodField()
    status_history = serializers.SerializerMethodField()
    next_actions = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    report_download_url = serializers.SerializerMethodField()
    has_report = serializers.SerializerMethodField()
    report_notes = serializers.SerializerMethodField()
    report_verified_by_name = serializers.SerializerMethodField()
    report_access = serializers.SerializerMethodField()
    report_locked = serializers.SerializerMethodField()
    amount_paid = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    amount_outstanding = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    payment_options = serializers.SerializerMethodField()
    group_members = serializers.SerializerMethodField()

    # Never expose the raw /media/ path: reports are fetched through the
    # authenticated download endpoint, which enforces who may see them.
    REPORT_PRIVATE_FIELDS = ('report_file_size', 'report_file_sha256', 'report_verified_by_registration', 'report_uploaded_at', 'report_name')

    class Meta:
        model = Booking
        fields = [
            'id', 'booking_id', 'group_ref', 'group_members', 'user', 'partner', 'partner_name', 'partner_address', 'partner_phone',
            'patient_type', 'family_member', 'patient_name', 'patient_age', 'patient_gender', 'patient_phone',
            'service_mode', 'collection_address', 'collection_city', 'collection_pincode', 'collection_landmark',
            'collection_latitude', 'collection_longitude', 'collection_maps_url', 'collection_address_ref',
            'collection_contact_name', 'collection_contact_phone',
            'centre_name_snapshot', 'centre_address_snapshot',
            'booking_date', 'slot_start_time', 'slot_end_time',
            'subtotal_amount', 'home_collection_fee', 'discount_amount', 'total_amount', 'partner_payout_amount',
            'advance_amount_due', 'advance_amount_paid', 'balance_amount_due', 'balance_amount_paid',
            'booking_status', 'status_label', 'payment_status', 'payment_plan', 'amount_paid', 'amount_outstanding',
            'payment_options', 'lab_progress', 'next_actions', 'can_cancel',
            'partner_rejection_reason', 'cancelled_by', 'cancellation_reason', 'cancellation_time',
            'has_report', 'report_locked', 'report_access', 'report_download_url', 'report_name', 'report_notes',
            'report_uploaded_at', 'report_file_size', 'report_file_sha256',
            'report_verified_by_name', 'report_verified_by_registration', 'report_verified_at',
            'report_released_at', 'patient_notified_at',
            'report_first_downloaded_at', 'report_last_downloaded_at', 'report_download_count',
            'status_history', 'items', 'payments',
            'created_at', 'updated_at', 'confirmed_at', 'sample_collected_at', 'sample_received_at',
            'completed_at', 'status_changed_at',
        ]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        if not self._visible_to_patient(obj):
            for f in self.REPORT_PRIVATE_FIELDS:
                data[f] = None
        if _audience(self) == wf.PATIENT:
            data.pop('partner_payout_amount', None)
        return data

    def _visible_to_patient(self, obj):
        """Results reach the patient only once released AND fully paid; partner/admin always see them."""
        from .services import is_report_visible_to_patient
        return _audience(self) != wf.PATIENT or is_report_visible_to_patient(obj)

    def get_report_access(self, obj):
        """{state: PENDING | PAYMENT_REQUIRED | AVAILABLE, locked, amount_due, message} — drives the report card."""
        from .services import patient_report_state
        return patient_report_state(obj)

    def get_report_locked(self, obj):
        return self.get_report_access(obj)['locked']

    def get_status_label(self, obj):
        return wf.LABELS.get(obj.booking_status, obj.booking_status)

    def get_lab_progress(self, obj):
        return wf.progress(obj.booking_status)

    def get_group_members(self, obj):
        """Everyone on the same household order (incl. this booking) — [] for a single booking."""
        return group_members(obj, self.context)

    def get_payment_options(self, obj):
        """What the patient can do about payment right now — drives the pay buttons."""
        from .services import pay_at_collection_eligibility, payable_statuses
        out = {
            'can_pay_advance': obj.booking_status == wf.AWAITING_ADVANCE_PAYMENT,
            'can_pay_outstanding': obj.payment_status != 'FULLY_PAID' and obj.amount_outstanding > 0
                                   and obj.booking_status in payable_statuses(obj),
            'pay_at_collection': None,
        }
        if obj.booking_status == wf.AWAITING_ADVANCE_PAYMENT:
            user = (self.context or {}).get('user')
            ok, reason = pay_at_collection_eligibility(obj.partner, obj.total_amount, user)
            out['pay_at_collection'] = {'available': ok, 'reason': reason}
        return out

    def get_status_history(self, obj):
        logs = obj.status_logs.all()
        if _audience(self) == wf.PATIENT:
            # Internal QA notes (e.g. a verifier's send-back reason) stay inside the lab.
            # Release notes can carry results, so they wait for payment too.
            hidden = {wf.REPORT_GENERATED, wf.REPORT_UPLOADED, wf.REPORT_VERIFIED}
            if not self._visible_to_patient(obj):
                hidden |= {wf.REPORT_READY}
            return [
                {**row, 'notes': '' if row['to_status'] in hidden else row['notes']}
                for row in BookingStatusLogSerializer(logs, many=True).data
            ]
        return BookingStatusLogSerializer(logs, many=True).data

    def get_next_actions(self, obj):
        aud = _audience(self)
        return wf.next_steps(obj.booking_status, wf.PARTNER) if aud in (wf.PARTNER, wf.ADMIN) else []

    def get_can_cancel(self, obj):
        return obj.booking_status in wf.CANCELLABLE

    def get_has_report(self, obj):
        return bool(obj.report_file) and self._visible_to_patient(obj)

    def get_report_download_url(self, obj):
        if self.get_has_report(obj):
            return f"/api/bookings/{obj.booking_id}/download-report/"
        return None

    def get_report_notes(self, obj):
        return obj.report_notes if self._visible_to_patient(obj) else ''

    def get_report_verified_by_name(self, obj):
        return obj.report_verified_by_name if self._visible_to_patient(obj) else ''


class BookingListSerializer(serializers.ModelSerializer):
    partner_name = serializers.CharField(source='partner.centre_name', read_only=True)
    items_count = serializers.IntegerField(source='items.count', read_only=True)

    class Meta:
        model = Booking
        fields = [
            'id',
            'booking_id',
            'group_ref',
            'patient_name',
            'partner_name',
            'service_mode',
            'booking_date',
            'slot_start_time',
            'slot_end_time',
            'total_amount',
            'advance_amount_paid',
            'balance_amount_due',
            'booking_status',
            'status_label',
            'payment_status',
            'payment_plan',
            'lab_progress',
            'has_report',
            'report_locked',
            'items_count',
            'created_at',
            'updated_at',
        ]

    status_label = serializers.SerializerMethodField()
    lab_progress = serializers.SerializerMethodField()
    has_report = serializers.SerializerMethodField()
    report_locked = serializers.SerializerMethodField()

    def get_status_label(self, obj):
        return wf.LABELS.get(obj.booking_status, obj.booking_status)

    def get_lab_progress(self, obj):
        return wf.progress(obj.booking_status)

    def get_has_report(self, obj):
        from .services import is_report_visible_to_patient
        return is_report_visible_to_patient(obj)

    def get_report_locked(self, obj):
        from .services import patient_report_state
        return patient_report_state(obj)['locked']


class PriceEstimateRequestSerializer(serializers.Serializer):
    partner_id = serializers.IntegerField(required=True)
    service_mode = serializers.ChoiceField(choices=['HOME_COLLECTION', 'CENTRE_VISIT'], required=True)
    test_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    package_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    pincode = serializers.CharField(max_length=10, required=False, allow_blank=True)
    # Household order: price N patients taking the same tests on one visit.
    patient_count = serializers.IntegerField(required=False, default=1, min_value=1)


class BookingCreateSerializer(serializers.Serializer):
    partner_id = serializers.IntegerField(required=True)
    service_mode = serializers.ChoiceField(choices=['HOME_COLLECTION', 'CENTRE_VISIT'], required=True)
    slot_id = serializers.IntegerField(required=True)

    patient_type = serializers.ChoiceField(choices=['SELF', 'FAMILY_MEMBER'], default='SELF')
    family_member_id = serializers.IntegerField(required=False, allow_null=True)

    test_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    package_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)

    # Required if HOME_COLLECTION
    collection_address = serializers.CharField(required=False, allow_blank=True)
    collection_city = serializers.CharField(required=False, allow_blank=True)
    collection_pincode = serializers.CharField(required=False, allow_blank=True)
    collection_landmark = serializers.CharField(required=False, allow_blank=True)
    # Preferred: a saved address id. Overrides the free-text fields above.
    address_id = serializers.IntegerField(required=False, allow_null=True)


class GroupPatientSerializer(serializers.Serializer):
    patient_type = serializers.ChoiceField(choices=['SELF', 'FAMILY_MEMBER'], default='SELF')
    family_member_id = serializers.IntegerField(required=False, allow_null=True)

    def validate(self, attrs):
        if attrs.get('patient_type') == 'FAMILY_MEMBER' and not attrs.get('family_member_id'):
            raise serializers.ValidationError({'family_member_id': 'Required for a family member.'})
        return attrs


class GroupBookingCreateSerializer(BookingCreateSerializer):
    """
    POST /api/bookings/group/ — several patients, the same tests, one address, one slot.
    Same fields as a single booking, plus `patients` (patient_type / family_member_id ignored).
    """
    patients = GroupPatientSerializer(many=True, allow_empty=False)

    def validate_patients(self, value):
        from .services import max_patients_per_order
        limit = max_patients_per_order()
        if len(value) > limit:
            raise serializers.ValidationError(f'One booking can cover at most {limit} patients.')
        return value


class LabPlanRequestSerializer(serializers.Serializer):
    """POST /api/bookings/lab-plan/ — which lab(s) should run this basket, nearest first."""
    service_mode = serializers.ChoiceField(choices=['HOME_COLLECTION', 'CENTRE_VISIT'])
    test_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list, max_length=100)
    package_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list, max_length=50)
    city = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    pincode = serializers.CharField(max_length=10, required=False, allow_blank=True, default='')
    latitude = serializers.FloatField(required=False, allow_null=True, min_value=-90, max_value=90)
    longitude = serializers.FloatField(required=False, allow_null=True, min_value=-180, max_value=180)
    patient_count = serializers.IntegerField(required=False, default=1, min_value=1)
    max_labs = serializers.IntegerField(required=False, allow_null=True, min_value=1)

    def validate(self, attrs):
        if not attrs.get('test_ids') and not attrs.get('package_ids'):
            raise serializers.ValidationError({'test_ids': 'Select at least one test or package.'})
        from .services import max_patients_per_order
        if attrs.get('patient_count', 1) > max_patients_per_order():
            raise serializers.ValidationError({'patient_count': f'One booking can cover at most {max_patients_per_order()} patients.'})
        return attrs


class SplitLegSerializer(serializers.Serializer):
    partner_id = serializers.IntegerField(min_value=1)
    slot_id = serializers.IntegerField(min_value=1)
    test_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list)
    package_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list)

    def validate(self, attrs):
        if not attrs.get('test_ids') and not attrs.get('package_ids'):
            raise serializers.ValidationError('Every lab needs at least one test or package.')
        return attrs


class SplitBookingCreateSerializer(serializers.Serializer):
    """
    POST /api/bookings/split/ — one order run by several labs. Each leg names a lab, its
    slot and the items that lab runs. Patients: `patients: [...]` or patient_type /
    family_member_id. Address fields as for a single booking.
    """
    service_mode = serializers.ChoiceField(choices=['HOME_COLLECTION', 'CENTRE_VISIT'])
    legs = SplitLegSerializer(many=True, allow_empty=False)
    patient_type = serializers.ChoiceField(choices=['SELF', 'FAMILY_MEMBER'], default='SELF')
    family_member_id = serializers.IntegerField(required=False, allow_null=True)
    patients = GroupPatientSerializer(many=True, required=False)
    collection_address = serializers.CharField(required=False, allow_blank=True)
    collection_city = serializers.CharField(required=False, allow_blank=True)
    collection_pincode = serializers.CharField(required=False, allow_blank=True)
    collection_landmark = serializers.CharField(required=False, allow_blank=True)
    address_id = serializers.IntegerField(required=False, allow_null=True)

    def validate_legs(self, value):
        from partners.matching import max_labs_per_order
        if len(value) > max_labs_per_order():
            raise serializers.ValidationError(f'One order can be split across at most {max_labs_per_order()} labs.')
        return value


class AdvancePaymentRequestSerializer(serializers.Serializer):
    payment_mode = serializers.CharField(required=False, default='ONLINE')
    gateway_transaction_id = serializers.CharField(required=False, allow_blank=True)

    def validate_payment_mode(self, value):
        if not value:
            return 'ONLINE'
        mode = str(value).strip().upper()
        mode_mapping = {
            'CREDIT_CARD': 'CARD',
            'DEBIT_CARD': 'CARD',
            'NETBANKING': 'NET_BANKING',
        }
        mode = mode_mapping.get(mode, mode)
        allowed = ['ONLINE', 'UPI', 'CARD', 'WALLET', 'NET_BANKING', 'CASH']
        if mode not in allowed:
            raise serializers.ValidationError(f'"{value}" is not a valid choice. Choose from: {", ".join(allowed)}.')
        return mode


class BalancePaymentRequestSerializer(serializers.Serializer):
    payment_mode = serializers.CharField(required=False, default='ONLINE')
    gateway_transaction_id = serializers.CharField(required=False, allow_blank=True)

    def validate_payment_mode(self, value):
        if not value:
            return 'ONLINE'
        mode = str(value).strip().upper()
        mode_mapping = {
            'CREDIT_CARD': 'CARD',
            'DEBIT_CARD': 'CARD',
            'NETBANKING': 'NET_BANKING',
        }
        mode = mode_mapping.get(mode, mode)
        allowed = ['ONLINE', 'UPI', 'CARD', 'WALLET', 'NET_BANKING', 'CASH']
        if mode not in allowed:
            raise serializers.ValidationError(f'"{value}" is not a valid choice. Choose from: {", ".join(allowed)}.')
        return mode


class PartnerAcceptBookingSerializer(serializers.Serializer):
    pass


class PartnerRejectBookingSerializer(serializers.Serializer):
    rejection_reason = serializers.CharField(required=True, min_length=5)


class PartnerStatusUpdateSerializer(serializers.Serializer):
    """
    POST /api/partner/bookings/<id>/update-status/
      new_status | status          target stage (aliases accepted, e.g. "received at lab")
      notes                        shown in the timeline (required when sending a report back)
      expected_status              optional optimistic-concurrency guard → 409 if stale
      report_file (multipart)      required for REPORT_UPLOADED
      report_notes, report_name    optional, with the upload
      verified_by_name             required for REPORT_VERIFIED
      verified_by_registration     optional registration number of the verifier
    """
    new_status = serializers.CharField(required=False)
    status = serializers.CharField(required=False)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=1000)
    expected_status = serializers.CharField(required=False, allow_blank=True)
    report_file = serializers.FileField(required=False, allow_null=True)
    report_notes = serializers.CharField(required=False, allow_blank=True, max_length=4000)
    report_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    verified_by_name = serializers.CharField(required=False, allow_blank=True, max_length=150)
    verified_by_registration = serializers.CharField(required=False, allow_blank=True, max_length=60)

    def validate(self, attrs):
        raw = attrs.get('new_status') or attrs.get('status')
        if not raw:
            raise serializers.ValidationError({"new_status": "Target status is required (e.g. 'SAMPLE_RECEIVED')."})
        target = wf.normalize(raw)
        known = {wf.TEST_COMPLETED, *wf.STEPS.keys()}
        if target not in known:
            raise serializers.ValidationError({
                "new_status": f"'{raw}' is not a lab workflow status. Choose from: {', '.join(wf.PIPELINE[1:-1])}."
            })
        attrs['new_status'] = target
        if attrs.get('expected_status'):
            attrs['expected_status'] = wf.normalize(attrs['expected_status'])
        return attrs


class PartnerReportUploadSerializer(serializers.Serializer):
    report_file = serializers.FileField(required=False, allow_null=True)
    report_notes = serializers.CharField(required=False, allow_blank=True)
    report_name = serializers.CharField(required=False, allow_blank=True)


class PartnerOfflineBalancePaymentSerializer(serializers.Serializer):
    payment_mode = serializers.CharField(required=False, default='CASH')
    offline_reference = serializers.CharField(required=True, help_text="Cash receipt number or UPI txn reference")

    def validate_payment_mode(self, value):
        if not value:
            return 'CASH'
        mode = str(value).strip().upper()
        mode_mapping = {
            'CREDIT_CARD': 'CARD',
            'DEBIT_CARD': 'CARD',
            'NETBANKING': 'NET_BANKING',
        }
        mode = mode_mapping.get(mode, mode)
        allowed = ['CASH', 'UPI', 'CARD', 'WALLET', 'ONLINE', 'NET_BANKING']
        if mode not in allowed:
            raise serializers.ValidationError(f'"{value}" is not a valid choice. Choose from: {", ".join(allowed)}.')
        return mode


class BookingCancelSerializer(serializers.Serializer):
    cancellation_reason = serializers.CharField(required=True, min_length=5)


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = [
            'id',
            'notification_type',
            'title',
            'message',
            'booking',
            'booking_ref',
            'is_read',
            'push_status',
            'created_at',
            'audience',
            'link',
        ]

    booking_ref = serializers.CharField(source='booking.booking_id', read_only=True, default=None)
    link = serializers.SerializerMethodField()

    def get_link(self, obj):
        from .notifications import link_for
        return obj.link or link_for(obj.notification_type, obj.audience, obj.booking)



class GatewayOrderCreateSerializer(serializers.Serializer):
    """What the patient wants to pay for. The amount is never accepted from the client."""
    PURPOSES = ('ADVANCE', 'BALANCE', 'GROUP_ADVANCE')
    purpose = serializers.CharField()
    booking_id = serializers.CharField(required=False, allow_blank=True)
    group_ref = serializers.CharField(required=False, allow_blank=True)

    def validate_purpose(self, value):
        value = str(value).strip().upper()
        if value not in self.PURPOSES:
            raise serializers.ValidationError(f'Choose from: {", ".join(self.PURPOSES)}.')
        return value

    def validate(self, attrs):
        if attrs['purpose'] == 'GROUP_ADVANCE':
            if not attrs.get('group_ref'):
                raise serializers.ValidationError({'group_ref': 'Required for a household order.'})
        elif not attrs.get('booking_id'):
            raise serializers.ValidationError({'booking_id': 'Required.'})
        return attrs


class GatewayPaymentVerifySerializer(serializers.Serializer):
    razorpay_order_id = serializers.CharField(max_length=64)
    razorpay_payment_id = serializers.CharField(max_length=64)
    razorpay_signature = serializers.CharField(max_length=256)
