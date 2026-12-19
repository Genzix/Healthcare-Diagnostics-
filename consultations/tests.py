import datetime as dt
import hashlib
import hmac
import json
import time
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from diagnostics.models import DiagnosticTest
from doctors.models import Doctor, DoctorAppointment
from medications.models import Medication
from partners.models import business_today

from . import services
from .models import AINotesConsent, ConsultationCall, ConsultationRecording, ConsultationTranscript, ExiWebhookDelivery, SuggestedTest

User = get_user_model()
SECRET = 'whsec-test'
EXI = dict(EXI_BASE_URL='https://exi.test', EXI_INTEGRATION_KEY='exi_int_abc_def', EXI_WEBHOOK_SECRET=SECRET,
           CONSULT_CALL_EARLY_MINUTES=60 * 24 * 365, CONSULT_CALL_LATE_MINUTES=60 * 24 * 365,
           CONSULT_SUMMARY_RUN_MODE='sync')


def _exi_call(call_id=None, created=True):
    return {'call_id': str(call_id or uuid.uuid4()), 'call_type': 'video', 'status': 'ringing', 'created': created,
            'participant_tokens': {'host': {'external_id': 'doctor-1', 'token': 'host-token'},
                                   'guest': {'external_id': 'user-2', 'token': 'guest-token'}}}


@override_settings(**EXI)
class Base(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.patient = User.objects.create_user(phone_number='+919000000002', first_name='Ravi', is_phone_verified=True)
        self.stranger = User.objects.create_user(phone_number='+919000000003', first_name='Sita', is_phone_verified=True)
        self.doc_user = User.objects.create_user(phone_number='+919100000001', password='docpass123')
        self.doctor = Doctor.objects.create(full_name='Anita Rao', registration_number='TSMC-1', phone='+919100000001',
                                            status='ACTIVE', user=self.doc_user)
        self.appt = DoctorAppointment.objects.create(
            doctor=self.doctor, patient=self.patient, patient_name='Ravi', date=business_today() + dt.timedelta(days=1),
            start_time=dt.time(10, 0), end_time=dt.time(10, 15), mode='VIDEO',
        )
        self.push = mock.patch('bookings.notifications._backend').start()
        self.addCleanup(mock.patch.stopall)
        self.sent = self.push.return_value.send

    def as_doctor(self):
        self.client.force_authenticate(self.doc_user)
        return self.client

    def as_patient(self, user=None):
        self.client.force_authenticate(user or self.patient)
        return self.client

    def agree(self, agreed=True):
        AINotesConsent.objects.update_or_create(appointment=self.appt, defaults={'agreed': agreed, 'decided_at': timezone.now()})

    def start(self, **body):
        with mock.patch('consultations.exi.start_call', return_value=_exi_call()) as exi_start, \
                self.captureOnCommitCallbacks(execute=True):
            r = self.as_doctor().post(f'/api/doctor/appointments/{self.appt.pk}/call/', body, format='json')
        return r, exi_start

    def hook(self, type_, data, delivery=None, secret=SECRET, ts=None):
        body = json.dumps({'id': str(delivery or uuid.uuid4()), 'type': type_, 'data': data}).encode()
        ts = str(ts or int(time.time()))
        sig = 'v1=' + hmac.new(secret.encode(), f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()
        self.client.force_authenticate(None)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post('/api/exi/webhook/', body, content_type='application/json',
                                    HTTP_X_EXI_TIMESTAMP=ts, HTTP_X_EXI_SIGNATURE=sig)


class CallTests(Base):
    def test_doctor_calls_patient_and_phone_rings(self):
        self.agree()
        r, exi_start = self.start(record=True, transcribe=True)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['participant_token'], 'host-token')
        self.assertEqual(r.data['participant_api'], 'https://exi.test/api/integrations/participant/')
        kw = exi_start.call_args.kwargs
        self.assertEqual(kw['host']['external_id'], f'doctor-{self.doctor.pk}')
        self.assertEqual(kw['guest']['external_id'], f'user-{self.patient.pk}')
        self.assertTrue(kw['record'] and kw['transcribe'])
        # Ring: a push to the patient, without any token in it.
        user, _title, _body, data = self.sent.call_args.args
        self.assertEqual(user, self.patient)
        self.assertEqual(data['type'], 'INCOMING_CALL')
        self.assertNotIn('token', json.dumps(data))

    def test_patient_joins_with_a_fresh_token(self):
        self.start()
        with mock.patch('consultations.exi.participant_token', return_value='guest-token') as tok:
            r = self.as_patient().post(f'/api/doctor-appointments/{self.appt.pk}/call/join/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['participant_token'], 'guest-token')
        self.assertEqual(tok.call_args.args[1], f'user-{self.patient.pk}')

    def test_other_patients_cannot_join(self):
        self.start()
        r = self.as_patient(self.stranger).post(f'/api/doctor-appointments/{self.appt.pk}/call/join/')
        self.assertEqual(r.status_code, 404)

    def test_only_doctors_can_call(self):
        r = self.as_patient().post(f'/api/doctor/appointments/{self.appt.pk}/call/')
        self.assertEqual(r.status_code, 403)

    def test_clinic_visits_and_cancelled_appointments_cannot_be_called(self):
        self.appt.mode = 'CLINIC'
        self.appt.save()
        self.assertEqual(self.start()[0].data['code'], 'not_video')
        self.appt.mode, self.appt.status = 'VIDEO', 'CANCELLED'
        self.appt.save()
        self.assertEqual(self.start()[0].data['code'], 'appointment_closed')

    @override_settings(CONSULT_CALL_EARLY_MINUTES=15)
    def test_too_early(self):
        self.appt.date = business_today() + dt.timedelta(days=5)
        self.appt.save()
        r = self.start()[0]
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.data['code'], 'too_early')

    @override_settings(EXI_BASE_URL='')
    def test_not_configured(self):
        r = self.start()[0]
        self.assertEqual(r.status_code, 503)

    def test_patient_may_stop_but_not_start_recording(self):
        self.start()
        with mock.patch('consultations.exi.recording', return_value={'recording': None}) as rec:
            r = self.as_patient().post(f'/api/doctor-appointments/{self.appt.pk}/call/recording/stop/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(rec.call_args.kwargs['by'], f'user-{self.patient.pk}')
        r = self.as_patient().post(f'/api/doctor-appointments/{self.appt.pk}/call/recording/start/')
        self.assertEqual(r.status_code, 404)


class IncomingCallTests(Base):
    URL = '/api/consultations/incoming-call/'

    def test_ringing_call_shows_for_that_patient_only(self):
        self.assertIsNone(self.as_patient().get(self.URL).data['call'])
        self.start()
        call = self.as_patient().get(self.URL).data['call']
        self.assertEqual(call['appointment_id'], self.appt.pk)
        self.assertEqual(call['call_type'], 'video')
        self.assertEqual(call['doctor_name'], self.doctor.display_name)
        self.assertNotIn('token', json.dumps(call, default=str))
        self.assertIsNone(self.as_patient(self.stranger).get(self.URL).data['call'])

    def test_answered_or_stale_calls_stop_ringing(self):
        self.start()
        call = ConsultationCall.objects.get()
        call.status = ConsultationCall.ACTIVE
        call.save()
        self.assertIsNone(self.as_patient().get(self.URL).data['call'])
        call.status = ConsultationCall.RINGING
        call.save()
        ConsultationCall.objects.filter(pk=call.pk).update(created_at=timezone.now() - dt.timedelta(minutes=5))
        self.assertIsNone(self.as_patient().get(self.URL).data['call'])

    @override_settings(CONSULT_CALL_EARLY_MINUTES=15, CONSULT_CALL_LATE_MINUTES=120)
    def test_polls_fast_only_around_a_video_consultation(self):
        self.assertEqual(self.as_patient().get(self.URL).data['poll_after'], services.POLL_SLOW)
        now = timezone.localtime(timezone=dt.timezone(dt.timedelta(hours=5, minutes=30)))
        end = now + dt.timedelta(minutes=15)
        self.appt.date, self.appt.start_time = now.date(), now.time().replace(microsecond=0)
        self.appt.end_time = end.time() if end.date() == now.date() else dt.time(23, 59, 59)  # midnight-safe
        self.appt.save()
        self.assertEqual(self.as_patient().get(self.URL).data['poll_after'], services.POLL_FAST)

    def test_needs_login(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.URL).status_code, 401)


class WebhookTests(Base):
    def setUp(self):
        super().setUp()
        self.start()
        self.call = ConsultationCall.objects.get()
        self.cid = str(self.call.exi_call_id)

    def test_bad_signature_is_refused(self):
        r = self.hook('call.active', {'call_id': self.cid}, secret='wrong')
        self.assertEqual(r.status_code, 401)
        r = self.hook('call.active', {'call_id': self.cid}, ts=int(time.time()) - 3600)
        self.assertEqual(r.status_code, 401)

    def test_call_active_then_ended(self):
        self.hook('call.active', {'call_id': self.cid, 'answered_at': '2026-12-17T10:01:00+00:00'})
        self.call.refresh_from_db()
        self.assertEqual(self.call.status, 'active')
        self.hook('call.ended', {'call_id': self.cid, 'status': 'ended', 'duration_seconds': 420,
                                 'ended_at': '2026-12-17T10:08:00+00:00'})
        self.call.refresh_from_db()
        self.assertEqual((self.call.status, self.call.duration_seconds), ('ended', 420))

    def test_missed_call_stops_ringing_and_tells_patient(self):
        self.sent.reset_mock()
        self.hook('call.ended', {'call_id': self.cid, 'status': 'missed'})
        kinds = [c.args[3]['type'] for c in self.sent.call_args_list]
        self.assertIn('CALL_ENDED', kinds)
        self.assertTrue(self.patient.notifications.filter(title__startswith='Missed call').exists())

    def test_duplicate_delivery_is_applied_once(self):
        d = uuid.uuid4()
        self.hook('recording.ready', {'call_id': self.cid, 'recording': {'id': str(uuid.uuid4()), 'state': 'ready'}}, d)
        r = self.hook('recording.ready', {'call_id': self.cid, 'recording': {'id': str(uuid.uuid4()), 'state': 'ready'}}, d)
        self.assertEqual(r.data['result'], 'duplicate')
        self.assertEqual(ConsultationRecording.objects.count(), 1)
        self.assertEqual(ExiWebhookDelivery.objects.count(), 1)

    def test_transcript_maps_speakers_and_gets_an_ai_draft(self):
        self.agree()
        lines = [
            {'speaker_external_id': f'doctor-{self.doctor.pk}', 'speaker_name': 'Dr Anita', 'text': 'Any fever?',
             'spoken_at': '2026-12-17T10:02:00+00:00'},
            {'speaker_external_id': f'user-{self.patient.pk}', 'speaker_name': 'Ravi', 'text': 'Yes, two days.',
             'spoken_at': '2026-12-17T10:02:05+00:00'},
        ]
        summary = {'chief_complaint': 'Fever for two days', 'history': '', 'doctor_assessment': '',
                   'advice_given': [], 'medicines_mentioned': [], 'tests_mentioned': [], 'follow_up': ''}
        with mock.patch('prescriptions.gemini.is_configured', return_value=True), \
                mock.patch('prescriptions.gemini.generate_json', return_value=(summary, {})) as gen:
            self.hook('transcript.ready', {'call_id': self.cid, 'transcript_id': str(uuid.uuid4()), 'lines': lines})
        t = ConsultationTranscript.objects.get()
        self.assertEqual([l['speaker'] for l in t.lines], ['doctor', 'patient'])
        self.assertEqual(t.summary_status, 'READY')
        self.assertIn('Doctor: Any fever?', gen.call_args.args[1][0]['text'])
        # The draft is for the doctor only.
        doc = self.as_doctor().get(f'/api/doctor/appointments/{self.appt.pk}/consultation/').data['consultation']
        pat = self.as_patient().get(f'/api/doctor-appointments/{self.appt.pk}/consultation/').data['consultation']
        self.assertEqual(doc['calls'][0]['transcripts'][0]['summary']['chief_complaint'], 'Fever for two days')
        self.assertNotIn('summary', pat['calls'][0]['transcripts'][0])

    def test_unknown_call_is_ignored(self):
        r = self.hook('call.active', {'call_id': str(uuid.uuid4())})
        self.assertEqual(r.data['result'], 'ignored')


class PrescriptionTests(Base):
    def setUp(self):
        super().setUp()
        self.cbc = DiagnosticTest.objects.create(name='CBC', code='CBC01', description='-', base_price=300)
        self.tsh = DiagnosticTest.objects.create(name='TSH', code='TSH01', description='-', base_price=400)

    def send(self, body):
        with self.captureOnCommitCallbacks(execute=True):
            return self.as_doctor().post(f'/api/doctor/appointments/{self.appt.pk}/prescriptions/', body, format='json')

    def test_doctor_sends_prescription_and_patient_is_told(self):
        r = self.send({
            'diagnosis': 'Viral fever', 'advice': 'Rest and fluids.',
            'medicines': [{'name': 'Dolo 650', 'dose_morning': 1, 'dose_night': 1, 'timing': 'after_food', 'duration_days': 3}],
            'tests': [{'test_id': self.cbc.id, 'note': 'fasting'}, self.tsh.id],
        })
        self.assertEqual(r.status_code, 201, r.data)
        rx = r.data['prescription']
        self.assertEqual(rx['medicines'][0]['dose'], '1-0-1')
        self.assertEqual([t['name'] for t in rx['suggested_tests']], ['CBC', 'TSH'])
        self.assertTrue(self.patient.notifications.filter(title__contains='sent your prescription').exists())

    def test_patient_adds_suggested_tests_to_cart(self):
        rx_id = self.send({'tests': [self.cbc.id, self.tsh.id]}).data['prescription']['id']
        r = self.as_patient().post(f'/api/doctor-appointments/{self.appt.pk}/prescriptions/{rx_id}/cart/',
                                   {'test_ids': [self.tsh.id]}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['test_ids'], [self.tsh.id])
        self.assertEqual(SuggestedTest.objects.filter(added_to_cart_at__isnull=False).count(), 1)
        r = self.as_patient().post(f'/api/doctor-appointments/{self.appt.pk}/prescriptions/{rx_id}/cart/')
        self.assertEqual(sorted(r.data['test_ids']), sorted([self.cbc.id, self.tsh.id]))

    def test_patient_adds_medicines_once(self):
        rx_id = self.send({'medicines': [{'name': 'Dolo 650', 'dose_morning': 1, 'duration_days': 3}]}).data['prescription']['id']
        url = f'/api/doctor-appointments/{self.appt.pk}/prescriptions/{rx_id}/medicines/'
        self.assertEqual(self.as_patient().post(url).status_code, 200)
        self.as_patient().post(url)
        med = Medication.objects.get()
        self.assertEqual((med.user, med.name, med.source), (self.patient, 'Dolo 650', 'PRESCRIPTION'))
        self.assertEqual((med.end_date - med.start_date).days, 2)

    def test_other_patients_cannot_touch_it(self):
        rx_id = self.send({'tests': [self.cbc.id]}).data['prescription']['id']
        r = self.as_patient(self.stranger).post(f'/api/doctor-appointments/{self.appt.pk}/prescriptions/{rx_id}/cart/')
        self.assertEqual(r.status_code, 404)

    def test_validation(self):
        self.assertEqual(self.send({}).data['code'], 'empty')
        self.assertEqual(self.send({'tests': [999999]}).data['code'], 'invalid_test')
        self.assertEqual(self.send({'medicines': [{'name': 'X', 'form': 'POTION'}]}).data['code'], 'invalid_medicine')
        self.assertEqual(self.send({'medicines': [{}]}).data['code'], 'invalid_medicine')


AI = {
    'chief_complaint': 'Fever for two days', 'history': '', 'doctor_assessment': 'Viral fever', 'diagnosis': 'Viral fever',
    'allergies': ['Penicillin'], 'current_medicines': ['Telma 40'], 'advice_given': ['Drink fluids', 'Rest'],
    'follow_up': 'After 3 days', 'follow_up_days': 3,
    'medicines': [
        {'raw_text': 'take Dolo 650 twice a day', 'name': 'Dolo 650', 'form': 'TABLET', 'morning': 1, 'afternoon': 0,
         'night': 1, 'frequency': 'DAILY', 'timing': 'AFTER_FOOD', 'duration_days': 3, 'confidence': 0.95},
        {'raw_text': 'and cetirizine', 'name': 'Cetirizine', 'form': 'TABLET', 'morning': None, 'afternoon': None,
         'night': None, 'frequency': 'DAILY', 'timing': 'UNKNOWN', 'duration_days': None, 'confidence': 0.95},
        {'raw_text': 'azithromycin once daily', 'name': 'Azithromycin', 'form': 'TABLET', 'morning': 1, 'afternoon': 0,
         'night': 0, 'frequency': 'DAILY', 'timing': 'UNKNOWN', 'duration_days': 3, 'confidence': 0.95},
    ],
    'tests': [{'name': 'CBC', 'alt_names': [], 'note': None}, {'name': 'Moon scan', 'alt_names': [], 'note': None}],
}
LINES = [{'speaker': 'patient', 'text': 'I have fever since two days'},
         {'speaker': 'doctor', 'text': 'Take Dolo 650 twice a day and cetirizine. Get a CBC.'}]


class LiveDraftTests(Base):
    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()
        self.cbc = DiagnosticTest.objects.create(name='CBC', code='CBC01', description='-', base_price=300)
        self.agree()

    def ask(self, lines=LINES, transcript=True, client=None):
        with mock.patch('prescriptions.gemini.is_configured', return_value=True), \
                mock.patch('consultations.exi.get_call', return_value={'transcript': {'id': 'x'} if transcript else None}), \
                mock.patch('prescriptions.gemini.generate_json', return_value=(AI, {})) as gen:
            r = (client or self.as_doctor()).post(f'/api/doctor/appointments/{self.appt.pk}/call/draft/',
                                                  {'lines': lines}, format='json')
        return r, gen

    def test_draft_has_only_what_was_said(self):
        self.start()
        r, gen = self.ask()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn('Doctor: Take Dolo 650', gen.call_args.args[1][0]['text'])
        d = r.data['notes']['draft']
        self.assertEqual(d['diagnosis'], 'Viral fever')
        self.assertEqual(d['follow_up_date'], (business_today() + dt.timedelta(days=3)).isoformat())
        dolo, cet, azi = d['medicines']
        self.assertEqual((dolo['dose_morning'], dolo['dose_night'], dolo['needs_check']), (1.0, 1.0, False))
        # No dose was said: left empty and flagged, never guessed.
        self.assertEqual((cet['dose_morning'], cet['duration_days'], cet['needs_check']), (None, None, True))
        # The model "quoted" something nobody said.
        self.assertTrue(azi['needs_check'])
        self.assertEqual([t['test_id'] for t in d['tests']], [self.cbc.pk])
        self.assertEqual(d['unmatched_tests'], ['Moon scan'])
        self.assertEqual(r.data['notes']['allergies'], ['Penicillin'])

    def test_stopping_the_transcript_stops_the_ai(self):
        self.start()
        r, gen = self.ask(transcript=False)
        self.assertEqual((r.status_code, r.data['code']), (409, 'transcript_off'))
        gen.assert_not_called()

    def test_needs_a_live_call_lines_and_the_doctor(self):
        self.assertEqual(self.ask()[0].data['code'], 'no_live_call')
        self.start()
        self.assertEqual(self.ask(lines=[{'speaker': 'stranger', 'text': 'x'}, 'junk'])[0].data['code'], 'nothing_said')
        self.assertEqual(self.ask(client=self.as_patient())[0].status_code, 403)

    def test_is_throttled(self):
        self.start()
        self.assertEqual(self.ask()[0].status_code, 200)
        r, gen = self.ask()
        self.assertEqual((r.status_code, r.data['code']), (429, 'too_soon'))
        gen.assert_not_called()


class PatientHistoryTests(Base):
    def visit(self, days_ago, **kw):
        kw = {'doctor': self.doctor, 'patient': self.patient, 'patient_name': 'Ravi', 'status': 'COMPLETED', **kw}
        return DoctorAppointment.objects.create(date=business_today() - dt.timedelta(days=days_ago), mode='VIDEO',
                                                start_time=dt.time(9, 0), end_time=dt.time(9, 15), **kw)

    def get(self, client=None):
        return (client or self.as_doctor()).get(f'/api/doctor/appointments/{self.appt.pk}/patient-history/')

    def test_earlier_visits_with_prescriptions_and_running_medicines(self):
        old = self.visit(10, reason='Cough', doctor_notes='Check BP')
        services.create_prescription(old, self.doctor, {'diagnosis': 'Bronchitis', 'medicines': [
            {'name': 'Telma 40', 'dose_morning': 1, 'duration_days': 30}, {'name': 'Syrup X', 'dose_night': 1, 'duration_days': 5}]})
        old.consult_prescriptions.update(created_at=timezone.now() - dt.timedelta(days=10))
        h = self.get().data['history']
        self.assertEqual((h['completed_visits'], h['last_visit']), (1, old.date))
        v = h['visits'][0]
        self.assertEqual((v['reason'], v['doctor_notes']), ('Cough', 'Check BP'))
        self.assertEqual(v['prescriptions'][0]['diagnosis'], 'Bronchitis')
        self.assertEqual([m['name'] for m in h['running_medicines']], ['Telma 40'])

    def test_only_this_person_and_this_doctor(self):
        from accounts.models import FamilyMember
        other = Doctor.objects.create(full_name='Other', registration_number='TSMC-2', phone='+919100000009', status='ACTIVE')
        child = FamilyMember.objects.create(user=self.patient, name='Asha', relationship='CHILD', gender='FEMALE')
        self.visit(5, doctor=other)
        self.visit(6, family_member=child, patient_name='Asha')
        self.visit(7, patient=self.stranger, patient_name='Sita')
        self.assertEqual(self.get().data['history']['visits'], [])
        child.delete()  # SET_NULL on her visits must not turn them into Ravi's
        self.assertEqual(self.get().data['history']['visits'], [])

    def test_patients_and_other_doctors_cannot_read_it(self):
        self.assertEqual(self.get(self.as_patient()).status_code, 403)
        u = User.objects.create_user(phone_number='+919100000008', password='docpass123')
        Doctor.objects.create(full_name='Other', registration_number='TSMC-3', phone='+919100000008', status='ACTIVE', user=u)
        self.client.force_authenticate(u)
        self.assertEqual(self.get(self.client).status_code, 404)


class AINotesConsentTests(Base):
    def decide(self, agree, user=None):
        with mock.patch('consultations.exi.transcript', return_value={}) as tr:
            r = self.as_patient(user).post(f'/api/doctor-appointments/{self.appt.pk}/call/ai-notes/', {'agree': agree}, format='json')
        return r, tr

    def doctor_starts(self):
        with mock.patch('consultations.exi.transcript', return_value={}) as tr:
            return self.as_doctor().post(f'/api/doctor/appointments/{self.appt.pk}/call/transcript/start/'), tr

    def test_nothing_is_transcribed_until_the_patient_agrees(self):
        _r, exi_start = self.start(transcribe=True)
        self.assertFalse(exi_start.call_args.kwargs['transcribe'])
        c = self.as_patient().get(f'/api/doctor-appointments/{self.appt.pk}/consultation/').data['consultation']
        self.assertEqual((c['ai_consent'], c['live_call']['transcribe']), (None, True))   # so the app asks
        r, tr = self.decide(True)
        self.assertTrue(r.data['transcribing'])
        self.assertEqual(tr.call_args.args[1], 'start')

    def test_doctor_cannot_start_it_around_the_patient(self):
        self.start()
        r, tr = self.doctor_starts()
        self.assertEqual((r.status_code, r.data['code']), (409, 'consent_needed'))
        tr.assert_not_called()
        self.assertTrue(ConsultationCall.objects.get().transcribe)
        r, tr = self.decide(False)
        self.assertEqual(tr.call_args.args[1], 'stop')
        r, tr = self.doctor_starts()
        self.assertEqual(r.data['code'], 'consent_declined')
        tr.assert_not_called()
        self.decide(True)
        self.assertEqual(self.doctor_starts()[0].status_code, 200)

    def test_stopping_the_transcript_takes_the_consent_back(self):
        self.agree()
        self.start(transcribe=True)
        with mock.patch('consultations.exi.transcript', return_value={}):
            self.as_patient().post(f'/api/doctor-appointments/{self.appt.pk}/call/transcript/stop/')
        self.assertIs(services.ai_consent(self.appt), False)

    def test_no_ai_notes_without_consent_and_only_the_patient_decides(self):
        self.start()
        with mock.patch('prescriptions.gemini.is_configured', return_value=True), \
                mock.patch('prescriptions.gemini.generate_json') as gen:
            self.hook('transcript.ready', {'call_id': str(ConsultationCall.objects.get().exi_call_id), 'transcript_id': str(uuid.uuid4()),
                                           'lines': [{'speaker_external_id': f'doctor-{self.doctor.pk}', 'text': 'Hi'}]})
        gen.assert_not_called()
        self.assertEqual(ConsultationTranscript.objects.get().summary_status, 'SKIPPED')
        self.assertEqual(self.decide(True, self.stranger)[0].status_code, 404)
        self.assertEqual(self.decide('yes')[0].status_code, 400)


class NotesRetryTests(Base):
    def test_failed_or_stuck_notes_can_be_written_again(self):
        self.agree()
        self.start()
        t = ConsultationTranscript.objects.create(call=ConsultationCall.objects.get(), exi_transcript_id=uuid.uuid4(),
                                                  lines=LINES, summary_requested_at=timezone.now())
        url = f'/api/doctor/appointments/{self.appt.pk}/transcripts/{t.pk}/notes/'
        self.assertEqual(self.as_doctor().post(url).status_code, 409)   # still being written
        ConsultationTranscript.objects.update(summary_requested_at=timezone.now() - dt.timedelta(minutes=6))
        doc = self.as_doctor().get(f'/api/doctor/appointments/{self.appt.pk}/consultation/').data['consultation']
        self.assertEqual(doc['calls'][0]['transcripts'][0]['summary_status'], 'FAILED')
        for effect, status in ((ValueError('boom'), 'FAILED'), ([(AI, {})], 'READY')):
            with mock.patch('prescriptions.gemini.is_configured', return_value=True), \
                    mock.patch('prescriptions.gemini.generate_json', side_effect=effect), \
                    self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.as_doctor().post(url).status_code, 202)
            t.refresh_from_db()
            self.assertEqual(t.summary_status, status)


class SafetyTests(Base):
    def send(self, medicines, **kw):
        return self.as_doctor().post(f'/api/doctor/appointments/{self.appt.pk}/prescriptions/', {'medicines': medicines, **kw}, format='json')

    def test_families_and_brands(self):
        from .allergies import conflicts
        hit = lambda allergy, name, generic='': bool(conflicts([allergy], [{'name': name, 'generic_name': generic}]))
        for allergy, name in (('Penicillin', 'Augmentin 625'), ('allergic to penicillin', 'Amoxicillin'), ('Penicillin', 'Cefixime 200'),
                              ('sulfa drugs', 'Septran'), ('Brufen', 'Voveran 50'), ('Cetirizine', 'cetirizine 10mg')):
            self.assertTrue(hit(allergy, name), (allergy, name))
        self.assertTrue(hit('Penicillin', 'Some brand', 'Amoxicillin'))
        for allergy, name in (('Penicillin', 'Dolo 650'), ('Penicillin', 'Azithral'), ('No known allergies', 'Augmentin'),
                              ('peanuts', 'Dolo'), ('folic acid', 'Mefenamic acid')):
            self.assertFalse(hit(allergy, name), (allergy, name))

    def test_allergy_stops_the_send_until_the_doctor_confirms(self):
        mox = [{'name': 'Mox 500', 'dose_morning': 1}]
        r = self.send(mox, allergies=['Penicillin'])
        self.assertEqual((r.status_code, r.data['code'], r.data['conflicts'][0]['medicine']), (409, 'allergy_warning', 'Mox 500'))
        self.assertEqual(self.appt.consult_prescriptions.count(), 0)
        self.assertEqual(self.send(mox, allergies=['Penicillin'], allergies_checked=True).status_code, 201)

    def test_allergy_from_an_earlier_visit_is_remembered(self):
        old = DoctorAppointment.objects.create(doctor=self.doctor, patient=self.patient, patient_name='Ravi', mode='VIDEO', status='COMPLETED',
                                               date=business_today() - dt.timedelta(days=9), start_time=dt.time(9), end_time=dt.time(9, 15))
        call = ConsultationCall.objects.create(appointment=old, exi_call_id=uuid.uuid4(), status='ended')
        ConsultationTranscript.objects.create(call=call, exi_transcript_id=uuid.uuid4(), summary={'allergies': ['Penicillin']}, summary_status='READY')
        self.assertEqual(self.send([{'name': 'Augmentin', 'dose_morning': 1}]).data['code'], 'allergy_warning')

    def test_a_medicine_needs_a_dose_or_an_instruction(self):
        self.assertEqual(self.send([{'name': 'Cetirizine'}]).data['code'], 'dose_missing')
        self.assertEqual(self.send([{'name': 'Cream', 'instructions': 'Thin layer at night'}]).status_code, 201)
        self.assertEqual(self.send([{'name': 'ORS', 'frequency': 'AS_NEEDED'}]).status_code, 201)


class HealthCardSharingTests(Base):
    def setUp(self):
        super().setUp()
        from accounts.models import HealthCardProfile, HealthMetricHistory, ensure_health_card_tables
        ensure_health_card_tables()
        HealthCardProfile.objects.create(user=self.patient, blood_group='B+', bp_systolic=150, bp_diastolic=95,
                                         emergency_contact_name='Lakshmi', emergency_contact_phone='9000012345')
        self.taken = timezone.now() - dt.timedelta(days=90)
        HealthMetricHistory.objects.create(user=self.patient, category='VITALS', metric_name='bp', metric_value=150,
                                           secondary_value=95, recorded_at=self.taken)

    def move(self, hours):
        """Put the slot [hours] from now."""
        self.appt.refresh_from_db()
        at = (timezone.now() + dt.timedelta(hours=hours)).astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30)))
        self.appt.date, self.appt.start_time = at.date(), at.time().replace(microsecond=0)
        self.appt.end_time = self.appt.start_time
        self.appt.save()

    def share(self, value, user=None):
        return self.as_patient(user).post(f'/api/doctor-appointments/{self.appt.pk}/health-card/', {'share': value}, format='json')

    def card(self):
        return self.as_doctor().get(f'/api/doctor/appointments/{self.appt.pk}/patient-history/').data['history']['health_card']

    def test_hidden_until_the_patient_agrees_and_again_after_they_withdraw(self):
        self.move(0)
        self.assertEqual(self.card(), {'state': 'NOT_SHARED', 'opens_at': None, 'readings': []})
        r = self.share(True)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['appointment']['health_card_shared'])
        card = self.card()
        self.assertEqual(card['state'], 'OPEN')
        self.assertEqual([(x['label'], x['value']) for x in card['readings']],
                         [('Blood group', 'B+'), ('Blood pressure', '150/95 mmHg')])
        self.assertEqual(card['readings'][1]['recorded_at'], self.taken)   # an old reading says so
        self.assertNotIn('Lakshmi', json.dumps(card, default=str))
        self.share(False)
        self.assertEqual(self.card()['state'], 'NOT_SHARED')

    def test_only_around_the_consultation(self):
        self.move(5)
        self.share(True)
        self.assertEqual((self.card()['state'], self.card()['readings']), ('NOT_YET', []))
        self.move(-48)
        self.assertEqual((self.card()['state'], self.card()['readings']), ('EXPIRED', []))
        self.assertEqual(self.share(False).status_code, 200)   # withdrawing always works
        self.assertEqual(self.share(True).data['code'], 'closed')
        self.move(0)
        self.share(True)
        DoctorAppointment.objects.filter(pk=self.appt.pk).update(status='CANCELLED')
        self.assertEqual(self.card()['readings'], [])

    def test_not_for_family_members_or_by_others(self):
        from accounts.models import FamilyMember
        self.move(0)
        self.assertEqual(self.share(True, self.stranger).status_code, 404)
        self.assertEqual(self.share('yes').status_code, 400)
        child = FamilyMember.objects.create(user=self.patient, name='Asha', relationship='CHILD', gender='FEMALE')
        DoctorAppointment.objects.filter(pk=self.appt.pk).update(family_member=child, patient_name='Asha')
        self.assertEqual(self.share(True).data['code'], 'health_card_not_shareable')
        child.delete()
        self.assertEqual(self.share(True).data['code'], 'health_card_not_shareable')


class FcmCallMessageTests(TestCase):
    def test_android_ring_is_data_only_and_short_lived(self):
        from push.fcm import build_message
        msg = build_message('tok', 'ANDROID', 'Dr', 'Incoming', {'type': 'INCOMING_CALL', 'link': '/x'})['message']
        self.assertNotIn('notification', msg)
        self.assertEqual(msg['android'], {'priority': 'high', 'ttl': '60s'})
        web = build_message('tok', 'WEB', 'Dr', 'Incoming', {'type': 'INCOMING_CALL', 'link': '/x', 'appointment_id': 5})['message']
        self.assertEqual(web['webpush']['headers'], {'Urgency': 'high', 'TTL': '60'})
        self.assertEqual(web['data']['appointment_id'], '5')
        ios = build_message('tok', 'IOS', 'Dr', 'Incoming', {'type': 'INCOMING_CALL', 'link': '/x'})['message']
        self.assertIn('notification', ios)
