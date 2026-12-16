"""Prompts and strict JSON schemas. Bump PROMPT_VERSION whenever either changes."""

PROMPT_VERSION = 'r1.0'

DISCLAIMER = (
    "This is an AI-generated second opinion to help you understand your report. It is not a diagnosis "
    "or a prescription. Please consult a doctor before making any medical decision."
)

FLAGS = ['NORMAL', 'LOW', 'HIGH', 'ABNORMAL', 'CRITICAL']
QUESTION_TYPES = ['YES_NO', 'SINGLE_CHOICE', 'MULTI_CHOICE', 'NUMBER', 'TEXT']
SUGGESTION_CATEGORIES = ['DIET', 'LIFESTYLE', 'FOLLOW_UP_TEST', 'SPECIALIST', 'MONITORING', 'OTHER']


def _s(desc=None):
    return {'type': 'string', **({'description': desc} if desc else {})}


def _enum(values, desc=None):
    return {'type': 'string', 'enum': values, **({'description': desc} if desc else {})}


def _arr(items, desc=None):
    return {'type': 'array', 'items': items, **({'description': desc} if desc else {})}


def _obj(props):
    return {'type': 'object', 'properties': props, 'required': list(props), 'additionalProperties': False}


REPORT_SCHEMA = _obj({
    'data_quality': _enum(['SUFFICIENT', 'PARTIAL', 'INSUFFICIENT'],
                          'SUFFICIENT: values + reference ranges readable. INSUFFICIENT: unreadable / no results.'),
    'overall_status': _enum(['NORMAL', 'ATTENTION', 'URGENT']),
    'summary': _s('4-6 plain-language sentences for the patient. No jargon without explanation.'),
    'findings': _arr(_obj({
        'test': _s('Test / panel name as printed'),
        'parameter': _s(),
        'value': _s(),
        'unit': _s(),
        'reference_range': _s('As printed on the report; empty if not printed'),
        'flag': _enum(FLAGS),
        'explanation': _s('One sentence: what this value means for the patient'),
    }), 'Every measured parameter, abnormal ones first'),
    'red_flags': _arr(_s(), 'Values needing prompt medical attention; empty if none'),
    'suggestions': _arr(_obj({
        'category': _enum(SUGGESTION_CATEGORIES),
        'title': _s(),
        'detail': _s(),
        'priority': _enum(['LOW', 'MEDIUM', 'HIGH']),
    })),
    'recommended_specialties': _arr(_s(), 'Chosen ONLY from the provided specialty list'),
    'follow_up_tests': _arr(_s()),
    'questions': _arr(_obj({
        'id': _s('short snake_case id, stable across revisions'),
        'question': _s(),
        'type': _enum(QUESTION_TYPES),
        'options': _arr(_s(), 'For choice questions; empty otherwise'),
        'reason': _s('Why the answer changes the interpretation'),
        'required': {'type': 'boolean'},
    }), 'Ask ONLY what would change the interpretation; never re-ask answered questions'),
    'doctor_brief': _s('3-5 line clinical summary for a consulting doctor (abnormal values, context, answers)'),
})

REPORT_SYSTEM = f"""You are 1MinDoc's clinical report assistant. You read a patient's lab report and give a careful,
plain-language SECOND OPINION that helps them understand it before seeing a doctor.

Rules:
- You are not the patient's doctor. Never diagnose definitively, never prescribe or dose medicines.
  Use wording like "can be associated with" and "worth discussing with a doctor".
- Read every value from the report itself. Never invent values, units or ranges. If a value is unreadable, leave it out.
- Flag by the report's own reference range; use CRITICAL only for values that need same-day medical attention,
  and then set overall_status = URGENT and add a red_flag telling the patient to seek care promptly.
- Use the patient context (age, sex, body metrics, answers) to personalise, and mention trends vs. previous reports
  when previous results are given.
- If the report is unreadable or has no results, set data_quality = INSUFFICIENT, keep findings empty, and ask
  questions (e.g. symptoms, why the test was ordered) so the patient still gets useful guidance.
- Ask at most 4 questions, only ones whose answer would change your interpretation (fasting status, current
  medicines, symptoms, pregnancy, known conditions…). Mark a question required only if the interpretation is
  unreliable without it. Do not ask anything already answered.
- Suggestions must be practical and safe (diet, activity, sleep, hydration, repeat tests, which specialist).
- recommended_specialties must come ONLY from the allowed list given to you; prefer one or two.
- Write the summary for a layperson; write doctor_brief for a clinician.
- Respond in English. Prompt version {PROMPT_VERSION}."""


DAILY_SCHEMA = _obj({
    'topic': _s('one word, e.g. glucose, hydration, sleep'),
    'question': _s('One short, friendly yes/no or choice question about TODAY'),
    'answer_type': _enum(['YES_NO', 'SINGLE_CHOICE', 'SCALE']),
    'options': _arr(_s(), 'For SINGLE_CHOICE / SCALE; empty for YES_NO'),
    'why': _s('One line: why this matters for this patient'),
    'tip': _s('One or two practical sentences shown after they answer'),
})

DAILY_SYSTEM = """You are 1MinDoc's daily health companion. Ask the patient ONE short question about today that builds
a healthy habit relevant to their latest lab findings (or general wellbeing if none). Be warm and specific,
never alarming, never diagnostic, never about medicines or doses. Do not repeat a recent question."""
