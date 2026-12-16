import hmac
import logging
import re
from datetime import timedelta
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.conf import settings
from django.contrib.auth import get_user_model
from . import sms
from .models import PhoneOTP

logger = logging.getLogger(__name__)


class OTPError(str):
    """
    An error message (it *is* the str, so existing ``(record, error)`` callers keep
    working) that also carries a machine-readable ``code``, an HTTP ``status`` and
    ``extra`` fields for the API response (e.g. ``retry_after_seconds``).
    """

    def __new__(cls, message, code='invalid', status=400, extra=None):
        obj = super().__new__(cls, message)
        obj.code = code
        obj.status = status
        obj.extra = extra or {}
        return obj

    @property
    def message(self):
        return str(self)


SMS_FAILED_MESSAGE = "We couldn't send the OTP right now. Please try again in a moment."


def normalize_phone_number(phone_number: str) -> str:
    """
    Normalizes phone number by stripping whitespace, hyphens, and parentheses.
    Preserves leading '+' if present.
    """
    if not phone_number:
        return ""
    cleaned = re.sub(r'[\s\-\(\)]', '', str(phone_number).strip())
    return cleaned


def _setting(name, default):
    return getattr(settings, name, default)


def otp_timing():
    """Timers the client needs to drive its countdowns."""
    return {
        'otp_expiry_minutes': _setting('OTP_EXPIRY_MINUTES', 5),
        'otp_expiry_seconds': _setting('OTP_EXPIRY_MINUTES', 5) * 60,
        'resend_after_seconds': _setting('OTP_RESEND_WAIT_SECONDS', 60),
    }


def send_sms_otp(phone_number: str, otp_code: str, purpose: str = '') -> sms.SmsResult:
    """Sends the OTP through the configured SMS provider (see accounts/sms.py)."""
    return sms.send_otp(phone_number, otp_code, purpose=purpose)


def deliver_otp(otp_record, also_retire=None):
    """
    Sends ``otp_record`` by SMS.

    Success: retires the other pending codes in ``also_retire`` so only the newest one
    works. Retiring happens *after* delivery, so a failed resend leaves the code the
    user already has working.
    Failure: deletes the record so it doesn't count toward cooldown/limits, and
    returns an ``OTPError`` (503, ``sms_failed``).
    """
    result = send_sms_otp(otp_record.phone_number, otp_record.otp_code, purpose=otp_record.purpose)
    if not result.ok:
        otp_record.delete()
        return OTPError(SMS_FAILED_MESSAGE, 'sms_failed', status=503)

    meta = {**(otp_record.metadata or {}), 'sms': {
        'provider': result.provider, 'status': result.status, 'message_id': result.message_id,
    }}
    PhoneOTP.objects.filter(pk=otp_record.pk).update(metadata=meta)
    otp_record.metadata = meta
    if also_retire is not None:
        also_retire.exclude(pk=otp_record.pk).filter(
            is_verified=False, expires_at__gt=timezone.now(),
        ).update(expires_at=timezone.now())
    return None


def _issue_otp(phone_number: str, purpose: str, metadata: dict = None, label: str = 'OTP'):
    """
    Shared issue path for public (unauthenticated) OTP flows: resend cooldown, hourly
    cap per number, a short lock against double-taps, then create + deliver.

    Returns ``(PhoneOTP, None)`` or ``(None, OTPError)``.
    """
    now = timezone.now()
    pending = PhoneOTP.objects.filter(phone_number=phone_number, purpose=purpose)

    # Two taps / two tabs at once must not send two SMS.
    lock_key = f'otp-send:{purpose}:{phone_number}'
    if not cache.add(lock_key, 1, timeout=15):
        return None, OTPError('An OTP is already being sent. Please wait a moment.',
                              'send_in_progress', status=429, extra={'retry_after_seconds': 5})
    try:
        cooldown = _setting('OTP_RESEND_WAIT_SECONDS', 60)
        last = pending.filter(is_verified=False).order_by('-created_at').first()
        if last and cooldown:
            wait = int(cooldown - (now - last.created_at).total_seconds())
            if wait > 0:
                return None, OTPError(
                    f"Please wait {wait} second(s) before requesting a new {label}.",
                    'resend_cooldown', status=429, extra={'retry_after_seconds': wait},
                )

        hourly_cap = _setting('OTP_MAX_SENDS_PER_PHONE_PER_HOUR', 5)
        if hourly_cap and pending.filter(created_at__gte=now - timedelta(hours=1)).count() >= hourly_cap:
            oldest = pending.filter(created_at__gte=now - timedelta(hours=1)).order_by('created_at').first()
            retry = max(60, int(3600 - (now - oldest.created_at).total_seconds()))
            return None, OTPError(
                f"Too many OTP requests for this number. Please try again in {retry // 60} minute(s).",
                'rate_limited', status=429, extra={'retry_after_seconds': retry},
            )

        otp_record = PhoneOTP.objects.create(
            phone_number=phone_number,
            otp_code=PhoneOTP.generate_otp_code(length=6),
            purpose=purpose,
            max_attempts=_setting('OTP_MAX_ATTEMPTS', 5),
            expires_at=now + timedelta(minutes=_setting('OTP_EXPIRY_MINUTES', 5)),
            metadata=metadata or {},
        )
        error = deliver_otp(otp_record, also_retire=pending)
        return (None, error) if error else (otp_record, None)
    finally:
        cache.delete(lock_key)


def _verify_otp(phone_number: str, purpose: str, otp_code: str, label: str = 'OTP'):
    """
    Checks ``otp_code`` against the newest pending code. The attempt counter is
    updated under a row lock and the comparison is constant-time.

    Returns ``(PhoneOTP, None)`` or ``(None, OTPError)``.
    """
    otp_code = str(otp_code or '').strip()
    with transaction.atomic():
        otp_record = (PhoneOTP.objects.select_for_update()
                      .filter(phone_number=phone_number, purpose=purpose, is_verified=False)
                      .order_by('-created_at').first())
        if not otp_record:
            return None, OTPError(f"No active {label} found for this phone number. Please request a new OTP.", 'no_otp')
        if otp_record.is_expired():
            return None, OTPError(f"{label} has expired. Please request a new OTP.", 'otp_expired')
        if otp_record.attempts >= otp_record.max_attempts:
            return None, OTPError("Too many wrong attempts. Please request a new OTP.", 'otp_locked')

        if hmac.compare_digest(otp_record.otp_code, otp_code):
            otp_record.is_verified = True
            otp_record.save(update_fields=['is_verified'])
            return otp_record, None

        PhoneOTP.objects.filter(pk=otp_record.pk).update(attempts=F('attempts') + 1)
        otp_record.attempts += 1

    remaining = otp_record.max_attempts - otp_record.attempts
    if remaining > 0:
        return None, OTPError(f"Invalid OTP code. {remaining} attempt(s) remaining.",
                              'otp_mismatch', extra={'attempts_remaining': remaining})
    return None, OTPError("Invalid OTP code. Too many wrong attempts. Please request a new OTP.",
                          'otp_locked', extra={'attempts_remaining': 0})


def create_and_send_registration_otp(phone_number: str, metadata: dict = None):
    """
    Initiates registration OTP (rejects numbers that already have a verified account).

    Returns:
        tuple: (PhoneOTP instance or None, OTPError or None)
    """
    phone_number = normalize_phone_number(phone_number)
    User = get_user_model()
    if User.objects.filter(phone_number=phone_number, is_phone_verified=True).exists():
        return None, OTPError("An account with this phone number already exists. Please log in.", 'account_exists')
    return _issue_otp(phone_number, 'REGISTRATION', metadata, label='OTP')


def verify_registration_otp(phone_number: str, otp_code: str):
    """
    Validates provided OTP against active registration record.

    Returns:
        tuple: (PhoneOTP instance or None, OTPError or None)
    """
    return _verify_otp(normalize_phone_number(phone_number), 'REGISTRATION', otp_code, label='OTP')


def create_user_account(phone_number: str, user_data: dict = None):
    """
    Creates or activates a User account upon successful OTP verification.
    
    Returns:
        tuple: (User instance, token_key or None)
    """
    phone_number = normalize_phone_number(phone_number)
    user_data = user_data or {}
    User = get_user_model()

    first_name = user_data.get('first_name', '').strip()
    last_name = user_data.get('last_name', '').strip()
    email = user_data.get('email', '').strip() or None
    password = user_data.get('password')

    # Look for existing user with this phone number (e.g. unverified account)
    user = User.objects.filter(phone_number=phone_number).first()

    if user:
        # Update user attributes
        user.is_phone_verified = True
        user.is_active = True
        if first_name:
            user.first_name = first_name
        if last_name:
            user.last_name = last_name
        if email:
            user.email = email
        # Never change an existing account's role here: verifying a phone number
        # must not demote a doctor/partner/admin or promote a patient.
        if password:
            user.set_password(password)
        user.save()
    else:
        # Create new user
        extra_fields = {
            'first_name': first_name,
            'last_name': last_name,
            'email': email,
            'role': 'PATIENT',  # self-registration only creates patients
            'is_phone_verified': True,
            'is_active': True,
        }
        user = User.objects.create_user(
            phone_number=phone_number,
            password=password,
            **extra_fields
        )

    # Issue auth token if rest_framework.authtoken is enabled and available
    token_key = issue_auth_token(user)
    return user, token_key


def get_tokens_for_user(user):
    """
    Generates SimpleJWT access and refresh tokens for user.
    Includes custom claims: phone_number and role.
    """
    try:
        from rest_framework_simplejwt.tokens import RefreshToken
        refresh = RefreshToken.for_user(user)
        refresh['phone_number'] = str(user.phone_number or '')
        refresh['email'] = str(user.email or '')
        refresh['role'] = str(user.role)
        refresh['is_staff'] = bool(user.is_staff)
        return {
            'refresh': str(refresh),
            'access': str(refresh.access_token),
        }
    except Exception as exc:
        logger.warning("JWT token generation failed: %s", exc)
        return None


def issue_auth_token(user):
    """
    Safely generates or retrieves DRF authtoken for the given user.
    """
    token_key = None
    try:
        from rest_framework.authtoken.models import Token
        token_obj, _ = Token.objects.get_or_create(user=user)
        token_key = token_obj.key
    except Exception as exc:
        logger.warning("Token generation skipped or authtoken table not yet migrated: %s", exc)
    return token_key


def create_and_send_login_otp(phone_number: str):
    """
    Initiates login OTP for an existing verified user.

    Returns:
        tuple: (PhoneOTP instance or None, OTPError or None)
    """
    phone_number = normalize_phone_number(phone_number)
    User = get_user_model()

    user = User.objects.filter(phone_number=phone_number).first()
    if not user:
        return None, OTPError("No account found with this phone number. Please register first.", 'no_account')
    if not user.is_phone_verified:
        return None, OTPError("This phone number has not been verified yet. Please complete registration.", 'phone_unverified')
    if not user.is_active:
        return None, OTPError("This account is inactive. Please contact support.", 'account_inactive', status=403)

    return _issue_otp(phone_number, 'LOGIN', label='login OTP')


def verify_login_otp(phone_number: str, otp_code: str):
    """
    Validates login OTP and returns authenticated user and auth token.

    Returns:
        tuple: (User instance or None, token_key or None, OTPError or None)
    """
    phone_number = normalize_phone_number(phone_number)
    User = get_user_model()

    user = User.objects.filter(phone_number=phone_number).first()
    if not user:
        return None, None, OTPError("No account found with this phone number.", 'no_account')
    if not user.is_active:
        return None, None, OTPError("This account is inactive.", 'account_inactive', status=403)

    _, error = _verify_otp(phone_number, 'LOGIN', otp_code, label='Login OTP')
    if error:
        return None, None, error

    token_key = issue_auth_token(user)
    return user, token_key, None


def authenticate_with_password(phone_number: str, password: str):
    """
    Authenticates user with phone number and password.
    
    Returns:
        tuple: (User instance or None, token_key or None, error_message or None)
    """
    phone_number = normalize_phone_number(phone_number)
    User = get_user_model()

    user = User.objects.filter(phone_number=phone_number).first()
    if not user and not phone_number.startswith('+'):
        user = User.objects.filter(phone_number=f"+91{phone_number}").first()
    if not user and phone_number.startswith('+91'):
        user = User.objects.filter(phone_number=phone_number[3:]).first()

    if not user or not user.check_password(password):
        return None, None, "Invalid phone number or password."

    if not user.is_active:
        return None, None, "This account is inactive."

    token_key = issue_auth_token(user)
    return user, token_key, None


