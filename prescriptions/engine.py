"""
Prescription pipeline: validate upload -> Gemini reads it -> match to catalogue -> patient confirms.

Run modes (PRESCRIPTION_RUN_MODE): thread (default; the upload returns at once and the client
polls), sync (tests / tiny deployments) or cron (`manage.py process_prescriptions` only). The
cron command is also the safety net for thread mode: it retries FAILED rows and rescues rows
left PROCESSING by a worker that died.
"""
import datetime as dt
import hashlib
import io
import logging
import threading
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from diagnostics import dedupe
from diagnostics.models import DiagnosticTest

from . import gemini
from .matching import Matcher
from medications.models import TIMING_LABELS, Medication, format_dose

from .models import Prescription, PrescriptionItem, PrescriptionMedicine, TestAlias
from .prompts import (
    FORMS, FREQUENCIES, KINDS, LEGIBILITY, PROMPT_VERSION, SCHEMA, SYSTEM, TIMINGS, USER_TEXT,
)

logger = logging.getLogger(__name__)

DISCLAIMER = (
    "Tests are read from your prescription by AI and may contain mistakes. Please check them against "
    "your prescription before booking. If in doubt, ask your doctor or our support team."
)
MAX_ITEMS = 30
CONFIDENT_MATCHES = (PrescriptionItem.MATCH_ALIAS, PrescriptionItem.MATCH_EXACT,
                     PrescriptionItem.MATCH_SHORTHAND, PrescriptionItem.MATCH_MANUAL)
IMAGE_TYPES = ('image/jpeg', 'image/png', 'image/webp')
MEDICINE_SURE = 0.8      # below this, or with no dose written, the patient is asked to check it
DOSE_SLOTS = ('morning', 'afternoon', 'night')


class PrescriptionError(Exception):
    def __init__(self, message, code='invalid', status=400):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


def _cfg(name, default):
    return getattr(settings, name, default)


# ─────────────────────────────── upload ───────────────────────────────

def sniff_type(head):
    """Content type from the file's first bytes; the client's claim is not trusted."""
    if head.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if head.startswith(b'%PDF-'):
        return 'application/pdf'
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'image/webp'
    if head[4:8] == b'ftyp' and head[8:12] in (b'heic', b'heix', b'heim', b'heis', b'hevc', b'hevx', b'mif1', b'msf1'):
        return 'image/heic'
    return None


def create_from_upload(user, upload):
    """Validate and store an upload, schedule reading. Returns (prescription, created)."""
    max_mb = _cfg('PRESCRIPTION_MAX_UPLOAD_MB', 10)
    if upload is None:
        raise PrescriptionError('Attach the prescription as `file`.', code='file_required')
    if upload.size > max_mb * 1024 * 1024:
        raise PrescriptionError(f'File is too large (max {max_mb} MB).', code='file_too_large')
    if upload.size == 0:
        raise PrescriptionError('File is empty.', code='file_empty')
    data = upload.read()
    content_type = sniff_type(data[:16])
    if not content_type:
        raise PrescriptionError('Upload a photo (JPG, PNG, WEBP, HEIC) or a PDF of the prescription.', code='file_type')
    sha = hashlib.sha256(data).hexdigest()

    # The same file twice (double tap, re-upload): reuse the first reading instead of paying again.
    existing = Prescription.objects.filter(user=user, file_sha256=sha).first()
    if existing:
        if existing.status in (Prescription.FAILED, Prescription.DISABLED):
            existing.attempts = 0
            schedule(existing)
        elif _stale_reading(existing):
            # Read by an older prompt (e.g. before medicines were extracted): read it again rather
            # than hand back the outdated result forever.
            existing.attempts = 0
            schedule(existing)
        return existing, False

    upload.seek(0)
    rx = Prescription(
        user=user, original_name=str(upload.name or '')[:255], content_type=content_type, file_size=upload.size,
        file_sha256=sha, consent_given_at=timezone.now(), status=Prescription.PROCESSING,
    )
    rx.file.save(upload.name or f'prescription.{content_type.rsplit("/", 1)[-1]}', upload, save=False)
    rx.save()
    schedule(rx)
    return rx, True


def _stale_reading(rx):
    """A finished, unconfirmed reading made by an older prompt, with nothing the patient acted on."""
    return (
        rx.status in (Prescription.READY, Prescription.NEEDS_REVIEW)
        and rx.prompt_version != PROMPT_VERSION
        and not rx.medicines.filter(added_medication__isnull=False).exists()
        and not rx.items.filter(selected_test__isnull=False).exists()
    )


# ─────────────────────────────── run ───────────────────────────────

def schedule(rx):
    rx.status = Prescription.PROCESSING
    rx.started_at = None
    rx.save(update_fields=['status', 'started_at', 'attempts', 'updated_at'])
    mode = _cfg('PRESCRIPTION_RUN_MODE', 'thread')
    if mode == 'sync':
        transaction.on_commit(lambda: run(rx.pk))
    elif mode == 'thread':
        transaction.on_commit(lambda: _spawn(rx.pk))


def _spawn(rx_id):
    def target():
        try:
            run(rx_id)
        finally:
            close_old_connections()
    threading.Thread(target=target, name=f'prescription-{rx_id}', daemon=True).start()


def _claim(rx_id):
    """Atomically take a runnable prescription (PROCESSING not yet started or stale, or FAILED)."""
    stale = timezone.now() - timedelta(minutes=_cfg('PRESCRIPTION_STALE_MINUTES', 5))
    with transaction.atomic():
        rx = Prescription.objects.select_for_update().filter(pk=rx_id).first()
        if rx is None or rx.status not in Prescription.RUNNABLE:
            return None
        if rx.status == Prescription.PROCESSING and rx.started_at and rx.started_at > stale:
            return None   # another worker has it
        if rx.status == Prescription.FAILED and rx.attempts >= _cfg('PRESCRIPTION_MAX_ATTEMPTS', 3):
            return None
        rx.status = Prescription.PROCESSING
        rx.started_at = timezone.now()
        rx.attempts += 1
        rx.save(update_fields=['status', 'started_at', 'attempts', 'updated_at'])
        return rx


def run(rx_id):
    """Read one prescription. Safe to call repeatedly / concurrently."""
    rx = _claim(rx_id)
    if rx is None:
        return None
    if not gemini.is_configured():
        return _set(rx, status=Prescription.DISABLED, last_error='Gemini is not configured.')
    try:
        data, mime = _model_input(rx)
        raw, meta = gemini.generate_json(SYSTEM, [gemini.file_part(data, mime), gemini.text_part(USER_TEXT)], SCHEMA)
        result = sanitize(raw)
        with transaction.atomic():
            apply_result(rx, result, meta)
    except gemini.GeminiError as exc:
        return _fail(rx, exc.message, final=not exc.retryable)
    except Exception as exc:  # never leave a row stuck in PROCESSING
        logger.exception('Prescription %s crashed', rx_id)
        return _fail(rx, f'Unexpected error: {exc.__class__.__name__}')
    return rx


def _set(rx, **fields):
    for k, v in fields.items():
        setattr(rx, k, v)
    rx.save()
    return rx


def _fail(rx, message, final=False):
    attempts = _cfg('PRESCRIPTION_MAX_ATTEMPTS', 3) if final else rx.attempts
    logger.warning('Prescription %s failed (attempt %s): %s', rx.pk, rx.attempts, message)
    return _set(rx, status=Prescription.FAILED, last_error=message[:500], attempts=attempts)


def _model_input(rx):
    """File bytes for the model. Photos are upright-rotated and capped at 2048 px: phone
    cameras shoot 12 MP+, which costs tokens and reads no better."""
    with rx.file.open('rb') as fh:
        data = fh.read()
    if rx.content_type not in IMAGE_TYPES:
        return data, rx.content_type
    try:
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        max_px = _cfg('PRESCRIPTION_MAX_IMAGE_PX', 2048)
        if max(img.size) <= max_px and rx.content_type == 'image/jpeg':
            return data, rx.content_type
        img.thumbnail((max_px, max_px))
        out = io.BytesIO()
        img.convert('RGB').save(out, 'JPEG', quality=88)
        return out.getvalue(), 'image/jpeg'
    except Exception:   # unreadable by Pillow: let the model try the original
        return data, rx.content_type


# ─────────────────────────────── result ───────────────────────────────

def _str(v, n):
    return str(v or '').strip()[:n]


def _date(v):
    try:
        d = dt.date.fromisoformat(str(v or '').strip()[:10])
    except ValueError:
        return None
    today = timezone.localdate()
    return d if dt.date(today.year - 5, 1, 1) <= d <= today + timedelta(days=1) else None


def sanitize(raw):
    """Model output -> trusted shapes. Anything malformed is dropped, not guessed."""
    is_rx = raw.get('is_prescription') is True
    raw_tests = raw.get('tests') if is_rx and isinstance(raw.get('tests'), list) else []
    tests, seen = [], set()
    for t in raw_tests[:MAX_ITEMS]:
        if not isinstance(t, dict):
            continue
        raw_text = _str(t.get('raw_text'), 200)
        name = _str(t.get('name'), 200) or raw_text
        key = dedupe.normalize(name)
        if not name or not key or key in seen:
            continue
        seen.add(key)
        try:
            conf = min(max(float(t.get('confidence')), 0.0), 1.0)
        except (TypeError, ValueError):
            conf = 0.5
        alts = [_str(a, 100) for a in (t.get('alt_names') or []) if isinstance(a, str) and a.strip()][:3]
        tests.append({
            'raw_text': raw_text or name, 'name': name, 'alt_names': alts,
            'kind': t.get('kind') if t.get('kind') in KINDS else 'LAB', 'read_confidence': round(conf, 2),
        })
    legibility = raw.get('legibility') if raw.get('legibility') in LEGIBILITY else 'PARTIAL'
    return {
        'is_prescription': is_rx, 'legibility': legibility, 'prescription_date': _date(raw.get('prescription_date')),
        'note': _str(raw.get('note'), 300), 'tests': tests,
        'medicines': sanitize_medicines(raw.get('medicines') if is_rx else None),
    }


def _conf(v):
    try:
        return round(min(max(float(v), 0.0), 1.0), 2)
    except (TypeError, ValueError):
        return 0.5


def _dose(v):
    """Units per time of day, rounded to a quarter tablet; None if absent or implausible."""
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return None
    if not d.is_finite() or d < 0 or d > 10:
        return None
    return ((d * 4).to_integral_value() / 4).quantize(Decimal('0.01'))


def _int(v, lo, hi):
    try:
        i = int(v)
    except (TypeError, ValueError):
        return None
    return i if lo <= i <= hi else None


def sanitize_medicines(raw_meds):
    meds, seen = [], set()
    for m in (raw_meds if isinstance(raw_meds, list) else [])[:MAX_ITEMS]:
        if not isinstance(m, dict):
            continue
        raw_text = _str(m.get('raw_text'), 200)
        name = _str(m.get('name'), 120) or raw_text[:120]
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        doses = {k: _dose(m.get(k)) for k in DOSE_SLOTS}
        if not any(doses.values()):
            doses = dict.fromkeys(DOSE_SLOTS)          # "0-0-0" means nothing was written
        meds.append({
            'raw_text': raw_text or name, 'name': name, 'generic_name': _str(m.get('generic_name'), 120),
            'form': m.get('form') if m.get('form') in FORMS else 'OTHER', 'strength': _str(m.get('strength'), 40),
            **{f'dose_{k}': v for k, v in doses.items()},
            'frequency': m.get('frequency') if m.get('frequency') in FREQUENCIES else 'DAILY',
            'timing': m.get('timing') if m.get('timing') in TIMINGS else 'UNKNOWN',
            'instructions': _str(m.get('instructions'), 200),
            'duration_days': _int(m.get('duration_days'), 1, 3650), 'quantity': _int(m.get('quantity'), 1, 1000),
            'read_confidence': _conf(m.get('confidence')),
        })
    return meds


def apply_result(rx, result, meta):
    min_conf = _cfg('PRESCRIPTION_AUTOSELECT_CONFIDENCE', 0.7)
    matcher = Matcher()
    rx.items.all().delete()
    items = []
    for pos, t in enumerate(result['tests']):
        m = matcher.match([t['name'], *t['alt_names'], t['raw_text']])
        items.append(PrescriptionItem(
            prescription=rx, position=pos, raw_text=t['raw_text'], name=t['name'], alt_names=t['alt_names'],
            kind=t['kind'], read_confidence=t['read_confidence'], match_type=m.match_type,
            matched_test_id=m.test_id, alternative_ids=m.alternative_ids,
            preselected=bool(m.test_id) and m.match_type in CONFIDENT_MATCHES and t['read_confidence'] >= min_conf,
        ))
    PrescriptionItem.objects.bulk_create(items)
    rx.medicines.all().delete()
    PrescriptionMedicine.objects.bulk_create(
        PrescriptionMedicine(prescription=rx, position=pos, **m) for pos, m in enumerate(result.get('medicines', [])))

    if items:
        clean = result['is_prescription'] and result['legibility'] != 'POOR' and all(i.preselected for i in items)
    else:
        # A clearly read prescription that orders no tests (medicines only) is a result, not a review case.
        clean = result['is_prescription'] and result['legibility'] == 'GOOD'
    _set(
        rx, status=Prescription.READY if clean else Prescription.NEEDS_REVIEW,
        is_prescription=result['is_prescription'], legibility=result['legibility'],
        prescription_date=result['prescription_date'], note=result['note'],
        model_name=str(meta.get('model', ''))[:80], prompt_version=PROMPT_VERSION, usage=meta.get('usage') or {},
        last_error='', processed_at=timezone.now(),
    )


# ─────────────────────────────── patient / admin actions ───────────────────────────────

def _bookable(test_ids):
    return {t.id: t for t in DiagnosticTest.objects.filter(id__in=test_ids, is_available=True, merged_into__isnull=True)}


def confirm(rx, selections=None):
    """
    The patient's final choice. `selections` = [{item_id, test_id}], test_id may be any bookable
    test (an alternative, or one they searched for). None = accept the preselected matches.
    Returns the DiagnosticTests to add to the cart.
    """
    if rx.status not in Prescription.CONFIRMABLE:
        raise PrescriptionError('This prescription is not ready yet.', code='not_ready', status=409)
    items = {i.id: i for i in rx.items.all()}
    if selections is None:
        chosen = {i.id: i.matched_test_id for i in items.values() if i.preselected and i.matched_test_id}
    else:
        if not isinstance(selections, list):
            raise PrescriptionError('`selections` must be a list of {item_id, test_id}.', code='invalid_selections')
        chosen = {}
        for s in selections:
            try:
                item_id, test_id = int(s['item_id']), int(s['test_id'])
            except (TypeError, KeyError, ValueError):
                raise PrescriptionError('Each selection needs a numeric item_id and test_id.', code='invalid_selections')
            if item_id not in items:
                raise PrescriptionError(f'Item {item_id} is not on this prescription.', code='invalid_selections')
            chosen[item_id] = test_id
    if not chosen:
        raise PrescriptionError('Select at least one test.', code='nothing_selected')
    tests = _bookable(set(chosen.values()))
    gone = sorted(set(chosen.values()) - set(tests))
    if gone:
        raise PrescriptionError('Some selected tests are no longer available.', code='test_unavailable', status=409)

    with transaction.atomic():
        for item in items.values():
            item.selected_test_id = chosen.get(item.id)
        PrescriptionItem.objects.bulk_update(items.values(), ['selected_test'])
        _set(rx, status=Prescription.CONFIRMED, confirmed_at=timezone.now())
    return [tests[i] for i in dict.fromkeys(chosen.values())]


def admin_set_item(item, test_id, *, remember=False, admin=None):
    """An admin fixes one match. remember=True teaches the spelling so it maps by itself next time."""
    test = None
    if test_id is not None:
        test = _bookable([test_id]).get(test_id)
        if test is None:
            raise PrescriptionError('Test not found or not available.', code='test_unavailable')
    item.matched_test = test
    item.match_type = PrescriptionItem.MATCH_MANUAL if test else PrescriptionItem.MATCH_NONE
    item.preselected = bool(test)
    item.reviewed = True
    item.save(update_fields=['matched_test', 'match_type', 'preselected', 'reviewed'])
    if remember and test:
        for spelling in {item.raw_text, item.name}:
            key = dedupe.normalize(spelling)
            if key:
                TestAlias.objects.update_or_create(
                    alias_key=key[:200], defaults={'alias_text': spelling[:200], 'test': test, 'created_by': admin})
    return item


def add_medicines(rx, medicine_ids):
    """
    The patient ticked these medicines: copy them to their medicine list (once each). The course starts
    on the prescription date when it is recent, else today (an old slip is usually being started now).
    """
    if rx.status not in Prescription.CONFIRMABLE:
        raise PrescriptionError('This prescription is not ready yet.', code='not_ready', status=409)
    if not isinstance(medicine_ids, list) or not medicine_ids:
        raise PrescriptionError('Select at least one medicine.', code='nothing_selected')
    try:
        ids = list(dict.fromkeys(int(i) for i in medicine_ids))
    except (TypeError, ValueError):
        raise PrescriptionError('medicine_ids must be numbers.', code='invalid_selections')
    found = {m.id: m for m in rx.medicines.select_related('added_medication').filter(id__in=ids)}
    if len(found) != len(ids):
        raise PrescriptionError('Some medicines are not on this prescription.', code='invalid_selections')

    today = timezone.localdate()
    recent = rx.prescription_date and today - timedelta(days=3) <= rx.prescription_date <= today
    start = rx.prescription_date if recent else today
    out = []
    with transaction.atomic():
        for mid in ids:
            pm = found[mid]
            if pm.added_medication is not None:      # already added: don't duplicate
                out.append(pm.added_medication)
                continue
            med = Medication.objects.create(
                user=rx.user, name=pm.name, generic_name=pm.generic_name, form=pm.form, strength=pm.strength,
                dose_morning=pm.dose_morning, dose_afternoon=pm.dose_afternoon, dose_night=pm.dose_night,
                frequency=pm.frequency, timing=pm.timing, instructions=pm.instructions,
                start_date=start, end_date=Medication.end_for(start, pm.duration_days), quantity=pm.quantity,
                source=Medication.SOURCE_PRESCRIPTION, prescription=rx,
            )
            pm.added_medication = med
            pm.save(update_fields=['added_medication'])
            out.append(med)
    return out


def mark_reviewed(rx, admin):
    fields = {'reviewed_by': admin, 'reviewed_at': timezone.now()}
    if rx.status == Prescription.NEEDS_REVIEW:
        fields['status'] = Prescription.READY
    rx.items.update(reviewed=True)
    return _set(rx, **fields)


# ─────────────────────────────── payloads ───────────────────────────────

def test_brief(t):
    return {
        'id': t.id, 'name': t.name, 'code': t.code, 'price': str(t.base_price),
        'mrp': str(t.mrp) if t.mrp is not None else None, 'sample_type': t.sample_type,
        'fasting_required': t.fasting_required, 'fasting_duration_hours': t.fasting_duration_hours,
        'preparation': t.preparation_instructions,
    }


def _message(rx, items):
    s = rx.status
    if s == Prescription.PROCESSING:
        return 'Reading your prescription…'
    if s == Prescription.DISABLED:
        return 'Prescription reading is not available right now. Please search for your tests.'
    if s == Prescription.FAILED:
        if rx.attempts < _cfg('PRESCRIPTION_MAX_ATTEMPTS', 3):
            return 'We could not read it just now and will try again shortly.'
        # FAILED is always our side (AI provider error, quota, timeout): a blurry photo comes back
        # NEEDS_REVIEW with legibility POOR instead, so don't blame the patient's photo here.
        return 'Prescription reading is having trouble right now. Please try again in a few minutes or search for your tests.'
    if s == Prescription.CONFIRMED:
        return 'Tests added to your cart.'
    if rx.is_prescription is False:
        return 'This does not look like a prescription. Please upload a clear photo of it.'
    if not items:
        if s == Prescription.READY:
            n = rx.medicines.count()
            if n:
                return (f'No tests are prescribed here. We found {n} medicine{"s" if n != 1 else ""} '
                        'you can add to your medicine list.')
            return 'No tests are prescribed here, so there is nothing to book. You can still search tests or talk to a doctor.'
        if rx.legibility == 'POOR':
            return ('This is hard to read and we could not find any tests on it. '
                    'A clearer photo will help; our team will check it too.')
        n = rx.medicines.count()
        if n:
            return (f'No tests are prescribed here. We found {n} medicine{"s" if n != 1 else ""} '
                    'you can add to your medicine list; please check them against the prescription.')
        return 'We could not find any tests on this prescription, so there is nothing to book. Our team will check it too.'
    picked = sum(1 for i in items if i.preselected)
    if s == Prescription.READY:
        return f'We found {len(items)} test{"s" if len(items) != 1 else ""}. Please check them before adding to cart.'
    if rx.legibility == 'POOR':
        return 'Parts of this prescription are hard to read. Please check the tests below; our team will review it too.'
    return f'We matched {picked} of {len(items)} tests. Please check the rest below; our team will review them too.'


def payload(rx, audience='PATIENT'):
    items = list(rx.items.all())
    ids = set()
    for i in items:
        ids.update(filter(None, [i.matched_test_id, i.selected_test_id, *i.alternative_ids]))
    tests = {t.id: t for t in DiagnosticTest.objects.filter(id__in=ids)}

    def brief(tid):
        t = tests.get(tid)
        return test_brief(t) if t and t.is_available and not t.merged_into_id else None

    out_items = [{
        'id': i.id, 'raw_text': i.raw_text, 'name': i.name, 'kind': i.kind, 'read_confidence': i.read_confidence,
        'match_type': i.match_type, 'test': brief(i.matched_test_id),
        'alternatives': [b for b in map(brief, i.alternative_ids) if b],
        'preselected': i.preselected and brief(i.matched_test_id) is not None,
        'selected_test_id': i.selected_test_id, 'needs_review': i.needs_review,
    } for i in items]
    data = {
        'id': rx.id, 'status': rx.status, 'status_label': rx.get_status_display(), 'message': _message(rx, items),
        'is_prescription': rx.is_prescription, 'legibility': rx.legibility or None,
        'prescription_date': rx.prescription_date, 'note': rx.note or None,
        'file_name': rx.original_name, 'content_type': rx.content_type,
        'items': out_items,
        'preselected_test_ids': list(dict.fromkeys(i['test']['id'] for i in out_items if i['preselected'])),
        'medicines': [medicine_payload(m) for m in rx.medicines.all()],
        'created_at': rx.created_at, 'processed_at': rx.processed_at, 'confirmed_at': rx.confirmed_at,
        'disclaimer': DISCLAIMER,
    }
    if audience == 'ADMIN':
        data.update({
            'user': {'id': rx.user_id, 'phone_number': getattr(rx.user, 'phone_number', '')},
            'attempts': rx.attempts, 'last_error': rx.last_error, 'model_name': rx.model_name,
            'prompt_version': rx.prompt_version, 'usage': rx.usage,
            'reviewed_by': rx.reviewed_by_id, 'reviewed_at': rx.reviewed_at,
        })
        for raw, item in zip(items, out_items):
            item['alt_names'] = raw.alt_names
    return data


def medicine_payload(m):
    doses = {k: getattr(m, f'dose_{k}') for k in DOSE_SLOTS}
    has_dose = any(v is not None for v in doses.values())
    return {
        'id': m.id, 'raw_text': m.raw_text, 'name': m.name, 'generic_name': m.generic_name or None, 'form': m.form,
        'strength': m.strength or None, 'dose': {k: float(v) if v is not None else None for k, v in doses.items()},
        'dose_pattern': '-'.join(format_dose(v) for v in doses.values()) if has_dose else None,
        'frequency': m.frequency, 'timing': m.timing, 'timing_label': TIMING_LABELS.get(m.timing, ''),
        'instructions': m.instructions or None, 'duration_days': m.duration_days, 'quantity': m.quantity,
        'read_confidence': m.read_confidence,
        'needs_check': m.read_confidence < MEDICINE_SURE or not has_dose,
        'added_medication_id': m.added_medication_id,
    }
