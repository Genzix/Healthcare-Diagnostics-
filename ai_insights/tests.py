import datetime as dt
import shutil
import tempfile
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import FamilyMember
from bookings import workflow as wf
from bookings.models import Booking, BookingItem, Notification
from bookings.services import transition_booking
from doctors.models import Doctor, DoctorAppointment, DoctorAvailability, Specialization
from partners.models import DiagnosticPartner, business_today

from . import daily, engine, llm
from .models import DailyCheckIn, ReportInsight

User = get_user_model()
MEDIA = tempfile.mkdtemp(prefix='ai-insights-test-')
PDF = b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF'

GOOD = {
    'data_quality': 'SUFFICIENT', 'overall_status': 'NORMAL',
    'summary': 'Your blood sugar is high; other values look fine.',
    'findings': [
        {'test': 'CBC', 'parameter': 'Haemoglobin', 'value': '13.5', 'unit': 'g/dL', 'reference_range': '12-15',
         'flag': 'NORMAL', 'explanation': 'Normal.'},
        {'test': 'Glucose', 'parameter': 'Fasting Glucose', 'value': '410', 'unit': 'mg/dL', 'reference_range': '70-100',
         'flag': 'CRITICAL', 'explanation': 'Very high.'},
    ],
    'red_flags': [],
    'suggestions': [{'category': 'DIET', 'title': 'Cut sugary drinks', 'detail': 'Swap for water.', 'priority': 'HIGH'},
                    {'category': 'WEIRD', 'title': 'Walk daily', 'detail': '30 min.', 'priority': 'NOPE'}],
    'recommended_specialties': ['Endocrinology', 'Astrology'],
    'follow_up_tests': ['HbA1c'],
    'questions': [
        {'id': 'Fasting Status', 'question': 'Were you fasting for 8+ hours?', 'type': 'YES_NO', 'options': [],
         'reason': 'Fasting changes glucose.', 'required': False},
        {'id': 'meds', 'question': 'Which medicines do you take?', 'type': 'SINGLE_CHOICE', 'options': ['One'],
         'reason': 'x', 'required': False},
    ],
    'doctor_brief': 'FBS 410 mg/dL, critical.',
}

POOR = {**GOOD, 'data_quality': 'INSUFFICIENT', 'overall_status': 'ATTENTION', 'findings': [], 'questions': [],
        'summary': 'The report could not be read.'}


def fake_llm(*responses):
    calls = []
    seq = list(responses)

    def _call(system, user_content, schema_name, schema, **kw):
        calls.append({'schema': schema_name, 'content': user_content})
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, Exception):
            raise r
        return r, {'model': 'test-model', 'usage': {'total_tokens': 42}}
    return _call, calls


@override_settings(MEDIA_ROOT=MEDIA, OPENAI_API_KEY='sk-test', AI_INSIGHTS_RUN_MODE='sync')
class Base(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(phone_number='+919811100001', first_name='Ravi', gender='MALE',
                                             date_of_birth='1985-01-01', is_phone_verified=True)
        self.client.force_authenticate(self.user)
        self.lab_user = User.objects.create_user(phone_number='+919811100002', first_name='Lab', role='LAB_STAFF')
        self.partner = DiagnosticPartner.objects.create(
            user=self.lab_user, centre_name='Apex', license_number='L-1', contact_person='x', contact_phone='+919811100002',
            contact_email='a@x.com', address_line='Road', city='Hyderabad', state='TS', pincode='500081', status='ACTIVE')
        for name in ('General Physician', 'Endocrinology', 'Cardiology'):
            Specialization.objects.create(name=name)

    def booking(self, status=wf.REPORT_READY, paid=True, family_member=None, verified=True):
        b = Booking.objects.create(
            user=self.user, partner=self.partner, service_mode='CENTRE_VISIT',
            patient_type='FAMILY_MEMBER' if family_member else 'SELF', family_member=family_member,
            patient_name=family_member.name if family_member else 'Ravi', patient_age=40, patient_gender='MALE',
            patient_phone='+919811100001', booking_date=business_today(), slot_start_time=dt.time(9), slot_end_time=dt.time(10),
            total_amount=Decimal('500'), advance_amount_due=Decimal('150'), balance_amount_due=Decimal('350'),
            advance_amount_paid=Decimal('150'), balance_amount_paid=Decimal('350') if paid else Decimal('0'),
            payment_status='FULLY_PAID' if paid else 'ADVANCE_PAID', booking_status=status,
            report_file=SimpleUploadedFile('r.pdf', PDF, content_type='application/pdf'), report_file_sha256='abc',
            report_verified_at=timezone.now() if verified else None, report_verified_by_name='Dr Lab',
            report_released_at=timezone.now() if status == wf.REPORT_READY else None,
        )
        BookingItem.objects.create(booking=b, item_type='TEST', item_name='Fasting Glucose', price=Decimal('500'))
        return b

    def consent(self):
        res = self.client.post('/api/ai/consent/', {'accept': True}, format='json')
        self.assertEqual(res.status_code, 200, res.data)

    def get_insight(self, b):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.get(f'/api/ai/reports/{b.booking_id}/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn(res.data['insight']['status'], (ReportInsight.QUEUED, ReportInsight.CONSENT_REQUIRED, ReportInsight.DISABLED))
        # The review runs after commit; the client polls.
        return self.client.get(f'/api/ai/reports/{b.booking_id}/').data['insight']


class ReportReviewTests(Base):
    def test_release_without_consent_sends_nothing(self):
        call, calls = fake_llm(GOOD)
        b = self.booking(status=wf.REPORT_VERIFIED)
        with mock.patch.object(llm, 'complete_json', call), self.captureOnCommitCallbacks(execute=True):
            transition_booking(b, wf.REPORT_READY, actor=self.lab_user)
        self.assertEqual(ReportInsight.objects.get(booking=b).status, ReportInsight.CONSENT_REQUIRED)
        self.assertEqual(calls, [])

    def test_release_with_consent_reviews_and_sanitises(self):
        self.consent()
        call, calls = fake_llm(GOOD)
        b = self.booking(status=wf.REPORT_VERIFIED)
        with mock.patch.object(llm, 'complete_json', call), self.captureOnCommitCallbacks(execute=True):
            transition_booking(b, wf.REPORT_READY, actor=self.lab_user)
        i = ReportInsight.objects.get(booking=b)
        self.assertEqual(i.status, ReportInsight.READY)
        self.assertEqual(i.revision, 1)
        self.assertEqual(i.overall_status, 'URGENT')                     # CRITICAL value forces URGENT
        self.assertTrue(i.red_flags)
        self.assertEqual(i.findings[0]['flag'], 'CRITICAL')              # abnormal first
        self.assertEqual(i.recommended_specialties, ['Endocrinology'])  # unknown specialty dropped
        self.assertEqual(i.suggestions[1]['category'], 'OTHER')
        self.assertEqual(i.suggestions[1]['priority'], 'MEDIUM')
        q = {x['id']: x for x in i.questions}
        self.assertEqual(q['fasting_status']['options'], ['Yes', 'No'])
        self.assertEqual(q['meds']['type'], 'TEXT')                      # 1-option choice degraded to text
        # The PDF is sent; no patient name / phone in the text context.
        parts = calls[0]['content']
        self.assertEqual(parts[1]['type'], 'file')
        self.assertNotIn('Ravi', parts[0]['text'])
        self.assertNotIn('+9198111', parts[0]['text'])
        self.assertIn('Endocrinology', parts[0]['text'])
        self.assertTrue(Notification.objects.filter(user=self.user, notification_type='AI_INSIGHT').exists())

    def test_payload_has_disclaimer_and_hides_doctor_brief(self):
        self.consent()
        call, _ = fake_llm(GOOD)
        with mock.patch.object(llm, 'complete_json', call):
            data = self.get_insight(self.booking())
        self.assertIn('not a diagnosis', data['disclaimer'])
        self.assertNotIn('doctor_brief', data)
        self.assertEqual(data['abnormal_count'], 1)

    def test_unreadable_report_asks_questions_then_refines_with_answers(self):
        self.consent()
        call, calls = fake_llm(POOR, GOOD)
        b = self.booking()
        with mock.patch.object(llm, 'complete_json', call):
            data = self.get_insight(b)
            self.assertEqual(data['status'], ReportInsight.NEEDS_INFO)
            ids = [q['id'] for q in data['questions']]
            self.assertIn('reason_for_test', ids)
            with self.captureOnCommitCallbacks(execute=True):
                res = self.client.post(f'/api/ai/reports/{b.booking_id}/answers/',
                                       {'answers': {'reason_for_test': 'I have symptoms', 'symptoms': 'thirsty'}}, format='json')
        self.assertEqual(res.status_code, 202, res.data)
        i = ReportInsight.objects.get(booking=b)
        self.assertEqual(i.status, ReportInsight.READY)
        self.assertEqual(i.revision, 2)
        self.assertIn('I have symptoms', calls[1]['content'][0]['text'])   # answers reach the model
        answered = self.client.get(f'/api/ai/reports/{b.booking_id}/').data['insight']['answered']
        self.assertEqual({a['id'] for a in answered}, {'reason_for_test', 'symptoms'})

    def test_answer_validation(self):
        self.consent()
        call, _ = fake_llm(POOR)
        b = self.booking()
        with mock.patch.object(llm, 'complete_json', call):
            self.get_insight(b)
        url = f'/api/ai/reports/{b.booking_id}/answers/'
        self.assertEqual(self.client.post(url, {'answers': {'reason_for_test': 'Bored'}}, format='json').status_code, 400)
        self.assertEqual(self.client.post(url, {'answers': {'nope': 'x'}}, format='json').status_code, 400)
        res = self.client.post(url, {'answers': {'symptoms': 'none'}}, format='json')    # required one missing
        self.assertIn('Why was this test done', res.data['message'])

    def test_failure_is_retried_by_the_command_then_capped(self):
        self.consent()
        call, _ = fake_llm(llm.LLMError('boom', retryable=True))
        b = self.booking()
        with mock.patch.object(llm, 'complete_json', call):
            data = self.get_insight(b)
            self.assertEqual(data['status'], ReportInsight.FAILED)
            ReportInsight.objects.filter(booking=b).update(updated_at=timezone.now() - dt.timedelta(hours=1))
            call_command('process_ai_insights', stdout=StringIO())
            ReportInsight.objects.filter(booking=b).update(updated_at=timezone.now() - dt.timedelta(hours=1))
            call_command('process_ai_insights', stdout=StringIO())
            ReportInsight.objects.filter(booking=b).update(updated_at=timezone.now() - dt.timedelta(hours=1))
            out = StringIO()
            call_command('process_ai_insights', stdout=out)
        i = ReportInsight.objects.get(booking=b)
        self.assertEqual(i.attempts, 3)
        self.assertIn('completed=0 failed=0', out.getvalue())      # capped: not run again
        call, _ = fake_llm(GOOD)
        with mock.patch.object(llm, 'complete_json', call), self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f'/api/ai/reports/{b.booking_id}/generate/')   # manual retry resets
        self.assertEqual(res.status_code, 202)
        self.assertEqual(ReportInsight.objects.get(booking=b).status, ReportInsight.READY)

    @override_settings(OPENAI_API_KEY='')
    def test_without_key_reports_disabled(self):
        self.consent()
        data = self.get_insight(self.booking())
        self.assertEqual(data['status'], ReportInsight.DISABLED)
        res = self.client.post(f"/api/ai/reports/{Booking.objects.get().booking_id}/generate/")
        self.assertEqual(res.status_code, 503)

    def test_key_added_later_requeues_disabled(self):
        self.consent()
        b = self.booking()
        with override_settings(OPENAI_API_KEY=''):
            self.get_insight(b)
        call, _ = fake_llm(GOOD)
        with mock.patch.object(llm, 'complete_json', call):
            call_command('process_ai_insights', stdout=StringIO())
        self.assertEqual(ReportInsight.objects.get(booking=b).status, ReportInsight.READY)

    def test_unpaid_report_is_not_reviewed(self):
        self.consent()
        b = self.booking(paid=False)
        res = self.client.get(f'/api/ai/reports/{b.booking_id}/')
        self.assertEqual(res.status_code, 409)

    def test_withdrawing_consent_parks_queued_reviews(self):
        self.consent()
        b = self.booking()
        ReportInsight.objects.create(booking=b, user=self.user, status=ReportInsight.QUEUED)
        self.client.delete('/api/ai/consent/')
        self.assertEqual(ReportInsight.objects.get(booking=b).status, ReportInsight.CONSENT_REQUIRED)

    def test_other_users_report_is_not_found(self):
        b = self.booking()
        other = User.objects.create_user(phone_number='+919811100009', first_name='Eve')
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(f'/api/ai/reports/{b.booking_id}/').status_code, 404)

    def test_previous_report_of_same_patient_is_given_as_trend(self):
        self.consent()
        call, calls = fake_llm(GOOD)
        with mock.patch.object(llm, 'complete_json', call):
            self.get_insight(self.booking())
            kid = FamilyMember.objects.create(user=self.user, name='Kid', relationship='CHILD', date_of_birth='2015-01-01', gender='MALE')
            self.get_insight(self.booking(family_member=kid))      # different person: no trend
            self.get_insight(self.booking())
        self.assertNotIn('Fasting Glucose: 410', calls[1]['content'][0]['text'])
        self.assertIn('Fasting Glucose: 410', calls[2]['content'][0]['text'])


class DoctorSecondOpinionTests(Base):
    def setUp(self):
        super().setUp()
        self.endo = Doctor.objects.create(full_name='Endo', registration_number='R-1', phone='+919100000001',
                                          status='ACTIVE', video_fee=400, clinic_fee=600, experience_years=12)
        self.endo.specializations.add(Specialization.objects.get(name='Endocrinology'))
        self.gp = Doctor.objects.create(full_name='Gen', registration_number='R-2', phone='+919100000002',
                                        status='ACTIVE', video_fee=200, is_featured=True)
        self.gp.specializations.add(Specialization.objects.get(name='General Physician'))
        self.day = business_today() + dt.timedelta(days=2)
        for d in (self.endo, self.gp):
            DoctorAvailability.objects.create(doctor=d, weekday=self.day.weekday(), start_time=dt.time(10), end_time=dt.time(12))
        self.consent()
        call, _ = fake_llm(GOOD)
        self.b = self.booking()
        with mock.patch.object(llm, 'complete_json', call):
            self.get_insight(self.b)

    def test_recommended_doctors_follow_the_ai_specialty_with_fees_and_slot(self):
        res = self.client.get(f'/api/ai/reports/{self.b.booking_id}/doctors/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['match'], 'specialty')
        self.assertEqual([d['name'] for d in res.data['doctors']], ['Dr. Endo', 'Dr. Gen'])
        first = res.data['doctors'][0]
        self.assertEqual(first['consultation']['video']['fee'], 400.0)
        self.assertEqual(first['next_available']['date'], self.day.isoformat())

    def book(self, **extra):
        return self.client.post('/api/doctor-appointments/', {
            'doctor_id': self.endo.id, 'date': self.day.isoformat(), 'start_time': '10:00', 'mode': 'VIDEO', **extra,
        }, format='json')

    def test_share_reports_when_booking_and_doctor_sees_them_10_minutes_before(self):
        res = self.book(booking_ids=[self.b.pk])
        self.assertEqual(res.status_code, 201, res.data)
        appt = DoctorAppointment.objects.get()
        self.assertEqual(list(appt.shared_bookings.all()), [self.b])
        doc_user = User.objects.create_user(phone_number='+919100000011', first_name='Endo', role='DOCTOR')
        self.endo.user = doc_user
        self.endo.save()
        self.client.force_authenticate(doc_user)
        url = f'/api/doctor/appointments/{appt.pk}/reports/'
        early = appt.starts_at - dt.timedelta(minutes=30)
        with mock.patch('ai_insights.consult.timezone.now', return_value=early):
            res = self.client.get(url)
            self.assertFalse(res.data['access']['open'])
            self.assertEqual(res.data['reports'], [])
            self.assertEqual(res.data['shared_count'], 1)
            self.assertEqual(self.client.get(f'{url}{self.b.pk}/download/').status_code, 403)
        just_before = appt.starts_at - dt.timedelta(minutes=9)
        with mock.patch('ai_insights.consult.timezone.now', return_value=just_before):
            res = self.client.get(url)
            self.assertTrue(res.data['access']['open'])
            report = res.data['reports'][0]
            self.assertEqual(report['ai_review']['doctor_brief'], 'FBS 410 mg/dL, critical.')
            dl = self.client.get(f'{url}{self.b.pk}/download/')
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(b''.join(dl.streaming_content), PDF)

    def test_cannot_share_someone_elses_or_unreleased_report(self):
        kid = FamilyMember.objects.create(user=self.user, name='Kid', relationship='CHILD', date_of_birth='2015-01-01', gender='MALE')
        self.assertEqual(self.book(booking_ids=[self.b.pk], family_member_id=kid.pk).status_code, 400)  # report is Ravi's
        unpaid = self.booking(paid=False)
        self.assertEqual(self.book(booking_ids=[unpaid.pk]).status_code, 400)
        self.assertFalse(DoctorAppointment.objects.exists())

    def test_other_doctor_cannot_open_reports(self):
        self.book(booking_ids=[self.b.pk])
        appt = DoctorAppointment.objects.get()
        doc_user = User.objects.create_user(phone_number='+919100000012', first_name='Gen', role='DOCTOR')
        self.gp.user = doc_user
        self.gp.save()
        self.client.force_authenticate(doc_user)
        self.assertEqual(self.client.get(f'/api/doctor/appointments/{appt.pk}/reports/').status_code, 404)

    def test_prep_notification_once(self):
        self.book(booking_ids=[self.b.pk])
        appt = DoctorAppointment.objects.get()
        self.endo.user = User.objects.create_user(phone_number='+919100000013', first_name='Endo', role='DOCTOR')
        self.endo.save()
        at = appt.starts_at - dt.timedelta(minutes=5)
        for _ in range(2):
            with mock.patch('ai_insights.consult.timezone.now', return_value=at), \
                    mock.patch('ai_insights.management.commands.notify_consult_prep.timezone.now', return_value=at):
                call_command('notify_consult_prep', stdout=StringIO())
        self.assertEqual(Notification.objects.filter(user=self.endo.user, title='Reports ready for your next consult').count(), 1)


class DailyCheckInTests(Base):
    def test_rule_question_follows_report_findings_and_rotates(self):
        b = self.booking()
        ReportInsight.objects.create(booking=b, user=self.user, status=ReportInsight.READY, revision=1,
                                     generated_at=timezone.now(), findings=GOOD['findings'])
        day = business_today()
        if not day.toordinal() % 3:      # report topics drive 2 days of 3
            day += dt.timedelta(days=1)
        c = daily.todays_checkin(self.user, day)
        self.assertEqual(c.topic, 'glucose')
        self.assertEqual(c.source, DailyCheckIn.SOURCE_RULES)
        nxt = daily.todays_checkin(self.user, day + dt.timedelta(days=1))
        self.assertNotEqual(nxt.question, c.question)

    @override_settings(OPENAI_API_KEY='')
    def test_api_answer_and_streak(self):
        res = self.client.get('/api/ai/daily/')
        self.assertEqual(res.status_code, 200)
        q = res.data['checkin']
        self.assertEqual(q['tip'], '')                       # tip only after answering
        self.assertEqual(self.client.post('/api/ai/daily/answer/', {'answer': 'Maybe?'}, format='json').status_code, 400)
        DailyCheckIn.objects.create(user=self.user, date=business_today() - dt.timedelta(days=1), question='x',
                                    options=['Yes', 'No'], answer='Yes', answered_at=timezone.now())
        res = self.client.post('/api/ai/daily/answer/', {'answer': q['options'][0]}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['checkin']['tip'])
        self.assertEqual(res.data['streak'], 2)
        self.assertEqual(self.client.post('/api/ai/daily/answer/', {'answer': q['options'][0]}, format='json').status_code, 400)

    def test_ai_question_when_consented_and_fallback_on_error(self):
        self.consent()
        ai = {'topic': 'Hydration!', 'question': 'Water today?', 'answer_type': 'YES_NO', 'options': [], 'why': 'w', 'tip': 't'}
        call, _ = fake_llm(ai)
        with mock.patch.object(llm, 'complete_json', call):
            c = daily.todays_checkin(self.user)
        self.assertEqual((c.source, c.topic, c.options), ('AI', 'hydration', ['Yes', 'No']))
        call, _ = fake_llm(llm.LLMError('down'))
        with mock.patch.object(llm, 'complete_json', call):
            c2 = daily.todays_checkin(self.user, business_today() + dt.timedelta(days=1))
        self.assertEqual(c2.source, 'RULES')

    @override_settings(OPENAI_API_KEY='')
    def test_daily_push_command(self):
        self.booking()
        out = StringIO()
        call_command('send_daily_checkins', stdout=out)
        call_command('send_daily_checkins', stdout=out)
        self.assertEqual(Notification.objects.filter(user=self.user, notification_type='DAILY_CHECKIN').count(), 1)


@override_settings(OPENAI_API_KEY='sk-test')
class LLMClientTests(TestCase):
    def resp(self, code, body, headers=None):
        r = mock.Mock(status_code=code, headers=headers or {}, text='')
        r.json.return_value = body
        return r

    def test_retries_429_then_parses(self):
        ok = self.resp(200, {'model': 'm', 'usage': {}, 'choices': [{'finish_reason': 'stop', 'message': {'content': '{"a": 1}'}}]})
        with mock.patch('ai_insights.llm.requests.post', side_effect=[self.resp(429, {'error': {'message': 'slow'}}, {'retry-after': '0'}), ok]) as post, \
                mock.patch('ai_insights.llm.time.sleep'):
            data, meta = llm.complete_json('s', 'u', 'x', {'type': 'object'})
        self.assertEqual(data, {'a': 1})
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.kwargs['json']['response_format']['json_schema']['strict'], True)

    def test_400_is_not_retried_and_refusal_raises(self):
        with mock.patch('ai_insights.llm.requests.post', return_value=self.resp(400, {'error': {'message': 'bad'}})) as post:
            with self.assertRaises(llm.LLMError):
                llm.complete_json('s', 'u', 'x', {})
        self.assertEqual(post.call_count, 1)
        refusal = self.resp(200, {'choices': [{'finish_reason': 'stop', 'message': {'refusal': 'no', 'content': None}}]})
        with mock.patch('ai_insights.llm.requests.post', return_value=refusal):
            with self.assertRaises(llm.LLMError):
                llm.complete_json('s', 'u', 'x', {})

    @override_settings(OPENAI_API_KEY='')
    def test_unconfigured(self):
        self.assertFalse(llm.is_configured())
        with self.assertRaises(llm.LLMError):
            llm.complete_json('s', 'u', 'x', {})
