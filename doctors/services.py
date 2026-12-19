"""
Business rules for doctor consultations. Views stay thin and call these.

Booking safety:
  * the doctor row is locked (SELECT ... FOR UPDATE) for the whole booking,
    so two patients racing for one slot are served one after the other;
  * the slot is re-computed from the live schedule inside that lock;
  * a partial unique index on (doctor, date, start_time) for BOOKED rows
    catches anything that still slips through.
"""
import datetime as dt
import logging
import secrets
import string

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.services import normalize_phone_number

from .models import (
    MODE_BOTH,
    Doctor,
    DoctorAppointment,
    DoctorAvailability,
    DoctorTimeOff,
)
from .scheduling import SlotEngine, window_covers

User = get_user_model()

A = DoctorAppointment

MAX_WINDOWS_PER_DAY = 8
PATIENT_MAX_RESCHEDULES = 2


logger = logging.getLogger(__name__)

class AppointmentError(Exception):
    def __init__(self, message, status=400, code='invalid'):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


def cancel_cutoff_minutes():
    return int(getattr(settings, 'DOCTOR_CANCEL_CUTOFF_MINUTES', 60))


def _notify(user, title, message, appt=None, to_doctor=False):
    """Patient by default; to_doctor=True opens the doctor portal on the appointment's day."""
    if user is None:
        return
    try:
        from bookings.notifications import DOCTOR, PATIENT, link_for, notify
        audience = DOCTOR if to_doctor else PATIENT
        link = link_for('DOCTOR_APPOINTMENT', audience, ref=appt.date.isoformat() if (appt and to_doctor) else None)
        notify(user, 'DOCTOR_APPOINTMENT', title, message, audience=audience, link=link)
    except Exception:  # notifications must never break a booking
        logger.exception('appointment notification failed: %s', title)


def _when(appt):
    return f"{appt.date:%a %d %b} at {appt.start_time:%I:%M %p}".replace(' 0', ' ')


def _age(dob):
    if not dob:
        return None
    if isinstance(dob, str):
        dob = dt.date.fromisoformat(dob)
    today = timezone.localdate()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


# ─────────────────────────────────────────────────────────────────────
# Patient side
# ─────────────────────────────────────────────────────────────────────

def _check_patient_clash(patient, family_member, day, start, end, doctor, exclude_id=None):
    mine = A.objects.filter(patient=patient, family_member=family_member, date=day, status=A.STATUS_BOOKED)
    if exclude_id:
        mine = mine.exclude(pk=exclude_id)
    if mine.filter(doctor=doctor).exists():
        raise AppointmentError(
            f"{'This family member' if family_member else 'You'} already have an appointment with "
            f"{doctor.display_name} on this day. Reschedule it instead of booking again.",
            status=409, code='duplicate',
        )
    clash = mine.filter(start_time__lt=end, end_time__gt=start).select_related('doctor').first()
    if clash:
        raise AppointmentError(
            f"This clashes with your {clash.start_time:%H:%M} appointment with {clash.doctor.display_name}.",
            status=409, code='clash',
        )


def shareable_reports(patient, family_member, booking_ids):
    """
    The patient's released, viewable reports for the person being seen (self or that family
    member). Raises AppointmentError for anything else, so a report can't be shared by id-guessing.
    """
    from bookings.models import Booking
    from bookings.services import is_report_visible_to_patient
    ids = list(dict.fromkeys(int(i) for i in booking_ids or []))
    if not ids:
        return []
    if len(ids) > 10:
        raise AppointmentError("You can share up to 10 reports with a doctor.")
    rows = Booking.objects.filter(pk__in=ids, user=patient).prefetch_related('items')
    if family_member:
        rows = rows.filter(patient_type='FAMILY_MEMBER', family_member=family_member)
    else:
        rows = rows.filter(patient_type='SELF')
    rows = [b for b in rows if b.report_file and is_report_visible_to_patient(b)]
    if len(rows) != len(ids):
        raise AppointmentError("Some reports can't be shared: share only released reports of the person being seen.",
                               code='report_not_shareable')
    return rows


def book_appointment(patient, *, doctor_id, date, start_time, mode, family_member_id=None, reason='', booking_ids=None,
                     share_health_card=False):
    from accounts.models import FamilyMember

    mode = (mode or '').upper()
    family_member = None
    if family_member_id:
        family_member = FamilyMember.objects.filter(pk=family_member_id, user=patient).first()
        if not family_member:
            raise AppointmentError("Family member not found on your account.", status=404)
    if share_health_card and family_member:
        raise AppointmentError(FAMILY_CARD, code='health_card_not_shareable')
    reports = shareable_reports(patient, family_member, booking_ids)

    with transaction.atomic():
        doctor = Doctor.objects.select_for_update().filter(pk=doctor_id).first()
        if not doctor or not doctor.is_bookable:
            raise AppointmentError("This doctor is not taking appointments right now.", status=404, code='unavailable')
        if mode not in doctor.offered_modes():
            raise AppointmentError(
                f"{doctor.display_name} offers {', '.join(m.lower() for m in doctor.offered_modes())} consultations only.",
                code='mode',
            )

        slot = SlotEngine(doctor, date).find(date, start_time, mode)
        if not slot:
            raise AppointmentError(
                "Sorry, that slot is no longer available. Please pick another time.",
                status=409, code='slot_taken',
            )
        _check_patient_clash(patient, family_member, date, slot['start_time'], slot['end_time'], doctor)

        who = family_member or patient
        try:
            with transaction.atomic():
                appt = A.objects.create(
                    doctor=doctor,
                    patient=patient,
                    family_member=family_member,
                    patient_name=(family_member.name if family_member else patient.get_full_name()) or str(patient.phone_number or ''),
                    patient_phone=(family_member.contact_number if family_member else '') or patient.phone_number or '',
                    patient_gender=getattr(who, 'gender', '') or '',
                    patient_age=_age(getattr(who, 'date_of_birth', None)),
                    date=date,
                    start_time=slot['start_time'],
                    end_time=slot['end_time'],
                    mode=mode,
                    fee=doctor.fee_for(mode),
                    reason=(reason or '').strip()[:2000],
                    health_card_shared_at=timezone.now() if share_health_card else None,
                )
                if reports:
                    appt.shared_bookings.set(reports)
        except IntegrityError:
            raise AppointmentError(
                "Sorry, that slot was just booked by someone else. Please pick another time.",
                status=409, code='slot_taken',
            )

    _notify(patient, "Appointment confirmed",
            f"Your {appt.get_mode_display().lower()} with {doctor.display_name} is booked for {_when(appt)}. Ref {appt.reference}.")
    shared = f" {len(reports)} lab report{'s' if len(reports) != 1 else ''} shared — they open 10 minutes before the slot." if reports else ''
    _notify(doctor.user, "New appointment",
            f"{appt.patient_name} booked a {appt.get_mode_display().lower()} on {_when(appt)}.{shared}",
            appt=appt, to_doctor=True)
    return appt


FAMILY_CARD = "The health card is your own, so it can't be shared for a family member's appointment."


def _is_for_account_holder(appt):
    """family_member is blanked when the member is deleted, so the name has to match too."""
    return appt.family_member_id is None and appt.patient_name in (
        appt.patient.get_full_name(), str(appt.patient.phone_number or ''))


def can_share_health_card(appt):
    from ai_insights.consult import access_window
    return _is_for_account_holder(appt) and access_window(appt)['state'] in ('NOT_YET', 'OPEN')


def set_health_card_sharing(appt, share):
    """The patient gives or withdraws consent. Withdrawing always works and takes effect at once."""
    if share and not _is_for_account_holder(appt):
        raise AppointmentError(FAMILY_CARD, code='health_card_not_shareable')
    if share and not can_share_health_card(appt):
        raise AppointmentError("This consultation is over, so there is nothing to share.", status=409, code='closed')
    if share != (appt.health_card_shared_at is not None):
        appt.health_card_shared_at = timezone.now() if share else None
        appt.save(update_fields=['health_card_shared_at', 'updated_at'])
    return appt


def patient_can_change(appt, now=None):
    """(allowed, reason) for a patient cancel / reschedule."""
    if appt.status != A.STATUS_BOOKED:
        return False, f"This appointment is {appt.get_status_display().lower()}."
    now = now or timezone.now()
    if appt.starts_at - now < dt.timedelta(minutes=cancel_cutoff_minutes()):
        return False, f"Appointments can only be changed up to {cancel_cutoff_minutes()} minutes before they start."
    return True, ''


def cancel_appointment(appt, *, by, reason=''):
    """by: 'PATIENT' | 'DOCTOR' | 'ADMIN'."""
    with transaction.atomic():
        appt = A.objects.select_for_update().select_related('doctor', 'doctor__user', 'patient').get(pk=appt.pk)
        if by == 'PATIENT':
            ok, why = patient_can_change(appt)
            if not ok:
                raise AppointmentError(why, status=409, code='locked')
        elif appt.status != A.STATUS_BOOKED:
            raise AppointmentError(f"This appointment is already {appt.get_status_display().lower()}.", status=409)

        appt.status = A.STATUS_CANCELLED
        appt.cancelled_by = by
        appt.cancellation_reason = (reason or '').strip()[:255]
        appt.cancelled_at = timezone.now()
        if appt.payment_status == 'PAID':
            appt.payment_status = 'REFUNDED'
        appt.save(update_fields=['status', 'cancelled_by', 'cancellation_reason', 'cancelled_at', 'payment_status', 'updated_at'])

    msg = f"Your appointment with {appt.doctor.display_name} on {_when(appt)} was cancelled"
    if by == 'PATIENT':
        _notify(appt.doctor.user, "Appointment cancelled", f"{appt.patient_name} cancelled the {_when(appt)} appointment.",
                appt=appt, to_doctor=True)
    else:
        if by == 'ADMIN':
            _notify(appt.doctor.user, "Appointment cancelled",
                    f"The clinic cancelled {appt.patient_name}'s {_when(appt)} appointment.", appt=appt, to_doctor=True)
        _notify(appt.patient, "Appointment cancelled",
                msg + (f" by the {'doctor' if by == 'DOCTOR' else 'clinic'}" ) + (f": {appt.cancellation_reason}." if appt.cancellation_reason else ". Please book another slot."))
    return appt


def reschedule_appointment(appt, *, date, start_time, mode=None, by='PATIENT'):
    with transaction.atomic():
        doctor = Doctor.objects.select_for_update().get(pk=appt.doctor_id)
        appt = A.objects.select_for_update().get(pk=appt.pk)
        if by == 'PATIENT':
            ok, why = patient_can_change(appt)
            if not ok:
                raise AppointmentError(why, status=409, code='locked')
            if appt.reschedule_count >= PATIENT_MAX_RESCHEDULES:
                raise AppointmentError(
                    f"An appointment can be rescheduled at most {PATIENT_MAX_RESCHEDULES} times. Cancel and book a new one instead.",
                    status=409, code='limit',
                )
        elif appt.status != A.STATUS_BOOKED:
            raise AppointmentError(f"This appointment is {appt.get_status_display().lower()}.", status=409)
        if not doctor.is_bookable:
            raise AppointmentError("This doctor is not taking appointments right now.", status=409)

        mode = (mode or appt.mode).upper()
        if mode not in doctor.offered_modes():
            raise AppointmentError("That consultation type is not offered by this doctor.")

        slot = SlotEngine(doctor, date, exclude_appointment_id=appt.pk).find(date, start_time, mode)
        if not slot:
            raise AppointmentError("That slot is not available. Please pick another time.", status=409, code='slot_taken')
        _check_patient_clash(appt.patient, appt.family_member, date, slot['start_time'], slot['end_time'], doctor, exclude_id=appt.pk)

        old = _when(appt)
        appt.date, appt.start_time, appt.end_time = date, slot['start_time'], slot['end_time']
        if mode != appt.mode:
            appt.mode, appt.fee = mode, doctor.fee_for(mode)
        if by == 'PATIENT':
            appt.reschedule_count += 1
        try:
            with transaction.atomic():
                appt.save()
        except IntegrityError:
            raise AppointmentError("That slot was just booked. Please pick another time.", status=409, code='slot_taken')

    if by == 'PATIENT':
        _notify(doctor.user, "Appointment rescheduled", f"{appt.patient_name} moved {old} to {_when(appt)}.",
                appt=appt, to_doctor=True)
    else:
        _notify(appt.patient, "Appointment rescheduled",
                f"Your appointment with {doctor.display_name} moved from {old} to {_when(appt)}.")
    return appt


# ─────────────────────────────────────────────────────────────────────
# Doctor side
# ─────────────────────────────────────────────────────────────────────

def set_outcome(appt, *, status, notes=None, payment_status=None):
    """Doctor marks a started appointment COMPLETED or NO_SHOW."""
    status = (status or '').upper()
    if status not in (A.STATUS_COMPLETED, A.STATUS_NO_SHOW):
        raise AppointmentError("status must be COMPLETED or NO_SHOW (use cancel to cancel).")
    with transaction.atomic():
        appt = A.objects.select_for_update().get(pk=appt.pk)
        if appt.status != A.STATUS_BOOKED:
            raise AppointmentError(f"This appointment is already {appt.get_status_display().lower()}.", status=409)
        if timezone.now() < appt.starts_at:
            raise AppointmentError("You can only close an appointment once its start time has passed.", status=409)
        appt.status = status
        if status == A.STATUS_COMPLETED:
            appt.completed_at = timezone.now()
        if notes is not None:
            appt.doctor_notes = notes
        if payment_status:
            appt.payment_status = payment_status
        appt.save()
    if status == A.STATUS_COMPLETED:
        _notify(appt.patient, "Consultation completed",
                f"Thanks for consulting {appt.doctor.display_name}. Hope you feel better soon!")
    return appt


def _upcoming_booked(doctor):
    from partners.models import business_today
    return A.objects.filter(doctor=doctor, status=A.STATUS_BOOKED, date__gte=business_today())


def replace_schedule(doctor, windows):
    """
    Swap the doctor's whole weekly schedule for `windows`
    (validated dicts: weekday, start_time, end_time, mode).

    Existing appointments are kept. Returns the booked appointments that now
    fall outside the schedule so the caller can warn the doctor.
    """
    duration = doctor.slot_duration_minutes
    by_day = {}
    for i, w in enumerate(windows):
        s = dt.datetime.combine(dt.date.min, w['start_time'])
        e = dt.datetime.combine(dt.date.min, w['end_time'])
        if (e - s) < dt.timedelta(minutes=duration):
            raise AppointmentError(
                f"Window #{i + 1} ({w['start_time']:%H:%M}-{w['end_time']:%H:%M}) is shorter than one "
                f"{duration}-minute consultation."
            )
        by_day.setdefault(w['weekday'], []).append(w)

    for day, items in by_day.items():
        if len(items) > MAX_WINDOWS_PER_DAY:
            raise AppointmentError(f"At most {MAX_WINDOWS_PER_DAY} time windows per day.")
        items.sort(key=lambda x: x['start_time'])
        for a, b in zip(items, items[1:]):
            if b['start_time'] < a['end_time']:
                from .models import WEEKDAY_CHOICES
                raise AppointmentError(
                    f"{WEEKDAY_CHOICES[day][1]}: {a['start_time']:%H:%M}-{a['end_time']:%H:%M} overlaps "
                    f"{b['start_time']:%H:%M}-{b['end_time']:%H:%M}."
                )

    with transaction.atomic():
        Doctor.objects.select_for_update().filter(pk=doctor.pk).first()
        DoctorAvailability.objects.filter(doctor=doctor).delete()
        DoctorAvailability.objects.bulk_create([
            DoctorAvailability(
                doctor=doctor, weekday=w['weekday'], start_time=w['start_time'],
                end_time=w['end_time'], mode=w.get('mode') or MODE_BOTH,
            ) for w in windows
        ])

    return [a for a in _upcoming_booked(doctor) if not window_covers(windows, a)]


def time_off_conflicts(doctor, start_date, end_date, start_time=None, end_time=None):
    qs = A.objects.filter(doctor=doctor, status=A.STATUS_BOOKED, date__range=(start_date, end_date))
    if start_time and end_time:
        qs = qs.filter(start_time__lt=end_time, end_time__gt=start_time)
    return list(qs.order_by('date', 'start_time'))


def add_time_off(doctor, *, start_date, end_date, start_time=None, end_time=None, reason='', cancel_conflicting=False):
    conflicts = time_off_conflicts(doctor, start_date, end_date, start_time, end_time)
    if conflicts and not cancel_conflicting:
        raise AppointmentError(
            f"You have {len(conflicts)} appointment(s) in this period. Reschedule them first, "
            f"or send cancel_conflicting=true to cancel them and notify the patients.",
            status=409, code='conflicts',
        )
    with transaction.atomic():
        off = DoctorTimeOff.objects.create(
            doctor=doctor, start_date=start_date, end_date=end_date,
            start_time=start_time, end_time=end_time, reason=(reason or '')[:200],
        )
        cancelled = [
            cancel_appointment(a, by='DOCTOR', reason=reason or 'Doctor unavailable')
            for a in conflicts
        ]
    return off, cancelled


# ─────────────────────────────────────────────────────────────────────
# Accounts
# ─────────────────────────────────────────────────────────────────────

def generate_password(length=10):
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = ''.join(secrets.choice(alphabet) for _ in range(length))
        if any(c.isdigit() for c in pw) and any(c.isalpha() for c in pw):
            return pw


def _phone_variants(raw):
    clean = normalize_phone_number(raw)
    if not clean:
        return []
    out = {clean}
    if clean.startswith('+91'):
        out.add(clean[3:])
    elif not clean.startswith('+'):
        out.add(f'+91{clean}')
    return list(out)


def find_user_by_login(identifier):
    identifier = str(identifier or '').strip()
    if not identifier:
        return None
    if '@' in identifier:
        return User.objects.filter(email__iexact=identifier).first()
    return User.objects.filter(phone_number__in=_phone_variants(identifier)).first()


def provision_doctor_login(doctor, password=None):
    """
    Give `doctor` a login account (role DOCTOR), reusing an existing user with
    the same phone / email. Returns (user, password_or_None): the password is
    only returned when this call set it, so the admin can pass it on once.
    """
    if doctor.user_id:
        return doctor.user, None
    if not doctor.phone:
        raise AppointmentError("A mobile number is needed to create the doctor's login.")

    user = None
    if doctor.phone:
        user = User.objects.filter(phone_number__in=_phone_variants(doctor.phone)).first()
    if not user and doctor.email:
        user = User.objects.filter(email__iexact=doctor.email).first()

    if user:
        if hasattr(user, 'doctor_profile') and Doctor.objects.filter(user=user).exclude(pk=doctor.pk).exists():
            raise AppointmentError("This phone / email already belongs to another doctor.", status=409)
        if user.is_staff or user.is_superuser or user.role == 'ADMIN':
            raise AppointmentError("This phone / email belongs to an admin account; use a different one.", status=409)
        new_pw = None
        if not user.has_usable_password():
            new_pw = password or generate_password()
            user.set_password(new_pw)
            user.save(update_fields=['password'])
        # Keep the account's own role. This person already uses the app (usually
        # as a patient); turning them into a DOCTOR would send their next patient
        # login to the doctor portal. Doctor-portal access comes from the linked
        # Doctor profile (see IsDoctor), not from user.role.
    else:
        phone = normalize_phone_number(doctor.phone)
        if phone and not phone.startswith('+'):
            phone = f'+91{phone}'
        new_pw = password or generate_password()
        user = User.objects.create_user(
            phone_number=phone or None,
            email=doctor.email or None,
            password=new_pw,
            first_name=doctor.full_name,
            role='DOCTOR',
            is_phone_verified=bool(phone),
        )
    doctor.user = user
    doctor.save(update_fields=['user'])
    return user, new_pw


def login_phone(raw):
    """A doctor's phone as stored on their login account (+91 added to bare numbers)."""
    phone = normalize_phone_number(raw)
    if phone and not phone.startswith('+'):
        phone = f'+91{phone}'
    return phone


def login_phone_conflict(doctor, raw):
    """
    Why `raw` can't become `doctor`'s login number, or None if it can.
    Only matters once the doctor has a login; before that provisioning picks it up.
    """
    if not doctor.user_id or not raw:
        return None
    clash = User.objects.filter(phone_number__in=_phone_variants(raw)).exclude(pk=doctor.user_id).first()
    if clash:
        return "This mobile number is already used by another account, so it can't be the doctor's login."
    return None


def sync_login_phone(doctor):
    """
    Make the doctor's login number follow their profile number. Returns True if it changed.
    The login is the same person's account, so a shared patient login moves with it.
    """
    user = doctor.user
    phone = login_phone(doctor.phone)
    if not user or not phone or user.phone_number == phone:
        return False
    reason = login_phone_conflict(doctor, phone)
    if reason:
        raise AppointmentError(reason, status=409)
    user.phone_number = phone
    user.save(update_fields=['phone_number'])
    return True
