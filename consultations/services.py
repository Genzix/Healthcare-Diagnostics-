"""
Consultation calls, their webhooks, the transcript summary, and doctor prescriptions.

Who does what
-------------
* Exi (consultations/exi.py) runs the call: ringing state, answer / decline / hang up,
  LiveKit media, recording, transcript.
* We ring the patient's phone (push INCOMING_CALL), keep our own copy of the call's state
  from Exi's webhooks, and own everything medical: prescriptions, tests, medicines.
"""
import datetime as dt
import logging
import threading
import uuid
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from doctors.models import MODE_VIDEO, DoctorAppointment
from medications.models import FORMS, FREQUENCIES, TIMINGS, Medication, format_dose, local_today

from . import allergies, exi, notes
from .models import (
    AINotesConsent,
    ConsultationCall,
    ConsultationMedicine,
    ConsultationPrescription,
    ConsultationRecording,
    ConsultationTranscript,
    SuggestedTest,
)

logger = logging.getLogger(__name__)


class ConsultationError(Exception):
    def __init__(self, message, code='invalid', status=400, extra=None):
        super().__init__(message)
        self.extra = extra or {}
        self.message = message
        self.code = code
        self.status = status


def _cfg(name, default):
    return getattr(settings, name, default)


# ─────────────────────────────── who is who on Exi ───────────────────────────────

def doctor_external_id(doctor):
    return f'doctor-{doctor.pk}'


def patient_external_id(appt):
    # The account holder answers, also when the appointment is for a family member.
    return f'user-{appt.patient_id}'


def _role(appt, external_id):
    if external_id == doctor_external_id(appt.doctor):
        return 'doctor'
    if external_id == patient_external_id(appt):
        return 'patient'
    return None


def external_ref(appt):
    return f'appointment-{appt.pk}'


# ─────────────────────────────── calls ───────────────────────────────

def call_window(appt):
    """When the doctor may call: from CONSULT_CALL_EARLY_MINUTES before the slot to
    CONSULT_CALL_LATE_MINUTES after it (doctors run late; a call back after is common)."""
    opens = appt.starts_at - dt.timedelta(minutes=int(_cfg('CONSULT_CALL_EARLY_MINUTES', 15)))
    closes = appt.ends_at + dt.timedelta(minutes=int(_cfg('CONSULT_CALL_LATE_MINUTES', 120)))
    return opens, closes


def live_call(appt):
    return appt.calls.filter(status__in=ConsultationCall.LIVE).first()


# ─────────────────────────────── the patient's consent to AI notes ───────────────────────────────

def ai_consent(appt):
    """True / False, or None while the patient has not decided."""
    row = AINotesConsent.objects.filter(appointment=appt).first()
    return row.agreed if row else None


def _save_ai_consent(appt, agreed):
    AINotesConsent.objects.update_or_create(appointment=appt, defaults={'agreed': agreed, 'decided_at': timezone.now()})


def set_ai_consent(appt, agreed):
    """
    The patient decides. Yes starts the transcript if the doctor asked for one; no stops it. The decision
    is kept even when the call service cannot be reached. Returns whether a transcript is running.
    """
    _save_ai_consent(appt, agreed)
    call = live_call(appt)
    if call is None or (agreed and not call.transcribe):
        return False
    try:
        exi.transcript(call.exi_call_id, 'start' if agreed else 'stop',
                       by=doctor_external_id(appt.doctor) if agreed else patient_external_id(appt))
    except exi.ExiError as e:
        logger.warning('transcript %s after consent failed for call %s: %s', 'start' if agreed else 'stop', call.pk, e.message)
        return False
    return agreed


def start_call(appt, *, call_type='video', record=False, transcribe=False):
    """The doctor calls the patient. Returns (call, doctor_participant_token)."""
    if not exi.is_configured():
        raise ConsultationError('Video consultations are not set up yet.', 'calls_unavailable', 503)
    if appt.mode != MODE_VIDEO:
        raise ConsultationError('This is a clinic visit, not a video consultation.', 'not_video')
    if appt.status not in (DoctorAppointment.STATUS_BOOKED, DoctorAppointment.STATUS_COMPLETED):
        raise ConsultationError('This appointment is cancelled.', 'appointment_closed', 409)
    if call_type not in ('video', 'voice'):
        raise ConsultationError('call_type must be video or voice.', 'bad_call_type')
    opens, closes = call_window(appt)
    now = timezone.now()
    if now < opens:
        raise ConsultationError(f'You can call from {timezone.localtime(opens):%d %b, %I:%M %p}.', 'too_early', 409)
    if now > closes:
        raise ConsultationError('The time for this consultation has passed.', 'too_late', 409)

    try:
        data = exi.start_call(
            external_ref=external_ref(appt),
            host={'external_id': doctor_external_id(appt.doctor), 'name': appt.doctor.display_name},
            guest={'external_id': patient_external_id(appt), 'name': appt.patient_name},
            call_type=call_type, record=bool(record), transcribe=bool(transcribe) and ai_consent(appt) is True,
            metadata={'appointment': appt.reference},
        )
    except exi.ExiError as e:
        raise ConsultationError(e.message, e.code, e.status)

    with transaction.atomic():
        call, created = ConsultationCall.objects.get_or_create(
            exi_call_id=data['call_id'],
            defaults={'appointment': appt, 'call_type': data.get('call_type') or call_type,
                      'record': bool(record), 'transcribe': bool(transcribe)},
        )
        if created:
            call_id = call.pk
            transaction.on_commit(lambda: ring_patient(call_id))
    return call, data['participant_tokens']['host']['token']


def end_call(call):
    try:
        exi.end_call(call.exi_call_id)
    except exi.ExiError as e:
        raise ConsultationError(e.message, e.code, e.status)
    call.refresh_from_db()
    return call


def participant_token(call, role):
    """A fresh Exi participant token for the doctor or the patient of [call]."""
    if not call.is_live:
        raise ConsultationError('This call has ended.', 'call_ended', 409)
    appt = call.appointment
    external_id = doctor_external_id(appt.doctor) if role == 'doctor' else patient_external_id(appt)
    try:
        return exi.participant_token(call.exi_call_id, external_id)
    except exi.ExiError as e:
        raise ConsultationError(e.message, e.code, e.status)


def toggle(call, what, action, role):
    """Start / stop recording or transcript. The patient may only stop (that is their consent)."""
    if role == 'patient' and action != 'stop':
        raise ConsultationError('Only the doctor can start this.', 'forbidden', 403)
    appt = call.appointment
    by = doctor_external_id(appt.doctor) if role == 'doctor' else patient_external_id(appt)
    if what == 'transcript' and role == 'patient':
        _save_ai_consent(appt, False)
    if what == 'transcript' and action == 'start':
        consent = ai_consent(appt)
        if consent is False:
            raise ConsultationError('The patient said no to the transcript and AI notes. They can turn them on from '
                                    'their side.', 'consent_declined', 409)
        if consent is None:
            ConsultationCall.objects.filter(pk=call.pk).update(transcribe=True)  # the patient's app now asks
            raise ConsultationError('Asked the patient. It starts as soon as they agree.', 'consent_needed', 409)
    fn = exi.recording if what == 'recording' else exi.transcript
    try:
        return fn(call.exi_call_id, action, by=by)
    except exi.ExiError as e:
        raise ConsultationError(e.message, e.code, e.status)


def recording_url(recording):
    try:
        return exi.recording_detail(recording.call.exi_call_id, recording.exi_recording_id).get('url')
    except exi.ExiError as e:
        raise ConsultationError(e.message, e.code, e.status)


# ─────────────────────────────── ringing (push) ───────────────────────────────

def _push(user, title, body, data):
    """A push only, no in-app row (a ring is not something to read later). Never raises."""
    from bookings.notifications import _backend
    try:
        _backend().send(user, title, body, data)
    except Exception:
        logger.exception('call push %s to user %s failed', data.get('type'), getattr(user, 'pk', None))


def ring_patient(call_id):
    """INCOMING_CALL: the app shows its full-screen call UI and, on Accept, asks
    POST /api/doctor-appointments/<id>/call/join/ for its token (never in the push itself)."""
    call = ConsultationCall.objects.select_related('appointment__doctor', 'appointment__patient').get(pk=call_id)
    appt = call.appointment
    kind = 'video call' if call.call_type == 'video' else 'call'
    _push(appt.patient, f'{appt.doctor.display_name}', f'Incoming {kind} for your consultation', {
        'type': 'INCOMING_CALL', 'audience': 'PATIENT',
        'appointment_id': appt.pk, 'call_id': str(call.exi_call_id), 'call_type': call.call_type,
        'doctor_name': appt.doctor.display_name,
        'link': f'/appointments/{appt.pk}/call', 'tag': f'call-{call.exi_call_id}',
    })


# How long a call rings before the call service gives up (Exi: 60 s), plus slack for clock drift.
RING_SECONDS = 60
_RING_GRACE = 15


def incoming_call(user):
    """
    The call ringing for this patient right now, or None. The app polls this so it rings
    even when push is off, blocked or slow; push stays the fast path and the only one
    that reaches a closed tab.
    """
    since = timezone.now() - dt.timedelta(seconds=RING_SECONDS + _RING_GRACE)
    call = (ConsultationCall.objects.select_related('appointment__doctor')
            .filter(appointment__patient=user, status=ConsultationCall.RINGING, created_at__gte=since)
            .order_by('-created_at').first())
    if call is None:
        return None
    appt = call.appointment
    return {
        'appointment_id': appt.pk, 'call_id': str(call.exi_call_id), 'call_type': call.call_type,
        'doctor_name': appt.doctor.display_name, 'rang_at': call.created_at,
        'expires_at': call.created_at + dt.timedelta(seconds=RING_SECONDS),
    }


POLL_FAST, POLL_SLOW = 4, 60


def incoming_poll_after(user):
    """
    Seconds until the app should ask again: fast only while one of this patient's video
    consultations is inside its call window (or about to be), slow the rest of the time.
    """
    from partners.models import business_today
    today = business_today()
    now = timezone.now()
    soon = dt.timedelta(minutes=5)
    appts = DoctorAppointment.objects.filter(
        patient=user, mode=MODE_VIDEO, status=DoctorAppointment.STATUS_BOOKED,
        date__range=(today - dt.timedelta(days=1), today + dt.timedelta(days=1)))
    for appt in appts:
        opens, closes = call_window(appt)
        if opens - soon <= now <= closes:
            return POLL_FAST
    return POLL_SLOW


def _stop_ringing(call):
    appt = call.appointment
    _push(appt.patient, appt.doctor.display_name, 'Call ended', {
        'type': 'CALL_ENDED', 'audience': 'PATIENT', 'appointment_id': appt.pk,
        'call_id': str(call.exi_call_id), 'status': call.status,
        'link': f'/appointments/{appt.pk}', 'tag': f'call-{call.exi_call_id}',
    })


# ─────────────────────────────── Exi webhooks ───────────────────────────────

def _dt(value):
    return parse_datetime(value) if isinstance(value, str) else None


def handle_webhook(event):
    """Apply one verified Exi event. Returns what happened (for logs and tests)."""
    kind = event.get('type', '')
    data = event.get('data') or {}
    try:
        call_uuid = uuid.UUID(str(data.get('call_id')))
    except ValueError:
        return 'ignored'
    call = ConsultationCall.objects.select_for_update().select_related(
        'appointment__doctor', 'appointment__patient').filter(exi_call_id=call_uuid).first()
    if call is None:
        return 'ignored'

    if kind == 'call.active':
        if call.status == ConsultationCall.RINGING:
            call.status = ConsultationCall.ACTIVE
            call.answered_at = _dt(data.get('answered_at')) or timezone.now()
            call.save(update_fields=['status', 'answered_at'])
        return 'ok'

    if kind == 'call.ended':
        was_ringing = call.status == ConsultationCall.RINGING
        call.status = data.get('status') if data.get('status') in dict(ConsultationCall.STATUS_CHOICES) else ConsultationCall.ENDED
        call.answered_at = _dt(data.get('answered_at')) or call.answered_at
        call.ended_at = _dt(data.get('ended_at')) or timezone.now()
        call.duration_seconds = int(data.get('duration_seconds') or 0)
        call.save(update_fields=['status', 'answered_at', 'ended_at', 'duration_seconds'])
        if was_ringing:
            transaction.on_commit(lambda: _stop_ringing(call))
        if call.status == ConsultationCall.MISSED:
            from bookings.notifications import notify
            appt = call.appointment
            notify(appt.patient, 'DOCTOR_APPOINTMENT', f'Missed call from {appt.doctor.display_name}',
                   f'{appt.doctor.display_name} called for your consultation ({appt.reference}). '
                   'Keep the app open: they will call again.', link=f'/appointments/{appt.pk}')
        return 'ok'

    if kind in ('recording.ready', 'recording.failed'):
        rec = data.get('recording') or {}
        ConsultationRecording.objects.update_or_create(
            exi_recording_id=rec.get('id'),
            defaults={'call': call, 'state': rec.get('state') or kind.split('.')[1],
                      'audio_only': bool(rec.get('audio_only')), 'duration_seconds': rec.get('duration_seconds'),
                      'file_size': rec.get('file_size'), 'error': (rec.get('error') or '')[:255]},
        )
        return 'ok'

    if kind in ('transcript.ready', 'transcript.empty'):
        appt = call.appointment
        lines = [
            {'speaker': _role(appt, l.get('speaker_external_id')), 'speaker_name': l.get('speaker_name', ''),
             'text': l.get('text', ''), 'spoken_at': l.get('spoken_at')}
            for l in data.get('lines') or []
        ]
        t, created = ConsultationTranscript.objects.update_or_create(
            exi_transcript_id=data.get('transcript_id'),
            defaults={'call': call, 'lines': lines, 'started_at': _dt(data.get('started_at')),
                      'stopped_at': _dt(data.get('stopped_at')),
                      'summary_status': ConsultationTranscript.PENDING if lines else ConsultationTranscript.SKIPPED},
        )
        if lines:
            schedule_summary(t)
        return 'ok'

    return 'ignored'


# ─────────────────────────────── AI notes for the doctor ───────────────────────────────

def schedule_summary(t):
    t.summary_requested_at = timezone.now()
    t.save(update_fields=['summary_requested_at'])
    mode = _cfg('CONSULT_SUMMARY_RUN_MODE', 'thread')  # thread | sync | off
    if mode == 'sync':
        transaction.on_commit(lambda: summarize(t.pk))
    elif mode == 'thread':
        def target():
            try:
                summarize(t.pk)
            finally:
                close_old_connections()
        transaction.on_commit(lambda: threading.Thread(target=target, name=f'consult-summary-{t.pk}', daemon=True).start())


def summarize(transcript_id):
    from prescriptions import gemini
    t = ConsultationTranscript.objects.select_related('call__appointment').get(pk=transcript_id)
    if ai_consent(t.call.appointment) is not True:
        t.summary_status = ConsultationTranscript.SKIPPED
        t.save(update_fields=['summary_status'])
        return t
    if not gemini.is_configured():
        t.summary_status = ConsultationTranscript.DISABLED
        t.save(update_fields=['summary_status'])
        return t
    try:
        data = notes.read(t.lines)
    except gemini.GeminiError as e:
        t.summary_status, t.summary_error = ConsultationTranscript.FAILED, e.message[:300]
        t.save(update_fields=['summary_status', 'summary_error'])
        return t
    except Exception:
        logger.exception('AI notes for transcript %s failed', t.pk)
        t.summary_status, t.summary_error = ConsultationTranscript.FAILED, 'Unexpected error'
        t.save(update_fields=['summary_status', 'summary_error'])
        return t
    t.summary, t.summary_status, t.summary_error = data, ConsultationTranscript.READY, ''
    t.save(update_fields=['summary', 'summary_status', 'summary_error'])
    return t


SUMMARY_STALE = dt.timedelta(minutes=5)


def summary_status(t):
    """PENDING for too long means the worker died: call it FAILED, so it can be tried again."""
    if t.summary_status == ConsultationTranscript.PENDING and \
            timezone.now() - (t.summary_requested_at or t.created_at) > SUMMARY_STALE:
        return ConsultationTranscript.FAILED
    return t.summary_status


def retry_summary(t):
    if summary_status(t) not in (ConsultationTranscript.FAILED, ConsultationTranscript.DISABLED) or not t.lines:
        raise ConsultationError('There is nothing to try again.', 'nothing_to_retry', 409)
    if ai_consent(t.call.appointment) is not True:
        raise ConsultationError('The patient has not agreed to AI notes.', 'consent_needed', 409)
    t.summary_status, t.summary_error = ConsultationTranscript.PENDING, ''
    t.save(update_fields=['summary_status', 'summary_error'])
    schedule_summary(t)


DRAFT_EVERY_SECONDS = 8


def live_draft(call, raw_lines):
    """
    The prescription so far, read from the conversation while the call is on. Stateless: the doctor's
    app sends the lines it has and merges the answer into the form; nothing is stored.
    """
    from django.core.cache import cache

    from prescriptions import gemini
    if not gemini.is_configured():
        raise ConsultationError('AI notes are not set up.', 'ai_unavailable', 503)
    if ai_consent(call.appointment) is not True:
        raise ConsultationError('The patient has not agreed to AI notes.', 'transcript_off', 409)
    lines = notes.clean_lines(raw_lines)
    if not lines:
        raise ConsultationError('Nothing has been said yet.', 'nothing_said')
    if not cache.add(f'consult-draft:{call.pk}', 1, DRAFT_EVERY_SECONDS):
        raise ConsultationError('Please wait a few seconds.', 'too_soon', 429)
    try:
        # Either side can stop the transcript: that also stops the AI from reading along.
        transcribing = bool(exi.get_call(call.exi_call_id).get('transcript'))
    except exi.ExiError as e:
        raise ConsultationError(e.message, e.code, e.status)
    if not transcribing:
        raise ConsultationError('The transcript is off.', 'transcript_off', 409)
    try:
        return notes.read(lines, retries=0, timeout=25)
    except gemini.GeminiError as e:
        logger.warning('live draft for call %s failed: %s', call.pk, e.message)
        raise ConsultationError('AI notes are busy. They will catch up.', 'ai_failed', 502)


# ─────────────────────────────── prescriptions ───────────────────────────────

def _decimal(value, field):
    if value in (None, ''):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ConsultationError(f'{field} must be a number.', 'invalid_medicine')
    if d < 0 or d > 99:
        raise ConsultationError(f'{field} is out of range.', 'invalid_medicine')
    return d


def _small_int(value, field):
    if value in (None, ''):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ConsultationError(f'{field} must be a whole number.', 'invalid_medicine')
    if not 0 < n <= 3650:
        raise ConsultationError(f'{field} is out of range.', 'invalid_medicine')
    return n


def _medicine(raw, position):
    if not isinstance(raw, dict) or not str(raw.get('name') or '').strip():
        raise ConsultationError('Every medicine needs a name.', 'invalid_medicine')

    def pick(key, allowed, default):
        v = str(raw.get(key) or default).upper()
        if v not in allowed:
            raise ConsultationError(f'{key} must be one of {", ".join(allowed)}.', 'invalid_medicine')
        return v

    med = ConsultationMedicine(
        position=position,
        name=str(raw['name']).strip()[:120],
        generic_name=str(raw.get('generic_name') or '').strip()[:120],
        form=pick('form', FORMS, 'TABLET'),
        strength=str(raw.get('strength') or '').strip()[:40],
        dose_morning=_decimal(raw.get('dose_morning'), 'dose_morning'),
        dose_afternoon=_decimal(raw.get('dose_afternoon'), 'dose_afternoon'),
        dose_night=_decimal(raw.get('dose_night'), 'dose_night'),
        frequency=pick('frequency', FREQUENCIES, 'DAILY'),
        timing=pick('timing', TIMINGS, 'UNKNOWN'),
        instructions=str(raw.get('instructions') or '').strip()[:200],
        duration_days=_small_int(raw.get('duration_days'), 'duration_days'),
        quantity=_small_int(raw.get('quantity'), 'quantity'),
    )
    if not (med.dose_morning or med.dose_afternoon or med.dose_night or med.instructions or med.frequency == 'AS_NEEDED'):
        raise ConsultationError(f'Add a dose or an instruction for {med.name}.', 'dose_missing')
    return med


def known_allergies(appt):
    """Allergies this patient mentioned to this doctor, in this or an earlier consultation."""
    from .history import same_patient
    found = []
    for summary in ConsultationTranscript.objects.filter(
            call__appointment__in=same_patient(appt), summary_status=ConsultationTranscript.READY,
    ).order_by('-created_at').values_list('summary', flat=True)[:50]:
        found += (summary or {}).get('allergies') or []
    return list(dict.fromkeys(allergies.real(found)))


def create_prescription(appt, doctor, data):
    """The doctor sends a prescription (during the call or after). Notifies the patient."""
    from diagnostics.models import DiagnosticTest

    if appt.status == DoctorAppointment.STATUS_CANCELLED:
        raise ConsultationError('This appointment is cancelled.', 'appointment_closed', 409)
    medicines = data.get('medicines') or []
    tests = data.get('tests') or []
    if not isinstance(medicines, list) or not isinstance(tests, list):
        raise ConsultationError('medicines and tests must be lists.')
    diagnosis = str(data.get('diagnosis') or '').strip()[:300]
    advice = str(data.get('advice') or '').strip()[:5000]
    if not (medicines or tests or advice or diagnosis):
        raise ConsultationError('Add at least one medicine, test or piece of advice.', 'empty')
    follow_up = None
    if data.get('follow_up_date'):
        follow_up = parse_date(str(data['follow_up_date']))
        if follow_up is None:
            raise ConsultationError('follow_up_date must be YYYY-MM-DD.')

    meds = [_medicine(m, i) for i, m in enumerate(medicines)]
    if data.get('allergies_checked') is not True:
        heard = data.get('allergies') if isinstance(data.get('allergies'), list) else []  # from the live notes, not stored yet
        clash = allergies.conflicts([str(a)[:200] for a in heard[:20]] + known_allergies(appt),
                                    [{'name': m.name, 'generic_name': m.generic_name} for m in meds])
        if clash:
            raise ConsultationError('Possible allergy: ' + '; '.join(
                f"{c['medicine']} (patient mentioned {c['allergy']})" for c in clash) + '.', 'allergy_warning', 409,
                extra={'conflicts': clash})
    wanted = []
    for raw in tests:
        raw = raw if isinstance(raw, dict) else {'test_id': raw}
        try:
            wanted.append((int(raw.get('test_id')), str(raw.get('note') or '').strip()[:200]))
        except (TypeError, ValueError):
            raise ConsultationError('Each test needs a test_id from the catalogue.', 'invalid_test')
    ids = list(dict.fromkeys(t for t, _ in wanted))
    found = DiagnosticTest.objects.in_bulk(ids)
    if len(found) != len(ids):
        raise ConsultationError('Some tests are not in the catalogue.', 'invalid_test')
    test_notes = dict(reversed(wanted))  # first note per test wins

    with transaction.atomic():
        rx = ConsultationPrescription.objects.create(
            appointment=appt, doctor=doctor, call=live_call(appt) or appt.calls.first(),
            diagnosis=diagnosis, advice=advice, follow_up_date=follow_up,
        )
        for m in meds:
            m.prescription = rx
        ConsultationMedicine.objects.bulk_create(meds)
        SuggestedTest.objects.bulk_create([SuggestedTest(prescription=rx, test=found[i], note=test_notes[i]) for i in ids])

        from bookings.notifications import notify
        parts = []
        if meds:
            parts.append(f'{len(meds)} medicine{"s" if len(meds) != 1 else ""}')
        if ids:
            parts.append(f'{len(ids)} suggested test{"s" if len(ids) != 1 else ""}')
        notify(appt.patient, 'DOCTOR_APPOINTMENT', f'{doctor.display_name} sent your prescription',
               (', '.join(parts) + '. ' if parts else '') + 'Tap to view, add the tests to your cart '
               'and your medicines to reminders.', link=f'/appointments/{appt.pk}')
    return rx


def add_tests_to_cart(rx, test_ids=None):
    """The patient taps "Add suggested tests to cart". Returns the catalogue tests; the app adds them to its
    cart and books as usual (/api/bookings/lab-plan/)."""
    items = list(rx.suggested_tests.select_related('test'))
    if test_ids is not None:
        try:
            wanted = {int(i) for i in test_ids}
        except (TypeError, ValueError):
            raise ConsultationError('test_ids must be numbers.', 'invalid_test')
        items = [s for s in items if s.test_id in wanted]
        if len(items) != len(wanted):
            raise ConsultationError('Some tests are not on this prescription.', 'invalid_test')
    if not items:
        raise ConsultationError('There are no tests to add.', 'nothing_selected')
    inactive = [s.test.name for s in items if not getattr(s.test, 'is_active', True)]
    if inactive:
        raise ConsultationError(f'Not available right now: {", ".join(inactive)}.', 'test_unavailable', 409)
    SuggestedTest.objects.filter(pk__in=[s.pk for s in items], added_to_cart_at__isnull=True) \
        .update(added_to_cart_at=timezone.now())
    return [s.test for s in items]


def add_medicines(rx, medicine_ids=None):
    """Copy the prescribed medicines into "My medicines" (with reminders). Adding twice is a no-op."""
    meds = list(rx.medicines.select_related('added_medication'))
    if medicine_ids is not None:
        try:
            wanted = {int(i) for i in medicine_ids}
        except (TypeError, ValueError):
            raise ConsultationError('medicine_ids must be numbers.', 'invalid_medicine')
        meds = [m for m in meds if m.pk in wanted]
        if len(meds) != len(wanted):
            raise ConsultationError('Some medicines are not on this prescription.', 'invalid_medicine')
    if not meds:
        raise ConsultationError('There are no medicines to add.', 'nothing_selected')
    start = local_today()
    out = []
    with transaction.atomic():
        for pm in meds:
            if pm.added_medication is not None:
                out.append(pm.added_medication)
                continue
            med = Medication.objects.create(
                user=rx.appointment.patient, name=pm.name, generic_name=pm.generic_name, form=pm.form,
                strength=pm.strength, dose_morning=pm.dose_morning, dose_afternoon=pm.dose_afternoon,
                dose_night=pm.dose_night, frequency=pm.frequency, timing=pm.timing,
                instructions=pm.instructions, start_date=start, end_date=Medication.end_for(start, pm.duration_days),
                quantity=pm.quantity, source=Medication.SOURCE_PRESCRIPTION,
            )
            pm.added_medication = med
            pm.save(update_fields=['added_medication'])
            out.append(med)
    return out


# ─────────────────────────────── payloads ───────────────────────────────

def call_payload(call, *, for_doctor):
    out = {
        'call_id': str(call.exi_call_id), 'call_type': call.call_type, 'status': call.status,
        'record': call.record, 'transcribe': call.transcribe,
        'created_at': call.created_at, 'answered_at': call.answered_at, 'ended_at': call.ended_at,
        'duration_seconds': call.duration_seconds,
        'recordings': [
            {'id': r.pk, 'state': r.state, 'audio_only': r.audio_only, 'duration_seconds': r.duration_seconds,
             'error': r.error or None}
            for r in call.recordings.all()
        ],
        'transcripts': [],
    }
    for t in call.transcripts.all():
        item = {'id': t.pk, 'lines': t.lines, 'started_at': t.started_at, 'stopped_at': t.stopped_at}
        if for_doctor:
            # An AI draft from speech-to-text: for the doctor to check, not advice for the patient.
            item.update(summary=t.summary or None, summary_status=summary_status(t))
        out['transcripts'].append(item)
    return out


def medicine_payload(m):
    return {
        'id': m.pk, 'name': m.name, 'generic_name': m.generic_name, 'form': m.form, 'strength': m.strength,
        'dose': '-'.join(format_dose(d) for d in (m.dose_morning, m.dose_afternoon, m.dose_night)),
        'dose_morning': m.dose_morning, 'dose_afternoon': m.dose_afternoon, 'dose_night': m.dose_night,
        'frequency': m.frequency, 'timing': m.timing, 'instructions': m.instructions,
        'duration_days': m.duration_days, 'quantity': m.quantity,
    }


def prescription_payload(rx):
    from prescriptions.engine import test_brief
    return {
        'id': rx.pk, 'doctor': rx.doctor.display_name, 'created_at': rx.created_at,
        'during_call': bool(rx.call_id and rx.call and rx.call.answered_at and rx.call.answered_at <= rx.created_at
                            and (rx.call.ended_at is None or rx.created_at <= rx.call.ended_at)),
        'diagnosis': rx.diagnosis, 'advice': rx.advice, 'follow_up_date': rx.follow_up_date,
        'medicines': [
            {**medicine_payload(m), 'added_to_my_medicines': m.added_medication_id is not None}
            for m in rx.medicines.all()
        ],
        'suggested_tests': [
            {**test_brief(s.test), 'note': s.note, 'added_to_cart': s.added_to_cart_at is not None}
            for s in rx.suggested_tests.all()
        ],
    }


def consultation_payload(appt, *, for_doctor):
    calls = list(appt.calls.prefetch_related('recordings', 'transcripts'))
    live = next((c for c in calls if c.is_live), None)
    return {
        'appointment_id': appt.pk, 'reference': appt.reference,
        'ai_consent': ai_consent(appt),
        'calls_enabled': exi.is_configured() and appt.mode == MODE_VIDEO,
        'live_call': call_payload(live, for_doctor=for_doctor) if live else None,
        'calls': [call_payload(c, for_doctor=for_doctor) for c in calls],
        'prescriptions': [prescription_payload(rx) for rx in
                          appt.consult_prescriptions.select_related('doctor', 'call').prefetch_related('medicines', 'suggested_tests__test')],
    }
