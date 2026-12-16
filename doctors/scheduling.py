"""
Slot engine: weekly schedule + time off + booked appointments -> bookable slots.

    engine = SlotEngine(doctor, start_date, end_date)
    engine.slots_for(date)          # every slot that day, each with a status
    engine.available(date, mode)    # only the bookable ones
    engine.calendar(mode)           # per-day counts, for a date strip
    engine.next_available(mode)     # first bookable slot in the range

Each engine loads its data with three queries for the whole range, so a
7-day calendar costs the same as one day.

Slot statuses:
  AVAILABLE  bookable
  BOOKED     an active appointment overlaps it
  BLOCKED    the doctor has time off
  PAST       already started, or inside the doctor's minimum notice
"""
import datetime as dt

from django.utils import timezone

from partners.models import business_today, business_tz

from .models import (
    MODE_BOTH,
    WEEKDAY_CODES,
    DoctorAppointment,
    DoctorAvailability,
    DoctorTimeOff,
)

AVAILABLE, BOOKED, BLOCKED, PAST = 'AVAILABLE', 'BOOKED', 'BLOCKED', 'PAST'


def _overlaps(a_start, a_end, b_start, b_end):
    return a_start < b_end and b_start < a_end


def _minutes(t):
    return t.hour * 60 + t.minute


def _time(minutes):
    return dt.time(minutes // 60, minutes % 60)


def day_part(t):
    if t.hour < 12:
        return 'MORNING'
    if t.hour < 17:
        return 'AFTERNOON'
    return 'EVENING'


class SlotEngine:
    def __init__(self, doctor, start_date, end_date=None, *, exclude_appointment_id=None, now=None):
        self.doctor = doctor
        self.start = start_date
        self.end = end_date or start_date
        self.now = now or timezone.now()
        self.exclude_appointment_id = exclude_appointment_id
        self._load()

    # ── data ──
    def _load(self):
        d = self.doctor
        self.windows = {}
        for w in DoctorAvailability.objects.filter(doctor=d, is_active=True).order_by('start_time'):
            self.windows.setdefault(w.weekday, []).append(w)

        self.time_off = list(DoctorTimeOff.objects.filter(
            doctor=d, start_date__lte=self.end, end_date__gte=self.start,
        ))

        appts = DoctorAppointment.objects.filter(
            doctor=d, date__range=(self.start, self.end), status=DoctorAppointment.STATUS_BOOKED,
        ).only('id', 'date', 'start_time', 'end_time', 'reference', 'patient_name', 'mode')
        if self.exclude_appointment_id:
            appts = appts.exclude(pk=self.exclude_appointment_id)
        self.appointments = {}
        for a in appts:
            self.appointments.setdefault(a.date, []).append(a)

        lead = dt.timedelta(minutes=d.min_notice_minutes or 0)
        self.cutoff = (self.now + lead).astimezone(business_tz())

    # ── per day ──
    def slots_for(self, day):
        """Every slot on `day`, in order, each tagged with a status."""
        d = self.doctor
        duration = d.slot_duration_minutes or 15
        step = duration + (d.buffer_minutes or 0)
        offered = set(d.offered_modes())

        blocks, full_day_off, off_reason = [], False, ''
        for t in self.time_off:
            if t.start_date <= day <= t.end_date:
                if t.is_full_day:
                    full_day_off, off_reason = True, t.reason
                else:
                    blocks.append((_minutes(t.start_time), _minutes(t.end_time), t.reason))

        booked = [(_minutes(a.start_time), _minutes(a.end_time), a) for a in self.appointments.get(day, [])]

        out, seen = [], set()
        for w in self.windows.get(day.weekday(), []):
            modes = [m for m in w.modes() if m in offered]
            if not modes:
                continue
            t, end = _minutes(w.start_time), _minutes(w.end_time)
            while t + duration <= end:
                s, e = t, t + duration
                t += step
                if s in seen:  # overlapping windows: first one wins
                    continue
                seen.add(s)
                slot = {
                    'start_time': _time(s),
                    'end_time': _time(e),
                    'modes': modes,
                    'status': AVAILABLE,
                    'appointment': None,
                    'reason': '',
                }
                hit = next((a for bs, be, a in booked if _overlaps(s, e, bs, be)), None)
                block = next((r for bs, be, r in blocks if _overlaps(s, e, bs, be)), None)
                starts_at = dt.datetime.combine(day, _time(s), tzinfo=business_tz())
                if hit is not None:
                    slot['status'], slot['appointment'] = BOOKED, hit
                elif full_day_off or block is not None:
                    slot['status'], slot['reason'] = BLOCKED, (off_reason if full_day_off else block)
                elif starts_at <= self.cutoff:
                    slot['status'] = PAST
                out.append(slot)
        out.sort(key=lambda x: x['start_time'])
        return out

    def in_booking_window(self, day):
        today = business_today()
        return today <= day <= today + dt.timedelta(days=self.doctor.booking_window_days)

    def available(self, day, mode=None):
        if not self.in_booking_window(day):
            return []
        return [
            s for s in self.slots_for(day)
            if s['status'] == AVAILABLE and (mode is None or mode in s['modes'])
        ]

    def find(self, day, start_time, mode):
        """The bookable slot starting at `start_time`, or None."""
        start_time = start_time.replace(second=0, microsecond=0)
        return next((s for s in self.available(day, mode) if s['start_time'] == start_time), None)

    # ── ranges ──
    def days(self):
        d = self.start
        while d <= self.end:
            yield d
            d += dt.timedelta(days=1)

    def calendar(self, mode=None):
        out = []
        for day in self.days():
            n = len(self.available(day, mode))
            out.append({
                'date': day.isoformat(),
                'weekday': WEEKDAY_CODES[day.weekday()],
                'available_count': n,
                'is_available': n > 0,
            })
        return out

    def next_available(self, mode=None):
        for day in self.days():
            slots = self.available(day, mode)
            if slots:
                return day, slots[0]
        return None


def group_by_day_part(slots):
    groups = {'MORNING': [], 'AFTERNOON': [], 'EVENING': []}
    for s in slots:
        groups[day_part(s['start_time'])].append(s)
    return groups


def window_covers(windows, appt):
    """True when `appt` fits inside one of the given weekly windows (same weekday & mode)."""
    s, e = _minutes(appt.start_time), _minutes(appt.end_time)
    for w in windows:
        if w['weekday'] != appt.date.weekday():
            continue
        modes = (w.get('mode') or MODE_BOTH)
        if modes != MODE_BOTH and modes != appt.mode:
            continue
        if _minutes(w['start_time']) <= s and e <= _minutes(w['end_time']):
            return True
    return False
