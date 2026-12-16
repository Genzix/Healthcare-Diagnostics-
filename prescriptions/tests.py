import io
import shutil
import tempfile
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from diagnostics.models import Category, DiagnosticTest

from medications.models import local_today

from . import engine, gemini
from .matching import Matcher
from .models import Prescription, PrescriptionItem, TestAlias

User = get_user_model()
MEDIA = tempfile.mkdtemp(prefix='prescriptions-test-')


def jpeg(size=(40, 30), color='white'):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'JPEG')
    return buf.getvalue()


def upload(data=None, name='rx.jpg'):
    return SimpleUploadedFile(name, data if data is not None else jpeg(), content_type='image/jpeg')


def reading(*tests, is_rx=True, legibility='GOOD', medicines=(), date='2026-12-10'):
    return {
        'is_prescription': is_rx, 'legibility': legibility, 'prescription_date': date, 'note': None,
        'tests': [{'raw_text': raw, 'name': name, 'alt_names': alts, 'kind': 'LAB', 'confidence': conf}
                  for raw, name, alts, conf in tests],
        'medicines': list(medicines),
    }


def medicine(name, morning=None, afternoon=None, night=None, conf=0.95, **kw):
    return {'raw_text': f'T {name}', 'name': name, 'generic_name': None, 'form': 'TABLET', 'strength': None,
            'morning': morning, 'afternoon': afternoon, 'night': night, 'frequency': 'DAILY', 'timing': 'AFTER_FOOD',
            'instructions': None, 'duration_days': None, 'quantity': None, 'confidence': conf, **kw}


def fake_gemini(*responses):
    calls = []
    seq = list(responses)

    def _call(system, parts, schema, **kw):
        calls.append(parts)
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, Exception):
            raise r
        return r, {'model': 'gemini-test', 'usage': {'totalTokenCount': 900}}
    return _call, calls


@override_settings(MEDIA_ROOT=MEDIA, GEMINI_API_KEY='g-test', PRESCRIPTION_RUN_MODE='sync')
class Base(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()   # upload throttle counters
        self.client = APIClient()
        self.user = User.objects.create_user(phone_number='+919811100011', first_name='Asha', gender='FEMALE',
                                             date_of_birth='1990-01-01', is_phone_verified=True)
        self.client.force_authenticate(self.user)
        cat = Category.objects.create(name='Pathology', slug='pathology')

        def mk(name, code, price='300', **kw):
            return DiagnosticTest.objects.create(name=name, code=code, category=cat, description=name,
                                                 base_price=Decimal(price), is_available=True, **kw)
        self.cbc = mk('Complete Blood Count (CBC)', 'CBC')
        self.fbs = mk('Glucose Fasting', 'GLUF', '80')
        self.pp = mk('Glucose Post Prandial', 'GLUPP', '80')
        self.thyroid = mk('Thyroid Profile', 'THY', '500')
        self.cue = mk('Complete Urine Examination', 'CUE', '150')
        self.creat = mk('Creatinine', 'CREAT', '200')
        self.hidden = mk('Vitamin D', 'VITD', '1200', )
        self.hidden.is_available = False
        self.hidden.save()

    def post(self, data=None, consent='true', **extra):
        body = {'file': upload(data), **({'consent': consent} if consent is not None else {}), **extra}
        return self.client.post('/api/prescriptions/', body, format='multipart')

    def read_with(self, *responses, data=None):
        call, calls = fake_gemini(*responses)
        with mock.patch.object(gemini, 'generate_json', call), self.captureOnCommitCallbacks(execute=True):
            res = self.post(data)
        self.assertIn(res.status_code, (200, 201), res.content)
        return self.client.get(f"/api/prescriptions/{res.json()['prescription']['id']}/").json()['prescription'], calls


class UploadTests(Base):
    def test_consent_required(self):
        res = self.post(consent=None)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()['code'], 'consent_required')
        self.assertFalse(Prescription.objects.exists())

    def test_rejects_non_image(self):
        res = self.post(b'MZ\x90\x00 definitely not a photo')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()['code'], 'file_type')

    @override_settings(PRESCRIPTION_MAX_UPLOAD_MB=0)
    def test_rejects_large_file(self):
        self.assertEqual(self.post().json()['code'], 'file_too_large')

    def test_requires_login(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.post().status_code, 401)

    def test_same_file_twice_reads_once(self):
        data = jpeg(color='red')
        rx, calls = self.read_with(reading(('CBC', 'Complete Blood Count', ['CBC'], 0.95)), data=data)
        call, calls2 = fake_gemini(reading())
        with mock.patch.object(gemini, 'generate_json', call), self.captureOnCommitCallbacks(execute=True):
            res = self.post(data)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['duplicate'])
        self.assertEqual(res.json()['prescription']['id'], rx['id'])
        self.assertEqual(calls2, [])

    def test_big_photo_is_downscaled_before_sending(self):
        _, calls = self.read_with(reading(('CBC', 'CBC', [], 0.9)), data=jpeg(size=(4000, 3000)))
        inline = calls[0][0]['inlineData']
        self.assertEqual(inline['mimeType'], 'image/jpeg')
        import base64
        self.assertLessEqual(max(Image.open(io.BytesIO(base64.b64decode(inline['data']))).size), 2048)

    def test_without_key_is_disabled_then_cron_reads_it(self):
        with override_settings(GEMINI_API_KEY=''), self.captureOnCommitCallbacks(execute=True):
            res = self.post()
        rx = Prescription.objects.get(pk=res.json()['prescription']['id'])
        self.assertEqual(rx.status, Prescription.DISABLED)
        call, _ = fake_gemini(reading(('CBC', 'CBC', [], 0.9)))
        with mock.patch.object(gemini, 'generate_json', call):
            call_command('process_prescriptions', stdout=io.StringIO())
        rx.refresh_from_db()
        self.assertEqual(rx.status, Prescription.READY)

    def test_files_are_private(self):
        rx, _ = self.read_with(reading(('CBC', 'CBC', [], 0.9)))
        self.assertEqual(self.client.get(f"/api/prescriptions/{rx['id']}/file/").status_code, 200)
        other = User.objects.create_user(phone_number='+919811100012', first_name='B', gender='MALE',
                                         date_of_birth='1990-01-01', is_phone_verified=True)
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(f"/api/prescriptions/{rx['id']}/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/prescriptions/{rx['id']}/file/").status_code, 404)
        self.assertEqual(self.client.get('/api/admin/prescriptions/').status_code, 403)


class ReadingTests(Base):
    def test_clean_prescription_is_ready_and_preselected(self):
        rx, _ = self.read_with(reading(
            ('CBC', 'Complete Blood Count', ['Hemogram', 'CBC'], 0.97),
            ('Sugar F', 'Glucose Fasting', ['FBS'], 0.9),
            ('PPBS', 'Glucose Post Prandial', ['PPBS'], 0.9),
            ('TFT', 'Thyroid Function Test', ['TFT', 'T3 T4 TSH'], 0.92),
            ('CUE', 'Complete Urine Examination', ['Urine R/M'], 0.88),
            ('S. Creat', 'Serum Creatinine', ['Creatinine'], 0.9),
        ))
        self.assertEqual(rx['status'], 'READY')
        got = {i['raw_text']: (i['test']['id'], i['match_type'], i['preselected']) for i in rx['items']}
        self.assertEqual(got['CBC'][0], self.cbc.id)
        self.assertEqual(got['Sugar F'][0], self.fbs.id)
        self.assertEqual(got['PPBS'][0], self.pp.id)
        self.assertEqual(got['TFT'], (self.thyroid.id, 'SHORTHAND', True))
        self.assertEqual(got['CUE'][0], self.cue.id)
        self.assertEqual(got['S. Creat'][0], self.creat.id)
        self.assertEqual(set(rx['preselected_test_ids']), {self.cbc.id, self.fbs.id, self.pp.id, self.thyroid.id,
                                                            self.cue.id, self.creat.id})
        self.assertEqual(rx['items'][0]['test']['price'], '300.00')

    def test_low_confidence_unknown_and_unavailable_need_review(self):
        rx, _ = self.read_with(reading(
            ('CBC', 'Complete Blood Count', [], 0.4),             # matched but unsure of the handwriting
            ('Vit D', 'Vitamin D', ['25-OH Vitamin D'], 0.95),     # in catalogue but not available
            ('Xyzzy', 'Xyzzy Assay', [], 0.9),                     # nothing like it
            ('Cretinine', 'Cretinine', [], 0.9),                   # typo: fuzzy only
        ))
        self.assertEqual(rx['status'], 'NEEDS_REVIEW')
        items = {i['raw_text']: i for i in rx['items']}
        self.assertEqual(items['CBC']['test']['id'], self.cbc.id)
        self.assertFalse(items['CBC']['preselected'])
        self.assertIsNone(items['Vit D']['test'])
        self.assertIsNone(items['Xyzzy']['test'])
        self.assertEqual(items['Cretinine']['match_type'], 'FUZZY')
        self.assertFalse(items['Cretinine']['preselected'])
        self.assertEqual(rx['preselected_test_ids'], [])
        self.assertIn('our team', rx['message'])

    def test_clear_prescription_without_tests_is_ready_not_reviewed(self):
        rx, _ = self.read_with(reading())
        self.assertEqual(rx['status'], 'READY')
        self.assertIn('No tests are prescribed', rx['message'])
        rx, _ = self.read_with(reading(legibility='PARTIAL'), data=jpeg(color='blue'))
        self.assertEqual(rx['status'], 'NEEDS_REVIEW')

    def test_not_a_prescription(self):
        rx, _ = self.read_with(reading(('CBC', 'CBC', [], 0.9), is_rx=False))
        self.assertEqual(rx['status'], 'NEEDS_REVIEW')
        self.assertEqual(rx['items'], [])
        self.assertIn('does not look like a prescription', rx['message'])

    def test_model_output_is_sanitised(self):
        raw = reading(('CBC', 'CBC', [], 7), ('cbc', 'C.B.C.', [], 0.9), ('', '', [], 0.9))
        raw['tests'].append('junk')
        raw['prescription_date'] = '2099-01-01'
        raw['legibility'] = 'WEIRD'
        rx, _ = self.read_with(raw)
        self.assertEqual(len(rx['items']), 1)
        self.assertEqual(rx['items'][0]['read_confidence'], 1.0)
        self.assertIsNone(rx['prescription_date'])
        self.assertEqual(rx['legibility'], 'PARTIAL')

    def test_retryable_error_then_retry_succeeds(self):
        rx, _ = self.read_with(gemini.GeminiError('Gemini error 503', retryable=True))
        self.assertEqual(rx['status'], 'FAILED')
        self.assertIn('try again', rx['message'])
        call, _ = fake_gemini(reading(('CBC', 'CBC', [], 0.9)))
        with mock.patch.object(gemini, 'generate_json', call), self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"/api/prescriptions/{rx['id']}/retry/")
        self.assertEqual(res.status_code, 202)
        self.assertEqual(Prescription.objects.get(pk=rx['id']).status, Prescription.READY)

    def test_final_error_stops_retrying(self):
        rx, _ = self.read_with(gemini.GeminiError('Gemini error 400: bad image'))
        obj = Prescription.objects.get(pk=rx['id'])
        self.assertEqual(obj.attempts, 3)
        self.assertIsNone(engine.run(obj.pk))


class ConfirmTests(Base):
    def setUp(self):
        super().setUp()
        self.rx, _ = self.read_with(reading(
            ('CBC', 'Complete Blood Count', ['CBC'], 0.95),
            ('Sugar', 'Blood Sugar', [], 0.5),
        ))
        self.items = {i['raw_text']: i['id'] for i in self.rx['items']}
        self.url = f"/api/prescriptions/{self.rx['id']}/confirm/"

    def test_confirm_preselected(self):
        res = self.client.post(self.url, {}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()['test_ids'], [self.cbc.id])
        self.assertEqual(Prescription.objects.get(pk=self.rx['id']).status, Prescription.CONFIRMED)
        self.assertEqual(PrescriptionItem.objects.get(pk=self.items['CBC']).selected_test_id, self.cbc.id)

    def test_confirm_with_patient_choices(self):
        res = self.client.post(self.url, {'selections': [
            {'item_id': self.items['CBC'], 'test_id': self.cbc.id},
            {'item_id': self.items['Sugar'], 'test_id': self.fbs.id},
        ]}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()['test_ids'], [self.cbc.id, self.fbs.id])
        self.assertEqual(res.json()['tests'][1]['name'], 'Glucose Fasting')

    def test_confirm_rejects_bad_choices(self):
        bad = [
            ([{'item_id': 999999, 'test_id': self.cbc.id}], 'invalid_selections'),
            ([{'item_id': self.items['CBC'], 'test_id': self.hidden.id}], 'test_unavailable'),
            ([], 'nothing_selected'),
            ('CBC', 'invalid_selections'),
        ]
        for selections, code in bad:
            res = self.client.post(self.url, {'selections': selections}, format='json')
            self.assertEqual(res.json()['code'], code, selections)
        self.assertNotEqual(Prescription.objects.get(pk=self.rx['id']).status, Prescription.CONFIRMED)

    def test_delete(self):
        self.assertEqual(self.client.delete(f"/api/prescriptions/{self.rx['id']}/").status_code, 204)
        self.assertFalse(Prescription.objects.filter(pk=self.rx['id']).exists())


class MedicineTests(Base):
    MEDS = [
        medicine('Dolo 650', 1, 0, 1, strength='650 mg', duration_days=5, quantity=10),
        medicine('Pan 40', 1, None, None, timing='BEFORE_FOOD'),
        medicine('Vit D 60K', None, None, None, frequency='WEEKLY', form='CAPSULE', quantity=2),
        medicine('Shelcal', 0.5, 0, 0.5, conf=0.6),
    ]

    def test_medicines_only_prescription(self):
        rx, _ = self.read_with(reading(medicines=self.MEDS))
        self.assertEqual(rx['status'], 'READY')
        self.assertIn('4 medicines', rx['message'])
        meds = {m['name']: m for m in rx['medicines']}
        self.assertEqual(meds['Dolo 650']['dose_pattern'], '1-0-1')
        self.assertEqual(meds['Shelcal']['dose_pattern'], '½-0-½')
        self.assertIsNone(meds['Vit D 60K']['dose_pattern'])
        self.assertFalse(meds['Dolo 650']['needs_check'])
        self.assertTrue(meds['Shelcal']['needs_check'])      # low confidence
        self.assertTrue(meds['Vit D 60K']['needs_check'])    # no dose written

    def test_sanitises_medicines(self):
        bad = [medicine('A', 99, -1, 'x'), medicine('a'), 'junk', medicine('', raw_text=''),
               medicine('B', 0.3, 0, 0, form='LASER', frequency='HOURLY', duration_days=-3, quantity=10**6)]
        rx, _ = self.read_with(reading(medicines=bad))
        meds = {m['name']: m for m in rx['medicines']}
        self.assertEqual(sorted(meds), ['A', 'B'])
        self.assertIsNone(meds['A']['dose_pattern'])          # all doses implausible -> none written
        self.assertEqual(meds['B']['dose']['morning'], 0.25)  # rounded to a quarter
        self.assertEqual((meds['B']['form'], meds['B']['frequency']), ('OTHER', 'DAILY'))
        self.assertIsNone(meds['B']['duration_days'])
        self.assertIsNone(meds['B']['quantity'])

    def test_receipt_medicines_are_dropped(self):
        rx, _ = self.read_with(reading(is_rx=False, medicines=self.MEDS))
        self.assertEqual(rx['medicines'], [])

    def test_add_to_my_medicines(self):
        from django.utils import timezone
        today = local_today().isoformat()
        rx, _ = self.read_with(reading(medicines=self.MEDS, date=today))
        ids = [m['id'] for m in rx['medicines'][:2]]
        url = f"/api/prescriptions/{rx['id']}/medicines/"
        res = self.client.post(url, {'medicine_ids': ids}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        dolo = res.json()['medications'][0]
        self.assertEqual((dolo['name'], dolo['dose_pattern'], dolo['source']), ('Dolo 650', '1-0-1', 'PRESCRIPTION'))
        self.assertEqual(dolo['start_date'], today)
        self.assertEqual(dolo['days_left'], 5)
        self.assertEqual([t['slot'] for t in dolo['today']], ['MORNING', 'NIGHT'])
        self.assertEqual(res.json()['prescription']['medicines'][0]['added_medication_id'], dolo['id'])

        again = self.client.post(url, {'medicine_ids': ids}, format='json').json()
        self.assertEqual([m['id'] for m in again['medications']], [m['id'] for m in res.json()['medications']])
        self.assertEqual(self.client.get('/api/medications/').json()['medications'].__len__(), 2)

    def test_old_prescription_starts_today(self):
        from django.utils import timezone
        rx, _ = self.read_with(reading(medicines=self.MEDS, date='2026-01-05'))
        res = self.client.post(f"/api/prescriptions/{rx['id']}/medicines/", {'medicine_ids': [rx['medicines'][0]['id']]}, format='json')
        self.assertEqual(res.json()['medications'][0]['start_date'], local_today().isoformat())

    def test_add_rejects_bad_ids(self):
        rx, _ = self.read_with(reading(medicines=self.MEDS))
        url = f"/api/prescriptions/{rx['id']}/medicines/"
        for body, code in [({'medicine_ids': []}, 'nothing_selected'), ({'medicine_ids': [999999]}, 'invalid_selections'),
                           ({'medicine_ids': ['x']}, 'invalid_selections'), ({}, 'nothing_selected')]:
            self.assertEqual(self.client.post(url, body, format='json').json()['code'], code, body)


class AdminReviewTests(Base):
    def test_admin_fix_with_remember_teaches_future_matches(self):
        rx, _ = self.read_with(reading(('Sugar Fstg', 'Sugar Fstg', [], 0.9)))
        self.assertEqual(rx['status'], 'NEEDS_REVIEW')
        admin = User.objects.create_user(phone_number='+919811100099', first_name='Admin', gender='MALE',
                                         date_of_birth='1980-01-01', is_phone_verified=True, is_staff=True)
        self.client.force_authenticate(admin)
        queue = self.client.get('/api/admin/prescriptions/').json()['prescriptions']
        self.assertEqual([p['id'] for p in queue], [rx['id']])

        item_id = rx['items'][0]['id']
        res = self.client.patch(f"/api/admin/prescriptions/{rx['id']}/items/{item_id}/",
                                {'test_id': self.fbs.id, 'remember': True}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(TestAlias.objects.filter(test=self.fbs).exists())
        res = self.client.post(f"/api/admin/prescriptions/{rx['id']}/reviewed/")
        self.assertEqual(res.json()['prescription']['status'], 'READY')

        m = Matcher().match(['sugar fstg'])
        self.assertEqual((m.test_id, m.match_type), (self.fbs.id, PrescriptionItem.MATCH_ALIAS))


class GeminiClientTests(TestCase):
    def _res(self, status=200, body=None, headers=None):
        r = mock.Mock(status_code=status, headers=headers or {})
        r.json.return_value = body or {}
        r.text = ''
        return r

    def ok(self, text, finish='STOP'):
        return self._res(body={'candidates': [{'content': {'parts': [{'text': text}]}, 'finishReason': finish}],
                               'usageMetadata': {'totalTokenCount': 10}, 'modelVersion': 'gemini-3.8-flash'})

    @override_settings(GEMINI_API_KEY='k')
    def test_parses_and_sends_schema(self):
        with mock.patch('prescriptions.gemini.requests.post', return_value=self.ok('{"a": 1}')) as post:
            data, meta = gemini.generate_json('sys', [gemini.text_part('hi')], {'type': 'OBJECT'})
        self.assertEqual(data, {'a': 1})
        body = post.call_args.kwargs['json']
        self.assertEqual(body['generationConfig']['responseMimeType'], 'application/json')
        self.assertEqual(body['generationConfig']['thinkingConfig'], {'thinkingBudget': 0})
        self.assertEqual(post.call_args.kwargs['headers']['x-goog-api-key'], 'k')
        self.assertTrue(post.call_args.args[0].endswith(f'/models/{gemini.model_name()}:generateContent'))

    @override_settings(GEMINI_API_KEY='k')
    def test_retries_429_then_succeeds(self):
        seq = [self._res(429, {'error': {'message': 'slow down'}}, {'retry-after': '0'}), self.ok('{}')]
        with mock.patch('prescriptions.gemini.requests.post', side_effect=seq), mock.patch('prescriptions.gemini.time.sleep'):
            data, _ = gemini.generate_json('s', [], {})
        self.assertEqual(data, {})

    @override_settings(GEMINI_API_KEY='k')
    def test_errors(self):
        cases = [
            (self._res(400, {'error': {'message': 'bad'}}), False),
            (self._res(body={'promptFeedback': {'blockReason': 'SAFETY'}}), False),
            (self.ok('{"a":', finish='MAX_TOKENS'), True),
            (self.ok('not json'), True),
            (self.ok('{}', finish='SAFETY'), False),
        ]
        for res, retryable in cases:
            with mock.patch('prescriptions.gemini.requests.post', return_value=res), \
                    mock.patch('prescriptions.gemini.time.sleep'), self.assertRaises(gemini.GeminiError) as ctx:
                gemini.generate_json('s', [], {})
            self.assertEqual(ctx.exception.retryable, retryable)

    @override_settings(GEMINI_API_KEY='')
    def test_not_configured(self):
        with self.assertRaises(gemini.GeminiError):
            gemini.generate_json('s', [], {})
