"""
Report review pipeline.

    report released ──► ensure_insight()
                         ├─ no consent         → CONSENT_REQUIRED  (patient opts in → QUEUED)
                         ├─ AI not configured  → DISABLED          (becomes QUEUED once a key is set: process_ai_insights)
                         └─ QUEUED ─► run() ─► PROCESSING ─► READY | NEEDS_INFO | FAILED (retried, capped)
    patient answers questions ──► QUEUED (revision + 1) ─► …

Runs after commit on a background thread (AI_INSIGHTS_RUN_MODE=thread, default), inline
(sync, used by tests) or only from the `process_ai_insights` cron command (cron). A claim
under a row lock guarantees one run per insight at a time; a run stuck in PROCESSING past
AI_STALE_MINUTES is re-claimable. Model output is never trusted: it is validated against
enums, length-capped and post-processed (critical value ⇒ URGENT) before it is stored.
"""
import hashlib
import json
import logging
import re
import threading
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from . import llm
from .models import AIPreference, ReportInsight
from .prompts import (
    DISCLAIMER, FLAGS, PROMPT_VERSION, QUESTION_TYPES, REPORT_SCHEMA, REPORT_SYSTEM, SUGGESTION_CATEGORIES,
)

logger = logging.getLogger(__name__)

CONSENT_VERSION = 'v1'


class InsightError(Exception):
    def __init__(self, message, code='invalid', status=400):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


def _cfg(name, default):
    return getattr(settings, name, default)


# ─────────────────────────── consent ───────────────────────────

def preference_for(user):
    pref, _ = AIPreference.objects.get_or_create(user=user)
    return pref


def has_consent(user):
    pref = AIPreference.objects.filter(user=user).first()
    return bool(pref and pref.has_consent)


def give_consent(user, auto_review=None, daily=None):
    pref = preference_for(user)
    pref.consent_given_at = timezone.now()
    pref.consent_version = CONSENT_VERSION
    pref.consent_withdrawn_at = None
    if auto_review is not None:
        pref.auto_review_reports = bool(auto_review)
    if daily is not None:
        pref.daily_checkin_enabled = bool(daily)
    pref.save()
    return pref


def withdraw_consent(user):
    pref = preference_for(user)
    pref.consent_withdrawn_at = timezone.now()
    pref.save(update_fields=['consent_withdrawn_at', 'updated_at'])
    # Nothing new is sent; queued work for this user is parked.
    ReportInsight.objects.filter(user=user, status__in=ReportInsight.RUNNABLE).update(status=ReportInsight.CONSENT_REQUIRED)
    return pref


# ─────────────────────────── lifecycle ───────────────────────────

def report_ready(booking):
    """Report released AND visible to the patient (fully paid) AND a file to read."""
    from bookings.services import is_report_visible_to_patient
    return bool(booking.report_file) and is_report_visible_to_patient(booking)


def _initial_status(user):
    if not has_consent(user):
        return ReportInsight.CONSENT_REQUIRED
    if not llm.is_configured():
        return ReportInsight.DISABLED
    return ReportInsight.QUEUED


def ensure_insight(booking, *, explicit=False):
    """
    The insight row for a released report (created on first call). `explicit` = the patient
    asked for it now (bypasses the auto-review preference). Returns the insight.
    """
    if not report_ready(booking):
        raise InsightError("The AI review is available once your report is released and fully paid.", code='report_not_ready', status=409)
    insight, created = ReportInsight.objects.get_or_create(
        booking=booking, defaults={'user_id': booking.user_id, 'status': _initial_status(booking.user)},
    )
    if not created and insight.status in (ReportInsight.CONSENT_REQUIRED, ReportInsight.DISABLED):
        insight.status = _initial_status(booking.user)
        insight.save(update_fields=['status', 'updated_at'])
    if insight.status == ReportInsight.QUEUED:
        pref = AIPreference.objects.filter(user_id=booking.user_id).first()
        if explicit or insight.revision > 0 or (pref and pref.auto_review_reports):
            schedule(insight)
    return insight


def on_report_released(booking_id):
    """Hook from the lab workflow. Never raises: a report release must not fail because of AI."""
    from bookings.models import Booking
    try:
        booking = Booking.objects.select_related('user').get(pk=booking_id)
        if report_ready(booking):
            ensure_insight(booking)
    except Exception:
        logger.exception('AI insight scheduling failed for booking %s', booking_id)


def schedule(insight):
    """Mark QUEUED and run it after the surrounding transaction commits."""
    if insight.status != ReportInsight.QUEUED:
        insight.status = ReportInsight.QUEUED
    insight.queued_at = timezone.now()
    insight.save(update_fields=['status', 'queued_at', 'updated_at'])
    mode = _cfg('AI_INSIGHTS_RUN_MODE', 'thread')
    if mode == 'sync':
        transaction.on_commit(lambda: run(insight.pk))
    elif mode == 'thread':
        transaction.on_commit(lambda: _spawn(insight.pk))
    # 'cron': picked up by `manage.py process_ai_insights`


def _spawn(insight_id):
    def target():
        try:
            run(insight_id)
        finally:
            close_old_connections()
    threading.Thread(target=target, name=f'ai-insight-{insight_id}', daemon=True).start()


def _claim(insight_id):
    """Atomically move a runnable (or stale) insight to PROCESSING. Returns it, or None."""
    stale = timezone.now() - timedelta(minutes=_cfg('AI_STALE_MINUTES', 10))
    with transaction.atomic():
        insight = ReportInsight.objects.select_for_update().select_related('booking', 'booking__user').filter(pk=insight_id).first()
        if insight is None:
            return None
        runnable = insight.status in ReportInsight.RUNNABLE or (
            insight.status == ReportInsight.PROCESSING and insight.started_at and insight.started_at < stale)
        if not runnable:
            return None
        if insight.status == ReportInsight.FAILED and insight.attempts >= _cfg('AI_MAX_ATTEMPTS', 3):
            return None
        insight.status = ReportInsight.PROCESSING
        insight.started_at = timezone.now()
        insight.attempts += 1
        insight.save(update_fields=['status', 'started_at', 'attempts', 'updated_at'])
        return insight


def run(insight_id):
    """Generate (or regenerate) one insight. Safe to call concurrently / repeatedly."""
    insight = _claim(insight_id)
    if insight is None:
        return None
    booking = insight.booking
    if not has_consent(booking.user):
        return _set(insight, status=ReportInsight.CONSENT_REQUIRED)
    if not llm.is_configured():
        return _set(insight, status=ReportInsight.DISABLED, last_error='AI is not configured.')
    try:
        pdf = _read_pdf(booking)
        context = build_context(insight)
        specialties = allowed_specialties()
        user_content = [
            {'type': 'text', 'text': render_context(context, specialties)},
            llm.pdf_part(pdf, filename=f'{booking.booking_id}.pdf'),
        ]
        raw, meta = llm.complete_json(REPORT_SYSTEM, user_content, 'report_review', REPORT_SCHEMA, max_tokens=3500)
        result = sanitize(raw, specialties, answered=insight.answers)
    except llm.LLMError as exc:
        return _fail(insight, exc.message)
    except InsightError as exc:
        return _fail(insight, exc.message, final=True)
    except Exception as exc:  # never leave a row stuck in PROCESSING
        logger.exception('AI insight %s crashed', insight_id)
        return _fail(insight, f'Unexpected error: {exc.__class__.__name__}')

    missing_required = [q for q in result['questions'] if q['required'] and q['id'] not in insight.answers]
    status = ReportInsight.NEEDS_INFO if result['data_quality'] == 'INSUFFICIENT' or missing_required else ReportInsight.READY
    _set(
        insight, status=status, revision=insight.revision + 1, model_name=meta['model'], prompt_version=PROMPT_VERSION,
        usage=meta.get('usage') or {}, input_fingerprint=fingerprint(insight), last_error='', attempts=0,
        generated_at=timezone.now(), **result,
    )
    _notify_patient(insight)
    return insight


def _set(insight, **fields):
    for k, v in fields.items():
        setattr(insight, k, v)
    insight.save()
    return insight


def _fail(insight, message, final=False):
    attempts = _cfg('AI_MAX_ATTEMPTS', 3) if final else insight.attempts
    logger.warning('AI insight %s failed (attempt %s): %s', insight.pk, insight.attempts, message)
    return _set(insight, status=ReportInsight.FAILED, last_error=message[:500], attempts=attempts)


def _notify_patient(insight):
    try:
        from bookings.notifications import notify
        b = insight.booking
        title = ('A few questions about your report' if insight.status == ReportInsight.NEEDS_INFO
                 else 'Your AI report review is ready' if insight.overall_status != 'URGENT'
                 else 'Please review your report soon')
        notify(b.user, 'AI_INSIGHT', title,
               f"{b.patient_name}'s report ({b.booking_id}) has been reviewed by 1MinDoc AI. "
               + ('Answer a few quick questions for a more accurate review.' if insight.status == ReportInsight.NEEDS_INFO
                  else 'Some values need prompt attention — please consult a doctor.' if insight.overall_status == 'URGENT'
                  else 'See the summary and suggestions.'),
               booking=b, push=True)
    except Exception:
        logger.exception('AI insight notification failed for %s', insight.pk)


# ─────────────────────────── input ───────────────────────────

def _read_pdf(booking):
    limit = int(_cfg('AI_MAX_PDF_MB', 15)) * 1024 * 1024
    if booking.report_file_size and booking.report_file_size > limit:
        raise InsightError('The report file is too large for an AI review.')
    with booking.report_file.open('rb') as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise InsightError('The report file is too large for an AI review.')
    if not data.startswith(b'%PDF'):
        raise InsightError('The report is not a PDF.')
    return data


def allowed_specialties():
    from doctors.models import Specialization
    names = list(Specialization.objects.filter(is_active=True).order_by('display_order', 'name').values_list('name', flat=True))
    return names or ['General Physician']


def _health_card(user):
    """Body metrics / vitals if the patient keeps a health card (the table may not exist everywhere)."""
    try:
        from accounts.models import HealthCardProfile
        p = HealthCardProfile.objects.filter(user=user).first()
    except Exception:
        return {}
    if not p:
        return {}
    out = {}
    if p.height_cm and p.weight_kg:
        out.update(height_cm=p.height_cm, weight_kg=p.weight_kg, bmi=p.bmi)
    if p.bp_systolic and p.bp_diastolic:
        out['blood_pressure'] = f'{p.bp_systolic}/{p.bp_diastolic} mmHg'
    for f in ('heart_rate', 'spo2', 'blood_group'):
        if getattr(p, f, None):
            out[f] = getattr(p, f)
    return out


def _same_patient(qs, booking):
    if booking.patient_type == 'FAMILY_MEMBER':
        return qs.filter(booking__patient_type='FAMILY_MEMBER', booking__family_member_id=booking.family_member_id)
    return qs.filter(booking__patient_type='SELF')


def build_context(insight):
    """Everything the model may use besides the PDF. No names, phones or addresses."""
    b = insight.booking
    previous = _same_patient(
        ReportInsight.objects.filter(user_id=b.user_id, status=ReportInsight.READY).exclude(pk=insight.pk), b,
    ).select_related('booking').order_by('-booking__report_released_at')[:2]
    return {
        'patient': {
            'age': b.patient_age,
            'sex': b.patient_gender or 'unspecified',
            **({'self_reported': _health_card(b.user)} if b.patient_type == 'SELF' else {}),
        },
        'tests_ordered': [i.item_name for i in b.items.all()],
        'collected_on': b.sample_collected_at.date().isoformat() if b.sample_collected_at else b.booking_date.isoformat(),
        'lab_notes': (b.report_notes or '')[:1000],
        'answers': [{'question': a['question'], 'answer': a['answer']} for a in insight.answers.values()],
        'previous_reports': [
            {
                'date': p.booking.report_released_at.date().isoformat() if p.booking.report_released_at else '',
                'summary': p.summary[:600],
                'abnormal': [f"{f['parameter']}: {f['value']} {f['unit']} ({f['flag']})" for f in p.findings if f['flag'] != 'NORMAL'][:15],
            }
            for p in previous
        ],
    }


def render_context(context, specialties):
    return (
        "Review the attached lab report PDF.\n\n"
        f"Patient context (JSON):\n{json.dumps(context, default=str, ensure_ascii=False)}\n\n"
        f"Allowed specialties for recommended_specialties: {json.dumps(specialties)}"
    )


def fingerprint(insight):
    raw = json.dumps({
        'report': insight.booking.report_file_sha256 or insight.booking.report_file.name,
        'answers': insight.answers, 'prompt': PROMPT_VERSION, 'model': llm.model_name(),
    }, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


# ─────────────────────────── output validation ───────────────────────────

def _str(v, n):
    return re.sub(r'\s+', ' ', str(v or '')).strip()[:n]


def _choice(v, allowed, default):
    v = str(v or '').upper()
    return v if v in allowed else default


def _slug(v, i):
    s = re.sub(r'[^a-z0-9]+', '_', str(v or '').lower()).strip('_')[:40]
    return s or f'q{i + 1}'


def sanitize(raw, specialties, answered=None):
    """Model output → the shape we store. Unknown enums are coerced, lists capped, text trimmed."""
    answered = answered or {}
    if not isinstance(raw, dict):
        raise llm.LLMError('AI returned an unexpected structure.', retryable=True)
    findings = []
    for f in (raw.get('findings') or [])[:80]:
        if not isinstance(f, dict) or not _str(f.get('parameter'), 120):
            continue
        findings.append({
            'test': _str(f.get('test'), 120),
            'parameter': _str(f.get('parameter'), 120),
            'value': _str(f.get('value'), 60),
            'unit': _str(f.get('unit'), 40),
            'reference_range': _str(f.get('reference_range'), 80),
            'flag': _choice(f.get('flag'), FLAGS, 'NORMAL'),
            'explanation': _str(f.get('explanation'), 300),
        })
    order = {flag: i for i, flag in enumerate(['CRITICAL', 'HIGH', 'LOW', 'ABNORMAL', 'NORMAL'])}
    findings.sort(key=lambda f: order[f['flag']])

    allowed = {s.lower(): s for s in specialties}
    recommended = []
    for s in raw.get('recommended_specialties') or []:
        hit = allowed.get(_str(s, 100).lower())
        if hit and hit not in recommended:
            recommended.append(hit)

    questions, seen = [], set()
    for i, q in enumerate((raw.get('questions') or [])[:6]):
        if not isinstance(q, dict) or not _str(q.get('question'), 300):
            continue
        qid = _slug(q.get('id') or q.get('question'), i)
        if qid in seen or qid in answered:
            continue
        seen.add(qid)
        qtype = _choice(q.get('type'), QUESTION_TYPES, 'TEXT')
        options = [_str(o, 80) for o in (q.get('options') or []) if _str(o, 80)][:8]
        if qtype in ('SINGLE_CHOICE', 'MULTI_CHOICE') and len(options) < 2:
            qtype, options = 'TEXT', []
        if qtype == 'YES_NO':
            options = ['Yes', 'No']
        questions.append({
            'id': qid, 'question': _str(q.get('question'), 300), 'type': qtype, 'options': options,
            'reason': _str(q.get('reason'), 200), 'required': bool(q.get('required')),
        })

    red_flags = [_str(r, 300) for r in (raw.get('red_flags') or []) if _str(r, 300)][:8]
    overall = _choice(raw.get('overall_status'), ['NORMAL', 'ATTENTION', 'URGENT'], 'ATTENTION')
    if any(f['flag'] == 'CRITICAL' for f in findings):
        overall = 'URGENT'
        if not red_flags:
            red_flags = ['Some values are outside the critical range. Please consult a doctor today.']
    elif overall == 'NORMAL' and any(f['flag'] != 'NORMAL' for f in findings):
        overall = 'ATTENTION'

    quality = _choice(raw.get('data_quality'), ['SUFFICIENT', 'PARTIAL', 'INSUFFICIENT'], 'PARTIAL')
    if quality == 'INSUFFICIENT' and not questions:
        questions = [
            {'id': 'reason_for_test', 'question': 'Why was this test done?', 'type': 'SINGLE_CHOICE',
             'options': ['Routine check-up', 'Doctor advised', 'I have symptoms', 'Follow-up of a known condition'],
             'reason': 'Helps us explain what to look out for.', 'required': True},
            {'id': 'symptoms', 'question': 'Any symptoms right now? (e.g. tiredness, fever, pain)', 'type': 'TEXT',
             'options': [], 'reason': 'Symptoms change which values matter most.', 'required': False},
        ]

    return {
        'data_quality': quality,
        'overall_status': overall,
        'summary': _str(raw.get('summary'), 1500),
        'findings': findings,
        'red_flags': red_flags,
        'suggestions': [
            {
                'category': _choice(s.get('category'), SUGGESTION_CATEGORIES, 'OTHER'),
                'title': _str(s.get('title'), 120),
                'detail': _str(s.get('detail'), 500),
                'priority': _choice(s.get('priority'), ['LOW', 'MEDIUM', 'HIGH'], 'MEDIUM'),
            }
            for s in (raw.get('suggestions') or [])[:10] if isinstance(s, dict) and _str(s.get('title'), 120)
        ],
        'recommended_specialties': recommended[:3],
        'follow_up_tests': [_str(t, 120) for t in (raw.get('follow_up_tests') or []) if _str(t, 120)][:6],
        'questions': questions[:4],
        'doctor_brief': _str(raw.get('doctor_brief'), 1200),
    }


# ─────────────────────────── patient answers ───────────────────────────

def validate_answer(q, value):
    """Return the cleaned answer, or raise InsightError."""
    label = q['question']
    if value in (None, '', []):
        if q['required']:
            raise InsightError(f'Please answer: {label}')
        return None
    t = q['type']
    if t == 'YES_NO':
        v = str(value).strip().capitalize()
        if v not in ('Yes', 'No'):
            raise InsightError(f'Answer Yes or No: {label}')
        return v
    if t == 'SINGLE_CHOICE':
        if value not in q['options']:
            raise InsightError(f'Pick one of the options: {label}')
        return value
    if t == 'MULTI_CHOICE':
        vals = value if isinstance(value, list) else [value]
        if not vals or any(v not in q['options'] for v in vals):
            raise InsightError(f'Pick from the options: {label}')
        return list(dict.fromkeys(vals))
    if t == 'NUMBER':
        try:
            n = float(value)
        except (TypeError, ValueError):
            raise InsightError(f'Enter a number: {label}')
        if n != n or abs(n) > 1e6:
            raise InsightError(f'Enter a valid number: {label}')
        return n
    return _str(value, 500)


def submit_answers(insight, answers):
    """Store validated answers and queue a refined review. Raises InsightError."""
    if not isinstance(answers, dict) or not answers:
        raise InsightError('Send your answers as {question_id: answer}.')
    if insight.status not in (ReportInsight.READY, ReportInsight.NEEDS_INFO):
        raise InsightError('This review is not waiting for answers right now.', code='not_answerable', status=409)
    if insight.revision >= _cfg('AI_MAX_REVISIONS', 4):
        raise InsightError('This report has already been refined the maximum number of times.', code='revision_limit', status=429)
    by_id = {q['id']: q for q in insight.questions}
    unknown = [k for k in answers if k not in by_id]
    if unknown:
        raise InsightError(f"Unknown question: {', '.join(unknown[:3])}.")
    cleaned = dict(insight.answers)
    for q in insight.questions:
        if q['id'] in answers:
            v = validate_answer(q, answers[q['id']])
            if v is not None:
                # Question text travels with the answer: the next revision asks different questions.
                cleaned[q['id']] = {'question': q['question'], 'answer': v, 'answered_at': timezone.now().isoformat()}
        elif q['required'] and q['id'] not in cleaned:
            raise InsightError(f"Please answer: {q['question']}")
    insight.answers = cleaned
    insight.attempts = 0
    insight.save(update_fields=['answers', 'attempts', 'updated_at'])
    schedule(insight)
    return insight


def public_payload(insight, audience='PATIENT'):
    """API shape. The doctor additionally gets the clinical brief and the Q&A."""
    i = insight
    base = {
        'booking_id': i.booking.booking_id,
        'status': i.status,
        'status_label': i.get_status_display(),
        'revision': i.revision,
        'generated_at': i.generated_at,
        'disclaimer': DISCLAIMER,
        'can_retry': i.status == ReportInsight.FAILED,
        'can_answer': i.status in (ReportInsight.READY, ReportInsight.NEEDS_INFO) and bool(i.questions)
        and i.revision < _cfg('AI_MAX_REVISIONS', 4),
    }
    if i.revision == 0 and i.status != ReportInsight.READY:
        return base
    base.update({
        'data_quality': i.data_quality,
        'overall_status': i.overall_status,
        'summary': i.summary,
        'findings': i.findings,
        'abnormal_count': sum(1 for f in i.findings if f['flag'] != 'NORMAL'),
        'red_flags': i.red_flags,
        'suggestions': i.suggestions,
        'recommended_specialties': i.recommended_specialties,
        'follow_up_tests': i.follow_up_tests,
        'questions': [q for q in i.questions if q['id'] not in i.answers],
        'answered': [{'id': k, 'question': a['question'], 'answer': a['answer']} for k, a in i.answers.items()],
    })
    if audience == 'DOCTOR':
        base['doctor_brief'] = i.doctor_brief
    return base
