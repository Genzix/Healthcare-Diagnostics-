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
from .models import ConsultationCall, ConsultationRecording, ConsultationTranscript, ExiWebhookDelivery, SuggestedTest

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
