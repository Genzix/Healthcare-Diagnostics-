"""
Medicine reminders.

When: each due dose (Medication.due_slots) gets a reminder time. The patient can set it per medicine
and slot; otherwise it is *suggested* from their routine (ReminderSettings) and how the medicine
is taken:

    slot       anchored to          timing           offset
    MORNING    breakfast            BEFORE_FOOD      -30 min
    AFTERNOON  lunch                EMPTY_STOMACH    -45 min (morning) / -30 min
    NIGHT      dinner               AFTER_FOOD       +15 min
    ANY        breakfast            WITH_FOOD / any  at the meal
                                    BEDTIME          bedtime (night / any-time doses)

This only decides *when to remind*, from what the doctor wrote. It never suggests a medicine or a dose.

Privacy: with ReminderSettings.hide_medicine_names (default on) the push / lock-screen text has no
medicine names ("Time for your morning medicines (2)"); the in-app notification keeps the details.

Sending (`python manage.py send_medication_reminders`, every 5 minutes):
  - Doses due at the same minute go out as ONE notification ("Morning medicines: Dolo 650, Pan 40").
  - Sent only inside SEND_WINDOW after the due time: a cron outage never floods stale reminders.
  - Skipped when the dose is already ticked.
  - Idempotent and safe to run concurrently: the unique MedicationReminder row is claimed first.
  - Follow-up: one nudge FOLLOW_UP_AFTER later if the dose is still not ticked (patient can turn off).
  - Refill: one alert when the counted stock (quantity - doses ticked) covers <= REFILL_DAYS days
    and the course runs past that. Re-armed when the patient updates the quantity.
"""
import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import (ANY_SLOT, SLOTS, Medication, MedicationDose, MedicationReminder, ReminderSettings,
                     format_dose, local_today)

SEND_WINDOW = dt.timedelta(minutes=20)
FOLLOW_UP_AFTER = dt.timedelta(minutes=60)
REFILL_DAYS = 3
LATE_NIGHT_CUTOFF = dt.time(4, 0)   # a bedtime of 00:30 belongs to the evening before

SLOT_MEAL = {'MORNING': 'breakfast_time', 'AFTERNOON': 'lunch_time', 'NIGHT': 'dinner_time', ANY_SLOT: 'breakfast_time'}
SLOT_NAMES = {'MORNING': 'Morning', 'AFTERNOON': 'Afternoon', 'NIGHT': 'Night', ANY_SLOT: "Today's"}
TIMING_OFFSET = {'BEFORE_FOOD': -30, 'AFTER_FOOD': 15, 'WITH_FOOD': 0, 'UNKNOWN': 0}
TIMING_REASON = {
    'BEFORE_FOOD': '30 min before {meal}', 'AFTER_FOOD': '15 min after {meal}', 'WITH_FOOD': 'with {meal}',
    'EMPTY_STOMACH': '{mins} min before {meal}', 'UNKNOWN': 'at {meal}', 'BEDTIME': 'at bedtime',
}
MEAL_NAMES = {'breakfast_time': 'breakfast', 'lunch_time': 'lunch', 'dinner_time': 'dinner'}


# ─────────────────────────────── times ───────────────────────────────

def _shift(t, minutes):
    return (dt.datetime.combine(dt.date(2000, 1, 1), t) + dt.timedelta(minutes=minutes)).time()


def parse_hhmm(value):
    """'07:45' -> time; raises ValueError."""
    t = dt.time.fromisoformat(str(value).strip()[:5])
    return t.replace(second=0, microsecond=0)


def suggested_time(med, slot, cfg):
    """(time, reason) suggested for this medicine's dose in `slot`."""
    timing = med.timing
    if timing == 'BEDTIME' and slot in ('NIGHT', ANY_SLOT):
        return cfg.bedtime, TIMING_REASON['BEDTIME']
    meal_attr = SLOT_MEAL[slot]
    meal = getattr(cfg, meal_attr)
    if timing == 'EMPTY_STOMACH':
        mins = 45 if slot in ('MORNING', ANY_SLOT) else 30
        return _shift(meal, -mins), TIMING_REASON['EMPTY_STOMACH'].format(mins=mins, meal=MEAL_NAMES[meal_attr])
    offset = TIMING_OFFSET.get(timing, 0)
    reason = TIMING_REASON.get(timing, TIMING_REASON['UNKNOWN'])
    return _shift(meal, offset), reason.format(meal=MEAL_NAMES[meal_attr])


def reminder_time(med, slot, cfg):
    """(time, custom: bool). A saved per-slot override wins over the suggestion."""
    raw = (med.reminder_times or {}).get(slot)
    if raw:
        try:
            return parse_hhmm(raw), True
        except ValueError:
            pass
    return suggested_time(med, slot, cfg)[0], False


def scheduled_slots(med):
    """Slots this medicine is taken in on a typical due day (for showing its reminder times)."""
    if med.frequency in ('AS_NEEDED', 'OTHER'):
        return []
    doses = dict(zip(SLOTS, (med.dose_morning, med.dose_afternoon, med.dose_night)))
    return [s for s in SLOTS if doses[s]] or [ANY_SLOT]


def schedule(med, cfg):
    """[{slot, time, suggested, reason, custom}] for the API."""
    out = []
    for slot in scheduled_slots(med):
        t, custom = reminder_time(med, slot, cfg)
        sug, reason = suggested_time(med, slot, cfg)
        out.append({'slot': slot, 'time': t.strftime('%H:%M'), 'suggested': sug.strftime('%H:%M'),
                    'reason': reason, 'custom': custom})
    return out


def due_at(day, slot, t):
    """Aware datetime of a dose's reminder. A night dose set after midnight rolls to the next morning."""
    from partners.models import business_tz
    if slot in ('NIGHT', ANY_SLOT) and t < LATE_NIGHT_CUTOFF:
        day = day + dt.timedelta(days=1)
    return dt.datetime.combine(day, t, tzinfo=business_tz())


# ─────────────────────────────── what is due ───────────────────────────────

@dataclass
class Due:
    med: Medication
    day: dt.date
    slot: str
    at: dt.datetime


@dataclass
class Batch:
    """Doses for one patient at one minute: one notification."""
    user: object
    at: dt.datetime
    slot: str
    doses: list = field(default_factory=list)


def _cfg_map(user_ids):
    saved = {c.user_id: c for c in ReminderSettings.objects.filter(user_id__in=user_ids)}
    return defaultdict(lambda: None, saved)


def _candidates(now):
    """Every (medicine, day, slot) whose reminder falls in the last FOLLOW_UP_AFTER + SEND_WINDOW."""
    today = local_today()
    meds = list(Medication.objects.filter(stopped_at__isnull=True, reminders_enabled=True)
                .exclude(frequency__in=('AS_NEEDED', 'OTHER')).select_related('user'))
    cfgs = _cfg_map({m.user_id for m in meds})
    horizon = now - FOLLOW_UP_AFTER - SEND_WINDOW
    out = []
    for m in meds:
        cfg = cfgs[m.user_id] or ReminderSettings(user=m.user)
        if not cfg.enabled:
            continue
        # Yesterday too: a dose due late last night can still need its follow-up after midnight.
        for day in (today - dt.timedelta(days=1), today):
            for slot in m.due_slots(day):
                at = due_at(day, slot, reminder_time(m, slot, cfg)[0])
                if horizon <= at <= now:
                    out.append((Due(m, day, slot, at), cfg))
    return out


def _taken(dues):
    keys = {(d.med.id, d.day, d.slot) for d in dues}
    if not keys:
        return set()
    rows = MedicationDose.objects.filter(medication_id__in={k[0] for k in keys}, date__in={k[1] for k in keys})
    return {(r.medication_id, r.date, r.slot) for r in rows} & keys


def _batch(dues):
    groups = {}
    for d in dues:
        key = (d.med.user_id, d.at)
        groups.setdefault(key, Batch(user=d.med.user, at=d.at, slot=d.slot)).doses.append(d)
    return sorted(groups.values(), key=lambda b: b.at)


# ─────────────────────────────── messages ───────────────────────────────

def _dose_text(d):
    m = d.med
    amount = None if d.slot == ANY_SLOT else getattr(m, f'dose_{d.slot.lower()}')
    bits = [f'{format_dose(amount)} {m.form.lower()}' if amount and m.form != 'OTHER' else None,
            m.get_timing_display().lower() if m.timing not in ('UNKNOWN', 'BEDTIME') else None]
    extra = ', '.join(b for b in bits if b)
    return f'{m.name} ({extra})' if extra else m.name


def _clock(at):
    return at.strftime('%I:%M %p').lstrip('0')


def reminder_message(batch):
    names = [_dose_text(d) for d in batch.doses]
    title = f'{SLOT_NAMES[batch.slot]} medicines · {_clock(batch.at)}' if len(names) > 1 \
        else f'Time for {batch.doses[0].med.name}'
    return title, ('Take ' + _join(names) + '. Tap to mark as taken.')


def follow_up_message(batch):
    names = [d.med.name for d in batch.doses]
    return 'Did you take your medicine?', f'{_join(names)} was due at {_clock(batch.at)}. Mark it as taken so we stop reminding you.'


def _count(n):
    return f' ({n})' if n > 1 else ''


def private_reminder_message(batch):
    """Lock-screen text without medicine names."""
    n = len(batch.doses)
    what = f'{SLOT_NAMES[batch.slot].lower()} medicine' if batch.slot != ANY_SLOT else 'medicine'
    return f'Time for your {what}{"s" if n > 1 else ""}{_count(n)}', f'Due at {_clock(batch.at)}. Open the app to see what to take.'


def private_follow_up_message(batch):
    n = len(batch.doses)
    return 'Did you take your medicine?', f'{n} dose{"s" if n > 1 else ""} due at {_clock(batch.at)} not marked taken yet.'


def _join(items):
    return items[0] if len(items) == 1 else ', '.join(items[:-1]) + ' and ' + items[-1]


# ─────────────────────────────── sending ───────────────────────────────

def _claim(d):
    """Create the reminder row; False if another run already sent it."""
    try:
        with transaction.atomic():
            MedicationReminder.objects.create(medication=d.med, date=d.day, slot=d.slot, due_at=d.at)
        return True
    except IntegrityError:
        return False


def send_due(now=None, push=True):
    """Send reminders and follow-ups that are due now. Returns {'reminders': n, 'follow_ups': n} notifications sent."""
    from bookings.notifications import notify
    now = now or timezone.now()
    cands = _candidates(now)
    taken = _taken([d for d, _ in cands])
    pending = [(d, cfg) for d, cfg in cands if (d.med.id, d.day, d.slot) not in taken]
    logs = {(r.medication_id, r.date, r.slot): r for r in MedicationReminder.objects.filter(
        medication_id__in={d.med.id for d, _ in pending}, date__in={d.day for d, _ in pending})}

    cfgs = {d.med.user_id: cfg for d, cfg in cands}
    fresh, nudge = [], []
    for d, cfg in pending:
        log = logs.get((d.med.id, d.day, d.slot))
        if log is None and d.at <= now < d.at + SEND_WINDOW:
            fresh.append(d)
        elif (log is not None and cfg.follow_up and log.follow_up_sent_at is None
              and d.at + FOLLOW_UP_AFTER <= now < d.at + FOLLOW_UP_AFTER + SEND_WINDOW):
            nudge.append(d)

    sent = {'reminders': 0, 'follow_ups': 0}
    for batch in _batch(fresh):
        batch.doses = [d for d in batch.doses if _claim(d)]
        if batch.doses:
            private = private_reminder_message(batch) if cfgs[batch.user.pk].hide_medicine_names else None
            with transaction.atomic():
                notify(batch.user, 'MEDICINE_REMINDER', *reminder_message(batch), push=push, push_text=private)
            sent['reminders'] += 1
    for batch in _batch(nudge):
        # Claim each follow-up with a conditional update so two runs can't both send it.
        batch.doses = [d for d in batch.doses if MedicationReminder.objects.filter(
            medication=d.med, date=d.day, slot=d.slot, follow_up_sent_at__isnull=True).update(follow_up_sent_at=now)]
        if batch.doses:
            private = private_follow_up_message(batch) if cfgs[batch.user.pk].hide_medicine_names else None
            with transaction.atomic():
                notify(batch.user, 'MEDICINE_REMINDER', *follow_up_message(batch), push=push, push_text=private)
            sent['follow_ups'] += 1
    return sent


# ─────────────────────────────── refill ───────────────────────────────

def units_per_day(med):
    if med.frequency in ('AS_NEEDED', 'OTHER'):
        return None
    per = sum((d or Decimal(0)) for d in (med.dose_morning, med.dose_afternoon, med.dose_night)) or Decimal(1)
    return per / 7 if med.frequency == 'WEEKLY' else per


def stock_left(med):
    """Units left by count (quantity - units in ticked doses), or None if quantity is unknown."""
    if not med.quantity:
        return None
    per_slot = {s: (getattr(med, f'dose_{s.lower()}') or Decimal(0)) for s in SLOTS}
    used = sum((per_slot.get(slot) or Decimal(1)) for slot in med.doses.values_list('slot', flat=True))
    return max(Decimal(med.quantity) - used, Decimal(0))


def refill_status(med, today=None):
    """{'units_left', 'days_left'} or None. days_left is how long the counted stock lasts."""
    left, per = stock_left(med), units_per_day(med)
    if left is None or not per:
        return None
    return {'units_left': float(left), 'days_left': int(left / per)}


def send_refills(push=True):
    from bookings.notifications import notify
    today = local_today()
    sent = 0
    meds = (Medication.objects.filter(stopped_at__isnull=True, refill_notified_at__isnull=True, quantity__isnull=False)
            .exclude(frequency__in=('AS_NEEDED', 'OTHER')).select_related('user'))
    cfgs = _cfg_map({m.user_id for m in meds})
    for m in meds:
        cfg = cfgs[m.user_id] or ReminderSettings(user=m.user)
        if not (cfg.enabled and cfg.refill_alerts and m.reminders_enabled and m.is_active(today)):
            continue
        st = refill_status(m, today)
        if not st or st['days_left'] > REFILL_DAYS:
            continue
        if m.end_date and (m.end_date - today).days < st['days_left']:
            continue   # the course ends before the stock runs out: nothing to refill
        with transaction.atomic():
            if not Medication.objects.filter(pk=m.pk, refill_notified_at__isnull=True).update(refill_notified_at=timezone.now()):
                continue
            days = st['days_left']
            when = 'today' if days == 0 else 'tomorrow' if days == 1 else f'in about {days} days'
            private = ('A medicine is running low', f'By your ticks, one of your medicines runs out {when}. Open the app to see which.') \
                if cfg.hide_medicine_names else None
            notify(m.user, 'MEDICINE_REFILL', f'{m.name} is running low',
                   f'By your ticks, {m.name} runs out {when}. Refill it if your doctor wants you to continue.',
                   push=push, push_text=private)
        sent += 1
    return sent


def upcoming_today(user, now=None):
    """Today's remaining reminder times for this patient: [{time, slot, medicines:[names]}]."""
    now = now or timezone.now()
    cfg = ReminderSettings.for_user(user)
    if not cfg.enabled:
        return []
    today = local_today()
    meds = Medication.objects.filter(user=user, stopped_at__isnull=True, reminders_enabled=True)
    taken = set(MedicationDose.objects.filter(medication__in=meds, date=today).values_list('medication_id', 'slot'))
    groups = {}
    for m in meds:
        for slot in m.due_slots(today):
            if (m.id, slot) in taken:
                continue
            at = due_at(today, slot, reminder_time(m, slot, cfg)[0])
            if at >= now:
                groups.setdefault(at, {'at': at, 'time': at.strftime('%H:%M'), 'slot': slot, 'medicines': []})['medicines'].append(m.name)
    return [groups[k] for k in sorted(groups)]
