"""
"Coming up" reminders for lab visits and doctor consultations.

    python manage.py send_upcoming_reminders        (cron every 5-10 minutes)

Lab bookings (CONFIRMED):
  - evening before   sent 18:00-22:00 the day before, with fasting instructions when a test needs them
  - soon             sent 2 h -> 1 h before the slot ("the collector arrives around 9:00")
Doctor appointments (BOOKED):
  - evening before   18:00-22:00 the day before
  - soon             1 h -> 30 min before ("your video consult starts at 5:30 PM")

Rules:
  - A reminder that would repeat what the patient was just told is skipped: nothing for something
    confirmed / booked in the last REMINDER_GRACE.
  - Missed windows are skipped, never sent late (a cron outage must not buzz at 3 AM about yesterday).
  - Idempotent and safe to run concurrently: each reminder is claimed in SentReminder before it is sent.
  - One message per household visit: patients sharing one slot get one reminder, not one each.
"""
import datetime as dt
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import SentReminder

logger = logging.getLogger(__name__)

EVENING_START, EVENING_END = dt.time(18, 0), dt.time(22, 0)
LAB_SOON = (dt.timedelta(hours=2), dt.timedelta(hours=1))        # (from, until) before the slot
CONSULT_SOON = (dt.timedelta(hours=1), dt.timedelta(minutes=30))
REMINDER_GRACE = dt.timedelta(hours=2)


def _tz():
    from partners.models import business_tz
    return business_tz()


def _clock(t):
    return t.strftime('%I:%M %p').lstrip('0')


def _claim(key):
    try:
        with transaction.atomic():
            SentReminder.objects.create(key=key)
        return True
    except IntegrityError:
        return False


def _join(items):
    items = list(dict.fromkeys(i for i in items if i))
    return items[0] if len(items) == 1 else ', '.join(items[:-1]) + ' and ' + items[-1] if items else ''


# ─────────────────────────────── lab bookings ───────────────────────────────

def fasting_hours(bookings):
    """Longest fasting any test on these bookings needs (0 = none). Packages default to 10 h."""
    hours = 0
    for b in bookings:
        for item in b.items.all():
            if item.test_id and item.test.fasting_required:
                hours = max(hours, item.test.fasting_duration_hours or 10)
            elif item.package_id and item.package.fasting_required:
                hours = max(hours, 10)
    return hours


def _visits(bookings):
    """Group bookings into visits: one patient account, one lab, one slot."""
    out = {}
    for b in bookings:
        out.setdefault((b.user_id, b.partner_id, b.booking_date, b.slot_start_time), []).append(b)
    return list(out.values())


def _lab_where(lead):
    if lead.service_mode == 'HOME_COLLECTION':
        return f'{lead.partner.centre_name} will collect the sample at home'
    return f'Visit {lead.partner.centre_name}'


def lab_messages(visit, kind):
    lead = visit[0]
    starts = dt.datetime.combine(lead.booking_date, lead.slot_start_time, tzinfo=_tz())
    names = _join(b.patient_name for b in visit)
    fast = fasting_hours(visit)
    if kind == 'evening':
        title = f'Tomorrow at {_clock(starts)}: your lab test'
        body = f'{_lab_where(lead)} for {names}.'
        if fast:
            stop = starts - dt.timedelta(hours=fast)
            body += f' Fast for {fast} hours: no food after {_clock(stop)} tonight' if stop.date() < starts.date() \
                else f' Fast for {fast} hours before the test'
            body += ' (water is fine).'
    else:
        title = f'Lab test at {_clock(starts)}'
        body = (f'The collector arrives around {_clock(starts)} for {names}.' if lead.service_mode == 'HOME_COLLECTION'
                else f'{_lab_where(lead)} at {_clock(starts)} for {names}.')
        if fast:
            body += f' Remember: {fast} hours fasting.'
    return title, body


def _lab_due(now):
    from bookings import workflow as wf
    from bookings.models import Booking
    local = now.astimezone(_tz())
    out = []
    qs = (Booking.objects.filter(booking_status=wf.CONFIRMED,
                                 booking_date__in=(local.date(), local.date() + dt.timedelta(days=1)))
          .select_related('user', 'partner').prefetch_related('items__test', 'items__package'))
    for b in qs:
        starts = dt.datetime.combine(b.booking_date, b.slot_start_time, tzinfo=_tz())
        fresh = b.confirmed_at and b.confirmed_at > now - REMINDER_GRACE
        if (not fresh and b.booking_date == local.date() + dt.timedelta(days=1)
                and EVENING_START <= local.time() < EVENING_END):
            out.append(('evening', b))
        elif not fresh and starts - LAB_SOON[0] <= now < starts - LAB_SOON[1]:
            out.append(('soon', b))
    return out


def send_lab_reminders(now):
    from bookings.notifications import notify
    sent = 0
    due = _lab_due(now)
    for kind in ('evening', 'soon'):
        for visit in _visits([b for k, b in due if k == kind]):
            visit = [b for b in visit if _claim(f'booking:{b.booking_id}:{kind}')]
            if not visit:
                continue
            title, body = lab_messages(visit, kind)
            with transaction.atomic():
                notify(visit[0].user, 'BOOKING_REMINDER', title, body, booking=visit[0])
            sent += 1
    return sent


# ─────────────────────────────── doctor appointments ───────────────────────────────

def consult_messages(appt, kind):
    starts = appt.starts_at
    video = appt.mode == 'VIDEO'
    doctor = appt.doctor.display_name
    who = '' if not appt.family_member_id else f' for {appt.patient_name}'
    if kind == 'evening':
        return (f'Tomorrow at {_clock(starts)}: {doctor}',
                f"Your {'video consultation' if video else 'clinic visit'}{who} is tomorrow at {_clock(starts)}. "
                + ('Join from the Appointments page a few minutes early.' if video
                   else 'Carry your previous prescriptions and reports.'))
    return (f"{'Video consult' if video else 'Clinic visit'} at {_clock(starts)}",
            f'With {doctor}{who}. '
            + ('Open the app a few minutes early to join.' if video else 'Please arrive 10 minutes early.'))


def _consult_due(now):
    from doctors.models import DoctorAppointment
    local = now.astimezone(_tz())
    out = []
    qs = (DoctorAppointment.objects.filter(status=DoctorAppointment.STATUS_BOOKED,
                                           date__in=(local.date(), local.date() + dt.timedelta(days=1)))
          .select_related('patient', 'doctor'))
    for a in qs:
        fresh = a.created_at > now - REMINDER_GRACE
        if fresh:
            continue
        if a.date == local.date() + dt.timedelta(days=1) and EVENING_START <= local.time() < EVENING_END:
            out.append(('evening', a))
        elif a.starts_at - CONSULT_SOON[0] <= now < a.starts_at - CONSULT_SOON[1]:
            out.append(('soon', a))
    return out


def send_consult_reminders(now):
    from bookings.notifications import notify
    sent = 0
    for kind, appt in _consult_due(now):
        if not _claim(f'appt:{appt.reference}:{kind}'):
            continue
        title, body = consult_messages(appt, kind)
        with transaction.atomic():
            notify(appt.patient, 'APPOINTMENT_REMINDER', title, body)
        sent += 1
    return sent


def send_all(now=None):
    now = now or timezone.now()
    return {'lab': send_lab_reminders(now), 'consult': send_consult_reminders(now)}


def prune(days=30):
    """Old claims are only needed while their window is open; keep a month for support questions."""
    return SentReminder.objects.filter(created_at__lt=timezone.now() - dt.timedelta(days=days)).delete()[0]
