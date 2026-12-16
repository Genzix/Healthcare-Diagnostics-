"""
1MinDoc daily check-in: one short question a day, tied to the patient's latest findings.

Questions come from the AI (consented patient + key configured) or, always available as a
fallback, from a curated bank keyed by topic. Topics are picked from the abnormal findings of
the patient's latest reviewed report; topics asked in the last few days are skipped so the
questions rotate.
"""
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import llm
from .engine import has_consent
from .models import AIPreference, DailyCheckIn, ReportInsight
from .prompts import DAILY_SCHEMA, DAILY_SYSTEM

logger = logging.getLogger(__name__)

YES_NO = ['Yes', 'No']

# topic → (keywords matched against abnormal finding names, [question variants])
BANK = {
    'glucose': (r'glucose|hba1c|sugar|insulin', [
        ('Did you avoid sugary drinks and sweets today?', 'YES_NO', YES_NO,
         'Your sugar markers were outside range; small daily swaps add up.',
         'Swap juice and soft drinks for water, buttermilk or lemon water. Pair carbs with protein to slow sugar spikes.'),
        ('Did you take a 10-minute walk after a meal today?', 'YES_NO', YES_NO,
         'A short walk after meals helps your body use blood sugar.',
         'Even 10 minutes of walking after lunch or dinner can noticeably lower the sugar spike that follows.'),
    ]),
    'lipids': (r'cholesterol|ldl|hdl|triglycer|lipid|vldl', [
        ('How many servings of fried or oily food did you eat today?', 'SINGLE_CHOICE', ['None', '1', '2', '3 or more'],
         'Your lipid profile had values outside range.',
         'Try steaming, grilling or air-frying, and add a handful of nuts or oats — they help improve cholesterol.'),
        ('Did you get 30 minutes of activity today?', 'YES_NO', YES_NO,
         'Regular activity raises good (HDL) cholesterol.',
         'Brisk walking, cycling or dancing for 30 minutes on most days helps your heart and cholesterol.'),
    ]),
    'vitamin_d': (r'vitamin\s*d|25.?oh|calcidiol', [
        ('Did you get 15–20 minutes of morning sunlight today?', 'YES_NO', YES_NO,
         'Your vitamin D was low; sunlight is the body’s main source.',
         'Morning sun on arms and face for 15–20 minutes, a few times a week, helps — ask a doctor about supplements.'),
    ]),
    'vitamin_b12': (r'b12|cobalamin', [
        ('Did you have milk, curd, eggs or paneer today?', 'YES_NO', YES_NO,
         'Your B12 was low; these foods are good sources.',
         'Dairy and eggs are the easiest B12 sources for vegetarians. Ask a doctor whether you need supplements.'),
    ]),
    'iron': (r'h(a)?emoglobin|\bhb\b|ferritin|iron|rbc|mcv|hematocrit|pcv', [
        ('Did you eat an iron-rich food today (greens, dates, jaggery, lentils, meat)?', 'YES_NO', YES_NO,
         'Your blood count suggested low iron or haemoglobin.',
         'Pair iron-rich food with vitamin C (lemon, amla, orange) and avoid tea or coffee right after meals.'),
        ('How is your energy level today?', 'SCALE', ['Very low', 'Low', 'Okay', 'Good', 'Great'],
         'Tiredness is a common sign when haemoglobin is low.',
         'If tiredness, breathlessness or dizziness persist, please consult a doctor.'),
    ]),
    'thyroid': (r'tsh|t3|t4|thyro', [
        ('Did you take your thyroid medicine on an empty stomach today (if prescribed)?', 'SINGLE_CHOICE',
         ['Yes', 'No', 'Not prescribed'],
         'Thyroid values were outside range; timing affects how well medicine works.',
         'Thyroid tablets work best with water 30–60 minutes before breakfast. Never change the dose without your doctor.'),
    ]),
    'kidney': (r'creatinine|urea|bun|egfr|uric', [
        ('Did you drink at least 8 glasses of water today?', 'YES_NO', YES_NO,
         'Your kidney markers were outside range; hydration matters.',
         'Spread water through the day. If you have a kidney condition, follow your doctor’s fluid advice instead.'),
    ]),
    'liver': (r'sgpt|sgot|alt\b|ast\b|bilirubin|alkaline phosphatase|ggt|liver', [
        ('Did you avoid alcohol and fried food today?', 'YES_NO', YES_NO,
         'Your liver enzymes were outside range.',
         'Giving your liver a break from alcohol and oily food, and keeping a healthy weight, helps enzymes settle.'),
    ]),
}

GENERAL = [
    ('sleep', 'How many hours did you sleep last night?', 'SINGLE_CHOICE', ['Under 5', '5–6', '6–7', '7–8', 'Over 8'],
     'Sleep affects sugar, blood pressure and mood.',
     'Most adults need 7–8 hours. A fixed bedtime and no screens for 30 minutes before bed help.'),
    ('hydration', 'Did you drink at least 8 glasses of water today?', 'YES_NO', YES_NO,
     'Staying hydrated supports your kidneys and energy.',
     'Keep a bottle nearby and sip through the day; more in hot weather or after exercise.'),
    ('activity', 'Did you walk or exercise for 30 minutes today?', 'YES_NO', YES_NO,
     '30 minutes a day lowers the risk of most lifestyle diseases.',
     'Split it up if needed — three 10-minute walks count too.'),
    ('mood', 'How are you feeling today?', 'SCALE', ['Very low', 'Low', 'Okay', 'Good', 'Great'],
     'How you feel is part of your health.',
     'If you have felt low for two weeks or more, talking to a doctor or someone you trust can really help.'),
    ('diet', 'Did you eat at least two servings of fruit or vegetables today?', 'YES_NO', YES_NO,
     'Fibre and vitamins from produce protect your heart and gut.',
     'Add a fruit to breakfast and a vegetable to every main meal.'),
]

RECENT_DAYS = 4


def today():
    from partners.models import business_today
    return business_today()


def latest_insight(user):
    return (ReportInsight.objects.filter(user=user, status=ReportInsight.READY)
            .select_related('booking').order_by('-generated_at').first())


def _topics_for(insight):
    if not insight:
        return []
    names = ' '.join(f"{f['test']} {f['parameter']}".lower() for f in insight.findings if f['flag'] != 'NORMAL')
    return [t for t, (rx, _) in BANK.items() if re.search(rx, names)]


def _recent(user, day):
    rows = DailyCheckIn.objects.filter(user=user, date__gte=day - timedelta(days=RECENT_DAYS), date__lt=day)
    return list(rows.values_list('topic', 'question'))


def _rule_question(user, day, insight):
    recent = _recent(user, day)
    recent_topics = {t for t, _ in recent}
    recent_q = {q for _, q in recent}
    candidates = []
    for topic in _topics_for(insight):
        for q in BANK[topic][1]:
            candidates.append((topic, *q))
    candidates += list(GENERAL)
    fresh = [c for c in candidates if c[0] not in recent_topics and c[1] not in recent_q] or \
            [c for c in candidates if c[1] not in recent_q] or candidates
    from_report = [c for c in fresh if c[0] in BANK]
    general = [c for c in fresh if c[0] not in BANK] or [c for c in candidates if c[0] not in BANK]
    # The patient's own findings drive two days out of three; general wellbeing fills the rest.
    n = day.toordinal()
    pick = from_report[n % len(from_report)] if from_report and n % 3 else general[n % len(general)]
    topic, question, qtype, options, why, tip = pick
    return {'topic': topic, 'question': question, 'answer_type': qtype, 'options': options, 'why': why,
            'tip': tip, 'source': DailyCheckIn.SOURCE_RULES}


def _ai_question(user, day, insight):
    recent = [q for _, q in _recent(user, day)]
    context = {
        'latest_report_summary': insight.summary[:500] if insight else '',
        'abnormal_findings': [f"{f['parameter']} {f['value']} {f['unit']} ({f['flag']})"
                              for f in (insight.findings if insight else []) if f['flag'] != 'NORMAL'][:10],
        'recent_questions_do_not_repeat': recent,
    }
    data, _ = llm.complete_json(DAILY_SYSTEM, f'Context: {context}', 'daily_checkin', DAILY_SCHEMA,
                                max_tokens=400, temperature=0.6, retries=0)
    qtype = data.get('answer_type') if data.get('answer_type') in ('YES_NO', 'SINGLE_CHOICE', 'SCALE') else 'YES_NO'
    options = YES_NO if qtype == 'YES_NO' else [str(o)[:60] for o in (data.get('options') or [])][:6]
    if qtype != 'YES_NO' and len(options) < 2:
        qtype, options = 'YES_NO', YES_NO
    question = str(data.get('question') or '').strip()[:300]
    if not question or question in recent:
        raise llm.LLMError('AI repeated or omitted the question.')
    return {
        'topic': re.sub(r'[^a-z_]', '', str(data.get('topic') or 'general').lower())[:40] or 'general',
        'question': question, 'answer_type': qtype, 'options': options,
        'why': str(data.get('why') or '')[:300], 'tip': str(data.get('tip') or '')[:600],
        'source': DailyCheckIn.SOURCE_AI,
    }


def todays_checkin(user, day=None):
    """Today's question for the user, created on first request (one AI call per user per day, at most)."""
    day = day or today()
    existing = DailyCheckIn.objects.filter(user=user, date=day).first()
    if existing:
        return existing
    insight = latest_insight(user)
    fields = None
    if has_consent(user) and llm.is_configured() and getattr(settings, 'AI_DAILY_USE_AI', True):
        try:
            fields = _ai_question(user, day, insight)
        except llm.LLMError as exc:
            logger.info('Daily AI question fell back to rules for user %s: %s', user.pk, exc.message)
    fields = fields or _rule_question(user, day, insight)
    try:
        with transaction.atomic():
            return DailyCheckIn.objects.create(user=user, date=day, related_insight=insight, **fields)
    except IntegrityError:  # two tabs asked at once
        return DailyCheckIn.objects.get(user=user, date=day)


def answer_checkin(checkin, value):
    if checkin.answered_at:
        raise ValueError('You have already answered today’s question.')
    if checkin.answer_type in ('YES_NO', 'SINGLE_CHOICE', 'SCALE'):
        if value not in checkin.options:
            raise ValueError('Please pick one of the options.')
    elif checkin.answer_type == 'NUMBER':
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError('Please enter a number.')
    else:
        value = str(value or '').strip()[:300]
        if not value:
            raise ValueError('Please type an answer.')
    checkin.answer = value
    checkin.answered_at = timezone.now()
    checkin.save(update_fields=['answer', 'answered_at'])
    return checkin


def streak(user, day=None):
    """Consecutive answered days ending today (or yesterday, if today is still open)."""
    day = day or today()
    answered = set(DailyCheckIn.objects.filter(user=user, answered_at__isnull=False,
                                               date__gte=day - timedelta(days=365)).values_list('date', flat=True))
    cur = day if day in answered else day - timedelta(days=1)
    n = 0
    while cur in answered:
        n += 1
        cur -= timedelta(days=1)
    return n


def users_for_daily_push():
    """Patients who want the daily question: opted in, or simply have a released report (default on)."""
    from django.contrib.auth import get_user_model
    User = get_user_model()
    off = AIPreference.objects.filter(daily_checkin_enabled=False).values('user_id')
    return User.objects.filter(is_active=True, role='PATIENT').exclude(pk__in=off).filter(bookings__isnull=False).distinct()
