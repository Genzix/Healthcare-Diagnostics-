import re

from rest_framework import serializers

from .models import (
    WEEKDAY_CHOICES,
    WEEKDAY_CODES,
    Doctor,
    DoctorAppointment,
    DoctorAvailability,
    DoctorTimeOff,
    Specialization,
)
from .scheduling import day_part

PHONE_RE = re.compile(r'^\+?\d{10,15}$')


def _photo_url(obj, request):
    if not obj.photo:
        return None
    url = obj.photo.url
    return request.build_absolute_uri(url) if request else url


def _fmt(t):
    return t.strftime('%H:%M') if t else None


def _label(t):
    return t.strftime('%I:%M %p').lstrip('0') if t else None


# ── Specializations ───────────────────────────────────────────────────

class SpecializationSerializer(serializers.ModelSerializer):
    doctor_count = serializers.IntegerField(read_only=True, required=False)

    class Meta:
        model = Specialization
        fields = ['id', 'name', 'slug', 'description', 'icon', 'display_order', 'is_active', 'doctor_count']
        read_only_fields = ['id', 'slug', 'doctor_count']

    def validate_name(self, value):
        value = ' '.join((value or '').split())
        if not value:
            raise serializers.ValidationError("Name is required.")
        qs = Specialization.objects.filter(name__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A specialization with this name already exists.")
        return value


class SpecializationMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Specialization
        fields = ['id', 'name', 'slug', 'icon']


# ── Doctor profile ────────────────────────────────────────────────────

class DoctorCardSerializer(serializers.ModelSerializer):
    """Doctor as shown in website listings."""
    name = serializers.CharField(source='display_name', read_only=True)
    photo_url = serializers.SerializerMethodField()
    specializations = SpecializationMiniSerializer(many=True, read_only=True)
    consultation = serializers.SerializerMethodField()
    next_available = serializers.SerializerMethodField()

    class Meta:
        model = Doctor
        fields = [
            'id', 'slug', 'name', 'full_name', 'gender', 'photo_url', 'specializations',
            'qualifications', 'experience_years', 'languages', 'city', 'clinic_name',
            'consultation', 'is_featured', 'next_available',
        ]

    def get_photo_url(self, obj):
        return _photo_url(obj, self.context.get('request'))

    def get_consultation(self, obj):
        return {
            'video': {'available': obj.offers_video, 'fee': float(obj.video_fee)},
            'clinic': {'available': obj.offers_clinic, 'fee': float(obj.clinic_fee)},
            'duration_minutes': obj.slot_duration_minutes,
        }

    def get_next_available(self, obj):
        nxt = self.context.get('next_available', {}).get(obj.pk)
        if not nxt:
            return None
        day, slot = nxt
        return {'date': day.isoformat(), 'start_time': _fmt(slot['start_time']),
                'label': _label(slot['start_time']), 'modes': slot['modes']}


class DoctorDetailSerializer(DoctorCardSerializer):
    weekly_schedule = serializers.SerializerMethodField()

    class Meta(DoctorCardSerializer.Meta):
        fields = DoctorCardSerializer.Meta.fields + [
            'bio', 'clinic_address', 'pincode', 'registration_number', 'weekly_schedule',
        ]

    def get_weekly_schedule(self, obj):
        return schedule_by_day(obj.availability.filter(is_active=True))


class DoctorSelfSerializer(serializers.ModelSerializer):
    """What a doctor can see and edit about themselves in the portal."""
    name = serializers.CharField(source='display_name', read_only=True)
    photo_url = serializers.SerializerMethodField()
    specializations = SpecializationMiniSerializer(many=True, read_only=True)

    class Meta:
        model = Doctor
        fields = [
            'id', 'slug', 'name', 'full_name', 'gender', 'photo', 'photo_url', 'specializations',
            'qualifications', 'registration_number', 'experience_years', 'languages', 'bio',
            'phone', 'email', 'clinic_name', 'clinic_address', 'city', 'pincode',
            'offers_video', 'offers_clinic', 'video_fee', 'clinic_fee',
            'slot_duration_minutes', 'buffer_minutes', 'booking_window_days', 'min_notice_minutes',
            'status', 'is_featured',
        ]
        # Identity, listing and status stay with the admin.
        read_only_fields = [
            'id', 'slug', 'name', 'full_name', 'registration_number', 'specializations',
            'phone', 'email', 'status', 'is_featured',
        ]
        extra_kwargs = {'photo': {'write_only': True, 'required': False}}

    def get_photo_url(self, obj):
        return _photo_url(obj, self.context.get('request'))

    def validate_languages(self, value):
        return _clean_languages(value)

    def validate(self, attrs):
        return _validate_consult_settings(self.instance, attrs)


class DoctorAdminSerializer(DoctorSelfSerializer):
    """Full control for the admin portal."""
    specialization_ids = serializers.PrimaryKeyRelatedField(
        source='specializations', many=True, queryset=Specialization.objects.all(),
        required=False, write_only=True,
    )
    login = serializers.SerializerMethodField()
    stats = serializers.SerializerMethodField()

    class Meta(DoctorSelfSerializer.Meta):
        fields = DoctorSelfSerializer.Meta.fields + ['specialization_ids', 'login', 'stats', 'created_at', 'updated_at']
        read_only_fields = ['id', 'slug', 'name', 'specializations', 'login', 'stats', 'created_at', 'updated_at']

    def get_login(self, obj):
        u = obj.user
        if not u:
            return None
        return {'user_id': u.id, 'phone_number': u.phone_number, 'email': u.email, 'is_active': u.is_active,
                'last_login': u.last_login}

    def get_stats(self, obj):
        return self.context.get('stats', {}).get(obj.pk)

    def validate_full_name(self, value):
        value = ' '.join((value or '').split())
        if len(value) < 2:
            raise serializers.ValidationError("Enter the doctor's full name.")
        return value

    def validate_registration_number(self, value):
        value = (value or '').strip().upper()
        if not value:
            raise serializers.ValidationError("Registration number is required.")
        qs = Doctor.objects.filter(registration_number__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("Another doctor already has this registration number.")
        return value

    def validate_phone(self, value):
        value = re.sub(r'[\s\-()]', '', value or '')
        if value and not PHONE_RE.match(value):
            raise serializers.ValidationError("Enter a valid mobile number.")
        if value:
            tail = value[-10:]
            qs = Doctor.objects.filter(phone__endswith=tail)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError("Another doctor already uses this mobile number.")
            if self.instance:
                from .services import login_phone_conflict
                reason = login_phone_conflict(self.instance, value)
                if reason:
                    raise serializers.ValidationError(reason)
        return value


def _clean_languages(value):
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, (list, tuple)):
        raise serializers.ValidationError("Send a list of languages.")
    seen, out = set(), []
    for v in value:
        v = ' '.join(str(v).split()).title()
        if v and v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out[:15]


def _validate_consult_settings(inst, attrs):
    def get(f, default=None):
        return attrs[f] if f in attrs else getattr(inst, f, default) if inst else default
    if not get('offers_video', True) and not get('offers_clinic', True):
        raise serializers.ValidationError("Offer at least one consultation type (video or clinic).")
    for f in ('video_fee', 'clinic_fee'):
        if f in attrs and attrs[f] is not None and attrs[f] < 0:
            raise serializers.ValidationError({f: "Fee can't be negative."})
    if 'buffer_minutes' in attrs and attrs['buffer_minutes'] > 60:
        raise serializers.ValidationError({'buffer_minutes': "Keep the break at 60 minutes or less."})
    if 'booking_window_days' in attrs and not (1 <= attrs['booking_window_days'] <= 180):
        raise serializers.ValidationError({'booking_window_days': "Between 1 and 180 days."})
    if 'min_notice_minutes' in attrs and attrs['min_notice_minutes'] > 7 * 24 * 60:
        raise serializers.ValidationError({'min_notice_minutes': "At most 7 days."})
    return attrs


# ── Schedule ──────────────────────────────────────────────────────────

WEEKDAY_LOOKUP = {**{c: i for i, c in enumerate(WEEKDAY_CODES)},
                  **{n.upper(): i for i, n in WEEKDAY_CHOICES}}


class WeekdayField(serializers.Field):
    """Accepts 0-6 (Mon=0), 'MON', or 'Monday'."""
    def to_internal_value(self, data):
        if isinstance(data, int) or (isinstance(data, str) and data.isdigit()):
            n = int(data)
            if 0 <= n <= 6:
                return n
        elif isinstance(data, str) and data.strip().upper() in WEEKDAY_LOOKUP:
            return WEEKDAY_LOOKUP[data.strip().upper()]
        raise serializers.ValidationError("Use 0-6 (Monday=0) or MON..SUN.")

    def to_representation(self, value):
        return value


class AvailabilityWindowSerializer(serializers.Serializer):
    weekday = WeekdayField()
    start_time = serializers.TimeField()
    end_time = serializers.TimeField()
    mode = serializers.ChoiceField(choices=['VIDEO', 'CLINIC', 'BOTH'], required=False, default='BOTH')

    def validate(self, attrs):
        if attrs['end_time'] <= attrs['start_time']:
            raise serializers.ValidationError("End time must be after start time.")
        return attrs


def schedule_by_day(windows):
    """[window] -> [{weekday, code, name, windows: [...]}, ...] for all 7 days (easy to render)."""
    days = [{'weekday': i, 'code': WEEKDAY_CODES[i], 'name': WEEKDAY_CHOICES[i][1], 'windows': []} for i in range(7)]
    for w in windows:
        days[w.weekday]['windows'].append({
            'id': w.id, 'start_time': _fmt(w.start_time), 'end_time': _fmt(w.end_time), 'mode': w.mode,
        })
    return days


class TimeOffSerializer(serializers.ModelSerializer):
    is_full_day = serializers.BooleanField(read_only=True)

    class Meta:
        model = DoctorTimeOff
        fields = ['id', 'start_date', 'end_date', 'start_time', 'end_time', 'is_full_day', 'reason', 'created_at']
        read_only_fields = ['id', 'is_full_day', 'created_at']
        extra_kwargs = {'end_date': {'required': False}}

    def validate(self, attrs):
        from partners.models import business_today
        s, e = attrs['start_date'], attrs.get('end_date') or attrs['start_date']
        attrs['end_date'] = e
        if e < s:
            raise serializers.ValidationError("End date must be on or after the start date.")
        if s < business_today():
            raise serializers.ValidationError("Time off can't start in the past.")
        if (e - s).days > 365:
            raise serializers.ValidationError("Time off can be at most one year at a time.")
        st, et = attrs.get('start_time'), attrs.get('end_time')
        if bool(st) != bool(et):
            raise serializers.ValidationError("Give both start and end time, or neither for whole days.")
        if st and et <= st:
            raise serializers.ValidationError("End time must be after start time.")
        return attrs


# ── Slots ─────────────────────────────────────────────────────────────

def slot_payload(slot, include_appointment=False):
    out = {
        'start_time': _fmt(slot['start_time']),
        'end_time': _fmt(slot['end_time']),
        'label': _label(slot['start_time']),
        'day_part': day_part(slot['start_time']),
        'modes': slot['modes'],
    }
    if include_appointment:
        out['status'] = slot['status']
        if slot['reason']:
            out['reason'] = slot['reason']
        a = slot['appointment']
        out['appointment'] = (
            {'id': a.id, 'reference': a.reference, 'patient_name': a.patient_name, 'mode': a.mode}
            if a is not None else None
        )
    return out


# ── Appointments ──────────────────────────────────────────────────────

class BookAppointmentSerializer(serializers.Serializer):
    doctor_id = serializers.IntegerField()
    date = serializers.DateField()
    start_time = serializers.TimeField()
    mode = serializers.ChoiceField(choices=['VIDEO', 'CLINIC'])
    family_member_id = serializers.IntegerField(required=False, allow_null=True)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    # Lab reports (booking pks) to share for a second opinion.
    share_health_card = serializers.BooleanField(required=False, default=False)
    booking_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list, max_length=10)


class RescheduleSerializer(serializers.Serializer):
    date = serializers.DateField()
    start_time = serializers.TimeField()
    mode = serializers.ChoiceField(choices=['VIDEO', 'CLINIC'], required=False)


class AppointmentSerializer(serializers.ModelSerializer):
    """Patient's view of an appointment."""
    doctor = serializers.SerializerMethodField()
    start_label = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    can_reschedule = serializers.SerializerMethodField()
    meeting_link = serializers.SerializerMethodField()

    class Meta:
        model = DoctorAppointment
        fields = [
            'id', 'reference', 'doctor', 'patient_name', 'family_member', 'date', 'start_time', 'end_time',
            'start_label', 'mode', 'fee', 'payment_status', 'reason', 'status', 'meeting_link',
            'cancelled_by', 'cancellation_reason', 'reschedule_count', 'can_cancel', 'can_reschedule', 'created_at',
            'shared_reports', 'health_card_shared', 'can_share_health_card',
        ]

    shared_reports = serializers.SerializerMethodField()
    health_card_shared = serializers.SerializerMethodField()
    can_share_health_card = serializers.SerializerMethodField()

    def get_health_card_shared(self, obj):
        return obj.health_card_shared_at is not None

    def get_can_share_health_card(self, obj):
        from .services import can_share_health_card
        return can_share_health_card(obj)

    def get_shared_reports(self, obj):
        return [{'id': b.pk, 'booking_id': b.booking_id, 'items': [i.item_name for i in b.items.all()]}
                for b in obj.shared_bookings.all()]

    def get_doctor(self, obj):
        d = obj.doctor
        return {
            'id': d.id, 'slug': d.slug, 'name': d.display_name,
            'photo_url': _photo_url(d, self.context.get('request')),
            'specializations': [s.name for s in d.specializations.all()],
            'clinic_name': d.clinic_name, 'clinic_address': d.clinic_address, 'city': d.city,
        }

    def get_start_label(self, obj):
        return _label(obj.start_time)

    def _changeable(self, obj):
        from .services import patient_can_change
        return patient_can_change(obj)[0]

    def get_can_cancel(self, obj):
        return self._changeable(obj)

    def get_can_reschedule(self, obj):
        from .services import PATIENT_MAX_RESCHEDULES
        return self._changeable(obj) and obj.reschedule_count < PATIENT_MAX_RESCHEDULES

    def get_meeting_link(self, obj):
        return obj.meeting_link if obj.mode == 'VIDEO' and obj.status == 'BOOKED' else None


class DoctorAppointmentSerializer(serializers.ModelSerializer):
    """Doctor / admin view: patient details and private notes."""
    start_label = serializers.SerializerMethodField()
    doctor_name = serializers.CharField(source='doctor.display_name', read_only=True)
    patient_account_phone = serializers.CharField(source='patient.phone_number', read_only=True)

    class Meta:
        model = DoctorAppointment
        fields = [
            'id', 'reference', 'doctor', 'doctor_name', 'patient', 'patient_account_phone', 'family_member',
            'patient_name', 'patient_phone', 'patient_gender', 'patient_age',
            'date', 'start_time', 'end_time', 'start_label', 'mode', 'fee', 'payment_status',
            'reason', 'doctor_notes', 'meeting_link', 'status', 'cancelled_by', 'cancellation_reason',
            'cancelled_at', 'completed_at', 'reschedule_count', 'created_at', 'updated_at', 'shared_report_count',
        ]
        read_only_fields = [f for f in fields if f not in ('doctor_notes', 'meeting_link', 'payment_status')]

    shared_report_count = serializers.SerializerMethodField()

    def get_shared_report_count(self, obj):
        return obj.shared_bookings.count()

    def get_start_label(self, obj):
        return _label(obj.start_time)
