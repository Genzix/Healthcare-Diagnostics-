import re
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from django.contrib.auth import get_user_model
from .models import PhoneOTP, FamilyMember, UserAddress, phone_validator
from .services import normalize_phone_number
from .names import name_error, tidy_name

User = get_user_model()

# The only role a person can give themselves at sign-up.
SELF_SERVICE_ROLES = (('PATIENT', 'Patient'),)


class PersonNameMixin:
    """
    Validates first_name + last_name together as one full name (min 3 letters, letters
    only) whenever either is being written, so a partial update can't sneak past.
    Errors are reported on first_name, which the clients map to their name field.
    """

    def _check_full_name(self, attrs, instance=None):
        if 'first_name' not in attrs and 'last_name' not in attrs:
            return attrs
        first = tidy_name(attrs.get('first_name', getattr(instance, 'first_name', '')))
        last = tidy_name(attrs.get('last_name', getattr(instance, 'last_name', '')))
        if not first and not last and instance is None:
            return attrs  # optional at this endpoint and not provided
        error = name_error(f'{first} {last}')
        if error:
            raise serializers.ValidationError({'first_name': [error]}, code='invalid_name')
        if 'first_name' in attrs:
            attrs['first_name'] = first
        if 'last_name' in attrs:
            attrs['last_name'] = last
        return attrs


class SendOTPRequestSerializer(PersonNameMixin, serializers.Serializer):
    """
    Serializer for initiating registration OTP request.
    """
    phone_number = serializers.CharField(
        max_length=17,
        help_text="Phone number with optional '+' and country code (e.g., +919876543210 or 9876543210)."
    )
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_null=True, allow_blank=True)
    # Self-registration only ever creates patients. Doctor, lab-staff and admin
    # accounts are provisioned by an admin; never trust a role from the client.
    role = serializers.ChoiceField(
        choices=SELF_SERVICE_ROLES,
        default='PATIENT',
        required=False
    )

    def validate_phone_number(self, value):
        cleaned = normalize_phone_number(value)
        if not re.match(r'^\+?[0-9]{7,15}$', cleaned):
            raise serializers.ValidationError(
                "Invalid phone number format. Provide 7-15 digits with optional '+' country code."
            )
        
        # Check if already registered and verified
        if User.objects.filter(phone_number=cleaned, is_phone_verified=True).exists():
            raise serializers.ValidationError(
                "An account with this phone number already exists. Please log in."
            )
        return cleaned

    def validate(self, attrs):
        return self._check_full_name(attrs)


class VerifyOTPRequestSerializer(PersonNameMixin, serializers.Serializer):
    """
    Serializer for verifying OTP and creating the user account.
    """
    phone_number = serializers.CharField(max_length=17)
    otp = serializers.CharField(min_length=4, max_length=6, trim_whitespace=True)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_null=True, allow_blank=True)
    password = serializers.CharField(max_length=128, required=False, write_only=True)
    # Self-registration only ever creates patients. Doctor, lab-staff and admin
    # accounts are provisioned by an admin; never trust a role from the client.
    role = serializers.ChoiceField(
        choices=SELF_SERVICE_ROLES,
        default='PATIENT',
        required=False
    )

    def validate_phone_number(self, value):
        cleaned = normalize_phone_number(value)
        if not re.match(r'^\+?[0-9]{7,15}$', cleaned):
            raise serializers.ValidationError("Invalid phone number format.")
        return cleaned

    def validate_otp(self, value):
        code = str(value).strip()
        if not code.isdigit():
            raise serializers.ValidationError("OTP code must consist of digits only.")
        return code

    def validate(self, attrs):
        return self._check_full_name(attrs)


class ResendOTPRequestSerializer(serializers.Serializer):
    """
    Serializer for resending registration OTP.
    """
    phone_number = serializers.CharField(max_length=17)

    def validate_phone_number(self, value):
        cleaned = normalize_phone_number(value)
        if not re.match(r'^\+?[0-9]{7,15}$', cleaned):
            raise serializers.ValidationError("Invalid phone number format.")
        return cleaned


class UserSerializer(serializers.ModelSerializer):
    """
    Serializer for displaying user account information and basic profile.
    Supports all elements of the 1MinDoc Profile UI:
    - Avatar initial & Demographics
    - Personal Information (Mobile, DOB formatted, Member since)
    - Saved Address
    - Loyalty points calculation & reward banner
    """
    full_name = serializers.CharField(source='get_full_name', read_only=True)
    name = serializers.CharField(source='get_full_name', read_only=True)
    mobile = serializers.CharField(source='phone_number', read_only=True)
    registered = serializers.DateTimeField(source='date_joined', read_only=True)
    age = serializers.IntegerField(source='get_age', read_only=True)
    is_minor = serializers.BooleanField(read_only=True)
    guardian_required = serializers.BooleanField(source='is_minor', read_only=True)

    avatar_initial = serializers.SerializerMethodField()
    gender_display = serializers.SerializerMethodField()
    # True when a doctor profile is linked to this account. The same person can be
    # a patient and a doctor; the client uses this to offer the doctor portal.
    is_doctor = serializers.SerializerMethodField()
    date_of_birth_display = serializers.SerializerMethodField()
    member_since = serializers.SerializerMethodField()
    saved_address = serializers.SerializerMethodField()
    loyalty_points = serializers.SerializerMethodField()
    loyalty_info = serializers.SerializerMethodField()

    def get_is_doctor(self, obj):
        from doctors.models import Doctor
        return Doctor.objects.filter(user_id=obj.pk).exists()

    def get_avatar_initial(self, obj):
        name = obj.get_full_name() or obj.first_name or obj.email or obj.phone_number or 'H'
        return (name[0] if name else 'H').upper()

    def get_gender_display(self, obj):
        return obj.gender.capitalize() if obj.gender else 'Not Specified'

    def get_date_of_birth_display(self, obj):
        if not obj.date_of_birth:
            return None
        dob = obj.date_of_birth
        if isinstance(dob, str):
            from datetime import date
            dob = date.fromisoformat(dob)
        return f"{dob.day} {dob.strftime('%b')} {dob.year}"

    def get_member_since(self, obj):
        if not obj.date_joined:
            return None
        dj = obj.date_joined
        return f"{dj.day} {dj.strftime('%b')} {dj.year}"

    def get_saved_address(self, obj):
        parts = [p.strip() for p in [obj.address, obj.city, obj.pincode] if p and p.strip()]
        return ", ".join(parts) if parts else "No saved address"

    def get_loyalty_points(self, obj):
        try:
            from bookings.models import Booking
            completed = Booking.objects.filter(user=obj, booking_status='COMPLETED')
            total_spent = sum([float(b.total_amount) for b in completed])
            return int(total_spent // 10)
        except Exception:
            return 0

    def get_loyalty_info(self, obj):
        pts = self.get_loyalty_points(obj)
        return {
            "points": pts,
            "display": f"{pts} pts",
            "rate": "Earn 1 point per ₹10 spent",
            "banner": "Book tests to start earning reward points!" if pts == 0 else f"You have {pts} reward points available for instant booking discounts!"
        }

    class Meta:
        model = User
        fields = [
            'id',
            'phone_number',
            'mobile',
            'first_name',
            'last_name',
            'full_name',
            'name',
            'avatar_initial',
            'email',
            'date_of_birth',
            'date_of_birth_display',
            'age',
            'gender',
            'gender_display',
            'city',
            'address',
            'pincode',
            'saved_address',
            'is_minor',
            'guardian_required',
            'guardian_name',
            'guardian_relationship',
            'guardian_phone',
            'guardian_consent_at',
            'role',
            'is_doctor',
            'is_staff',
            'is_superuser',
            'is_phone_verified',
            'date_joined',
            'registered',
            'member_since',
            'loyalty_points',
            'loyalty_info',
        ]
        read_only_fields = [
            'id', 'phone_number', 'role', 'is_doctor', 'is_staff', 'is_superuser',
            'is_phone_verified', 'date_joined', 'registered', 'member_since',
            'loyalty_points', 'loyalty_info'
        ]


class UserProfileUpdateSerializer(PersonNameMixin, serializers.ModelSerializer):
    """
    Serializer for editing user profile (Full name, DOB, gender, email, city, address).

    Minor patients (under ``User.ADULT_AGE`` by the date of birth in effect after
    this update) must have a parent / guardian on file: name, relationship, a valid
    mobile and an explicit consent (``guardian_consent: true`` once; stored as
    ``guardian_consent_at``). The check runs on every update, so a partial PATCH
    can't leave a minor without a guardian, and changing the DOB to under 18
    without guardian details is rejected.
    """
    guardian_consent = serializers.BooleanField(write_only=True, required=False)
    # Declared so the friendly normaliser below runs before any format check ('98765 43210' is fine).
    guardian_phone = serializers.CharField(required=False, allow_blank=True, max_length=20)

    class Meta:
        model = User
        fields = [
            'first_name',
            'last_name',
            'date_of_birth',
            'gender',
            'email',
            'city',
            'address',
            'pincode',
            'guardian_name',
            'guardian_relationship',
            'guardian_phone',
            'guardian_consent',
        ]

    def validate_date_of_birth(self, value):
        if value and value > timezone.localdate():
            raise serializers.ValidationError('Date of birth cannot be in the future.')
        return value

    def validate_guardian_name(self, value):
        name = tidy_name(value)
        if name:
            error = name_error(name)
            if error:
                raise serializers.ValidationError(error)
        return name

    def validate_guardian_phone(self, value):
        from .family_phone import canonical_phone, is_valid_phone
        phone = canonical_phone(value)
        if phone and not is_valid_phone(phone):
            raise serializers.ValidationError('Enter a valid 10-digit mobile number.')
        return phone

    def validate(self, attrs):
        inst = self.instance
        attrs = self._check_full_name(attrs, inst)
        consent = attrs.pop('guardian_consent', None)
        dob = attrs.get('date_of_birth', getattr(inst, 'date_of_birth', None))
        if not User(date_of_birth=dob).is_minor:
            return attrs

        def current(f):
            return attrs[f] if f in attrs else (getattr(inst, f, '') or '')

        errors = {}
        if len(current('guardian_name')) < 2:
            errors['guardian_name'] = ['Parent or guardian name is required for patients under 18.']
        if not current('guardian_relationship'):
            errors['guardian_relationship'] = ['Select how the guardian is related to the patient.']
        if not current('guardian_phone'):
            errors['guardian_phone'] = ['Parent or guardian mobile number is required for patients under 18.']
        if not (consent is True or (consent is None and getattr(inst, 'guardian_consent_at', None))):
            errors['guardian_consent'] = ['A parent or guardian must give consent for patients under 18.']
        if errors:
            raise serializers.ValidationError(errors, code='guardian_required')
        if consent is True and not getattr(inst, 'guardian_consent_at', None):
            attrs['guardian_consent_at'] = timezone.now()
        return attrs


class FamilyMemberSerializer(serializers.ModelSerializer):
    """
    Serializer for adding, editing, and viewing family member profiles.

    Phone rules (see accounts/family_phone.py):
    - Required for adults; optional for children / members under 18.
    - Any new or changed number must carry a ``phone_verification_token``
      obtained from POST /api/family-members/phone/verify-otp/.
    - Accepts ``phone_number`` (preferred) or legacy ``contact_number`` on input.
    """
    age = serializers.IntegerField(source='get_age', read_only=True)
    mobile = serializers.CharField(source='contact_number', read_only=True)
    phone_number = serializers.CharField(
        source='contact_number', required=False, allow_blank=True, allow_null=True, max_length=20,
    )
    contact_number = serializers.CharField(read_only=True)
    phone_verification_token = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)
    phone_required = serializers.SerializerMethodField()
    primary_account = serializers.CharField(source='user.phone_number', read_only=True)
    account_status = serializers.SerializerMethodField()
    added = serializers.DateTimeField(source='created_at', read_only=True)

    def get_account_status(self, obj):
        return "Active" if getattr(obj.user, 'is_active', True) else "Inactive"

    def get_phone_required(self, obj):
        from .family_phone import phone_required_for
        return phone_required_for(obj.relationship, obj.date_of_birth)

    def validate_name(self, value):
        name = tidy_name(value)
        error = name_error(name)
        if error:
            raise serializers.ValidationError(error)
        return name

    def to_internal_value(self, data):
        # `phone_number` wins over the legacy `contact_number` alias when both are sent.
        if 'phone_number' not in data and 'contact_number' in data:
            data = data.copy()
            data['phone_number'] = data.get('contact_number')
        return super().to_internal_value(data)

    def validate(self, attrs):
        from .family_phone import (
            FamilyPhoneError, canonical_phone, check_verification_token,
            phone_required_for, same_phone, validate_phone_for_owner,
        )
        request = self.context.get('request')
        owner = getattr(request, 'user', None)
        if owner is None or not owner.is_authenticated:
            raise serializers.ValidationError('Authentication required.')

        inst = self.instance
        token = attrs.pop('phone_verification_token', None)
        relationship = attrs.get('relationship', getattr(inst, 'relationship', None))
        dob = attrs.get('date_of_birth', getattr(inst, 'date_of_birth', None))
        required = phone_required_for(relationship, dob)

        phone_sent = 'contact_number' in attrs
        current = getattr(inst, 'contact_number', '') or ''
        raw = attrs.get('contact_number') if phone_sent else current
        raw = (raw or '').strip()

        if not raw:
            if required:
                raise serializers.ValidationError({'phone_number': [
                    'Mobile number is required. Only children and members under 18 can be added without one.'
                ]}, code='phone_required')
            attrs.update(contact_number='', is_phone_verified=False, phone_verified_at=None)
            return attrs

        try:
            phone = validate_phone_for_owner(owner, raw, getattr(inst, 'pk', None))
        except FamilyPhoneError as e:
            raise serializers.ValidationError({'phone_number': [e.message]}, code=e.code)

        unchanged = inst is not None and same_phone(current, phone)
        already_verified = unchanged and inst.is_phone_verified
        # A legacy, unverified number on a phone-optional member may be kept as is.
        keep_unverified = unchanged and not inst.is_phone_verified and not required and not token

        if already_verified or keep_unverified:
            attrs['contact_number'] = canonical_phone(current)
            return attrs

        try:
            self._otp_to_consume = check_verification_token(owner, phone, token)
        except FamilyPhoneError as e:
            raise serializers.ValidationError({'phone_number': [e.message]}, code=e.code)

        attrs.update(contact_number=phone, is_phone_verified=True, phone_verified_at=timezone.now())
        return attrs

    def save(self, **kwargs):
        from .family_phone import FamilyPhoneError, consume_verification_token
        with transaction.atomic():
            otp_id = getattr(self, '_otp_to_consume', None)
            if otp_id:
                try:
                    consume_verification_token(otp_id)
                except FamilyPhoneError as e:
                    raise serializers.ValidationError({'phone_number': [e.message]}, code=e.code)
            return super().save(**kwargs)

    class Meta:
        model = FamilyMember
        fields = [
            'id',
            'name',
            'relationship',
            'date_of_birth',
            'age',
            'gender',
            'phone_number',
            'contact_number',
            'mobile',
            'is_phone_verified',
            'phone_verified_at',
            'phone_required',
            'phone_verification_token',
            'primary_account',
            'account_status',
            'email',
            'created_at',
            'added',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'is_phone_verified', 'phone_verified_at']


class FamilyPhoneSendOTPSerializer(serializers.Serializer):
    phone_number = serializers.CharField(max_length=20)
    member_id = serializers.IntegerField(required=False, allow_null=True)
    name = serializers.CharField(max_length=150, required=False, allow_blank=True)


class FamilyPhoneVerifyOTPSerializer(serializers.Serializer):
    phone_number = serializers.CharField(max_length=20)
    otp = serializers.CharField(min_length=4, max_length=6, trim_whitespace=True)


class SendOTPLoginSerializer(serializers.Serializer):
    """
    Serializer for requesting a login OTP.
    """
    phone_number = serializers.CharField(max_length=17)

    def validate_phone_number(self, value):
        cleaned = normalize_phone_number(value)
        if not re.match(r'^\+?[0-9]{7,15}$', cleaned):
            raise serializers.ValidationError("Invalid phone number format.")
        return cleaned


class VerifyOTPLoginSerializer(PersonNameMixin, serializers.Serializer):
    """
    Serializer for verifying login OTP.
    """
    phone_number = serializers.CharField(max_length=17)
    otp = serializers.CharField(min_length=4, max_length=6, trim_whitespace=True)

    def validate_phone_number(self, value):
        cleaned = normalize_phone_number(value)
        if not re.match(r'^\+?[0-9]{7,15}$', cleaned):
            raise serializers.ValidationError("Invalid phone number format.")
        return cleaned

    def validate_otp(self, value):
        code = str(value).strip()
        if not code.isdigit():
            raise serializers.ValidationError("OTP code must consist of digits only.")
        return code

    def validate(self, attrs):
        return self._check_full_name(attrs)


class PasswordLoginSerializer(serializers.Serializer):
    """
    Serializer for authenticating with phone number and password.
    """
    phone_number = serializers.CharField(max_length=17)
    password = serializers.CharField(max_length=128, write_only=True)

    def validate_phone_number(self, value):
        cleaned = normalize_phone_number(value)
        if not re.match(r'^\+?[0-9]{7,15}$', cleaned):
            raise serializers.ValidationError("Invalid phone number format.")
        return cleaned


# ============================================================================
# Health Card Serializers (Modules: Profile, Metrics, Vitals, Activity, Sleep, Trends, Share)
# ============================================================================

from .models import HealthCardProfile, HealthMetricHistory, HealthCardShare


class HealthProfileBasicSerializer(serializers.ModelSerializer):
    class Meta:
        model = HealthCardProfile
        fields = ['blood_group', 'emergency_contact_name', 'emergency_contact_phone']


# Physiologically plausible bounds for self-logged readings (screening, not diagnosis).
# Kept identical to the Log Vitals form (HealthCardModal.jsx → VITAL_RULES).
def _range(lo, hi, unit):
    # DRF %-formats these messages with the limit, so a literal "%" (SpO2) must be escaped.
    msg = f'Must be between {lo} and {hi} {unit}'.strip().replace('%', '%%') + '.'
    return {
        'min_value': lo, 'max_value': hi,
        'error_messages': {
            'min_value': msg,
            'max_value': msg,
            'invalid': 'Enter a number.',
        },
    }


# Plausible height / weight by age, as (min_age_years, height_cm, weight_kg). Wide on purpose:
# they catch typos and unit mix-ups (feet, lb, a child's number on an adult), not outliers.
# Keep in sync with BODY_BOUNDS in the web app (healthCard/personas.js).
BODY_BOUNDS = (
    (18, (100, 250), (25, 350)),
    (13, (110, 215), (20, 200)),
    (6, (90, 190), (12, 120)),
    (3, (75, 135), (8, 45)),
    (1, (60, 110), (6, 22)),
    (0, (40, 90), (1.5, 15)),
)


def body_bounds(age_years):
    """(height range, weight range) for an age in whole years; the widest when unknown."""
    if age_years is None:
        return (40, 250), (1.5, 350)
    for min_age, h, w in BODY_BOUNDS:
        if age_years >= min_age:
            return h, w
    return BODY_BOUNDS[-1][1:]


class BodyMetricsInputSerializer(serializers.Serializer):
    """
    Context: `user` (for age-appropriate bounds) and optionally `profile` (stored height/weight,
    so a weight-only update is still checked against the saved height).
    """
    height_cm = serializers.FloatField(required=False, allow_null=True, **_range(40, 250, 'cm'))
    weight_kg = serializers.FloatField(required=False, allow_null=True, **_range(1.5, 350, 'kg'))

    def validate(self, attrs):
        ht, wt = attrs.get('height_cm'), attrs.get('weight_kg')
        if ht is None and wt is None:
            raise serializers.ValidationError('Enter height or weight.')
        user = self.context.get('user')
        age = user.get_age() if user is not None else None
        (h_lo, h_hi), (w_lo, w_hi) = body_bounds(age)
        who = f'age {age}' if age else ('a baby under 1' if age == 0 else 'this age')
        errors = {}
        if ht is not None and not h_lo <= ht <= h_hi:
            errors['height_cm'] = f'For {who}, height should be {h_lo}–{h_hi} cm.'
        if wt is not None and not w_lo <= wt <= w_hi:
            errors['weight_kg'] = f'For {who}, weight should be {w_lo:g}–{w_hi} kg.'
        if errors:
            raise serializers.ValidationError(errors)
        # Height and weight that are each plausible can still be impossible together (165 kg at 60 cm).
        profile = self.context.get('profile')
        h = ht if ht is not None else getattr(profile, 'height_cm', None)
        w = wt if wt is not None else getattr(profile, 'weight_kg', None)
        if h and w:
            bmi = w / ((h / 100) ** 2)
            if not 8 <= bmi <= 80:
                field = 'weight_kg' if wt is not None else 'height_cm'
                raise serializers.ValidationError({field: f'Height {h:g} cm and weight {w:g} kg don’t fit together (BMI {bmi:.0f}). Check both.'})
        return attrs


class VitalsInputSerializer(serializers.Serializer):
    bp_systolic = serializers.IntegerField(required=False, allow_null=True, **_range(60, 260, 'mmHg'))
    bp_diastolic = serializers.IntegerField(required=False, allow_null=True, **_range(30, 160, 'mmHg'))
    heart_rate = serializers.IntegerField(required=False, allow_null=True, **_range(25, 250, 'bpm'))
    spo2 = serializers.IntegerField(required=False, allow_null=True, **_range(50, 100, '%'))
    temperature_f = serializers.FloatField(required=False, allow_null=True, **_range(90, 110, '°F'))

    def validate(self, attrs):
        if not any(attrs.get(k) is not None for k in self.fields):
            raise serializers.ValidationError('Enter at least one reading.')
        sys_, dia = attrs.get('bp_systolic'), attrs.get('bp_diastolic')
        if (sys_ is None) != (dia is None):
            raise serializers.ValidationError({'bp_diastolic' if dia is None else 'bp_systolic': ['Enter both systolic and diastolic.']})
        if sys_ is not None and dia >= sys_:
            raise serializers.ValidationError({'bp_diastolic': ['Diastolic must be lower than systolic.']})
        return attrs


class ActivityInputSerializer(serializers.Serializer):
    daily_steps = serializers.IntegerField(required=False, allow_null=True, **_range(0, 100000, 'steps'))
    daily_water_ml = serializers.IntegerField(required=False, allow_null=True, **_range(0, 10000, 'ml'))


class SleepInputSerializer(serializers.Serializer):
    sleep_hours = serializers.FloatField(required=True, **_range(0.5, 24, 'hours'))
    sleep_quality = serializers.ChoiceField(choices=['DEEP', 'GOOD', 'FAIR', 'RESTLESS'], default='GOOD')

    def to_internal_value(self, data):
        # The app labels RESTLESS as "Poor"; older builds sent POOR. Accept both, any case.
        if hasattr(data, 'get') and isinstance(data.get('sleep_quality'), str):
            data = data.copy() if hasattr(data, 'copy') else dict(data)
            q = data['sleep_quality'].strip().upper()
            data['sleep_quality'] = 'RESTLESS' if q == 'POOR' else q
        return super().to_internal_value(data)


class ShareCreateSerializer(serializers.Serializer):
    duration_hours = serializers.IntegerField(default=24, min_value=1, max_value=720)







class UserAddressSerializer(serializers.ModelSerializer):
    """
    Saved address. Coordinates (the confirmed map pin) are required for new
    addresses; legacy addresses without a pin must get one when next edited.
    """
    display_label = serializers.CharField(read_only=True)
    full_address = serializers.CharField(read_only=True)
    short_address = serializers.CharField(read_only=True)
    has_location = serializers.BooleanField(read_only=True)
    maps_url = serializers.CharField(read_only=True)
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, required=False, allow_null=True, coerce_to_string=False)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, required=False, allow_null=True, coerce_to_string=False)
    is_default = serializers.BooleanField(required=False)

    class Meta:
        model = UserAddress
        fields = [
            'id', 'label', 'custom_label', 'display_label',
            'house', 'area', 'landmark', 'city', 'district', 'state', 'pincode', 'country',
            'latitude', 'longitude', 'location_accuracy_m', 'location_source', 'geocoded_address',
            'receiver_name', 'receiver_phone',
            'is_default', 'last_used_at', 'created_at', 'updated_at',
            'full_address', 'short_address', 'has_location', 'maps_url',
        ]
        read_only_fields = ['id', 'country', 'last_used_at', 'created_at', 'updated_at']

    def to_internal_value(self, data):
        # Round incoming coordinates to 6 dp before DecimalField validation (GPS gives 15+).
        if hasattr(data, 'copy'):
            data = data.copy()
        for k in ('latitude', 'longitude'):
            v = data.get(k)
            if v not in (None, ''):
                try:
                    data[k] = round(float(v), 6)
                except (TypeError, ValueError):
                    pass
        return super().to_internal_value(data)

    def _clean_text(self, v, max_len):
        return re.sub(r'\s+', ' ', (v or '')).strip()[:max_len]

    def validate_house(self, v):
        v = self._clean_text(v, 120)
        if len(v) < 1:
            raise serializers.ValidationError('Enter your flat / house number.')
        return v

    def validate_area(self, v):
        return self._clean_text(v, 200)

    def validate_landmark(self, v):
        return self._clean_text(v, 120)

    def validate_city(self, v):
        v = self._clean_text(v, 100)
        if len(v) < 2:
            raise serializers.ValidationError('Enter your city.')
        return v

    def validate_custom_label(self, v):
        return self._clean_text(v, 40)

    def validate_pincode(self, v):
        v = re.sub(r'\D', '', str(v or ''))
        if not re.fullmatch(r'[1-9]\d{5}', v):
            raise serializers.ValidationError('Enter a valid 6-digit pincode.')
        return v

    def validate_receiver_name(self, v):
        return self._clean_text(v, 150)

    def validate_receiver_phone(self, v):
        v = normalize_phone_number(v or '')
        if not v:
            return ''
        digits = re.sub(r'\D', '', v)[-10:]
        if not re.fullmatch(r'[6-9]\d{9}', digits):
            raise serializers.ValidationError('Enter a valid 10-digit mobile number.')
        return '+91' + digits

    def validate(self, attrs):
        from .addresses import in_service_country
        inst = self.instance
        lat = attrs.get('latitude', getattr(inst, 'latitude', None))
        lng = attrs.get('longitude', getattr(inst, 'longitude', None))

        if (lat is None) != (lng is None):
            raise serializers.ValidationError({'latitude': ['Both latitude and longitude are required.']})
        if lat is None:
            raise serializers.ValidationError(
                {'latitude': ['Set the exact location on the map.']}, code='location_required',
            )
        if not (-90 <= float(lat) <= 90 and -180 <= float(lng) <= 180):
            raise serializers.ValidationError({'latitude': ['Invalid map location.']})
        if not in_service_country(float(lat), float(lng)):
            raise serializers.ValidationError(
                {'latitude': ['We only collect samples in India. Move the pin to your address.']}, code='out_of_area',
            )

        label = attrs.get('label', getattr(inst, 'label', 'HOME'))
        custom = attrs.get('custom_label', getattr(inst, 'custom_label', ''))
        if label == 'OTHER' and not custom:
            raise serializers.ValidationError({'custom_label': ['Name this address, e.g. “Mom’s place”.']})
        if attrs.get('receiver_phone') and not attrs.get('receiver_name', getattr(inst, 'receiver_name', '')):
            raise serializers.ValidationError({'receiver_name': ['Who should the technician ask for?']})
        return attrs
