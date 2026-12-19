import datetime as dt
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from partners.models import business_today

from .models import Doctor, DoctorAppointment, DoctorAvailability, DoctorTimeOff, Specialization
from .scheduling import SlotEngine

User = get_user_model()


class Base(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = User.objects.create_user(phone_number='+919000000001', password='adminpass1', role='ADMIN', is_staff=True)
        self.patient = User.objects.create_user(phone_number='+919000000002', first_name='Ravi', is_phone_verified=True)
        self.other_patient = User.objects.create_user(phone_number='+919000000003', first_name='Sita', is_phone_verified=True)
        self.spec = Specialization.objects.create(name='General Physician')
        self.doctor = Doctor.objects.create(
            full_name='Anita Rao', registration_number='TSMC-1001', phone='+919100000001',
            city='Hyderabad', video_fee=300, clinic_fee=500, slot_duration_minutes=15, status='ACTIVE',
            experience_years=10,
        )
        self.doctor.specializations.add(self.spec)
        self.day = business_today() + dt.timedelta(days=2)
        DoctorAvailability.objects.create(doctor=self.doctor, weekday=self.day.weekday(),
                                          start_time=dt.time(10, 0), end_time=dt.time(11, 0))

    def book(self, user=None, start='10:00', mode='VIDEO', day=None, **extra):
        self.client.force_authenticate(user or self.patient)
        return self.client.post('/api/doctor-appointments/', {
            'doctor_id': self.doctor.id, 'date': (day or self.day).isoformat(),
            'start_time': start, 'mode': mode, **extra,
        }, format='json')


class SlotEngineTests(Base):
    def test_slots_from_weekly_window(self):
        slots = SlotEngine(self.doctor, self.day).available(self.day)
        self.assertEqual([s['start_time'].strftime('%H:%M') for s in slots], ['10:00', '10:15', '10:30', '10:45'])

    def test_buffer_between_consultations(self):
        self.doctor.buffer_minutes = 5
        self.doctor.save()
        slots = SlotEngine(self.doctor, self.day).available(self.day)
        self.assertEqual([s['start_time'].strftime('%H:%M') for s in slots], ['10:00', '10:20', '10:40'])

    def test_partial_time_off_blocks_overlapping_slots(self):
        DoctorTimeOff.objects.create(doctor=self.doctor, start_date=self.day, end_date=self.day,
                                     start_time=dt.time(10, 10), end_time=dt.time(10, 35))
        slots = SlotEngine(self.doctor, self.day).available(self.day)
        self.assertEqual([s['start_time'].strftime('%H:%M') for s in slots], ['10:45'])

    def test_full_day_off(self):
        DoctorTimeOff.objects.create(doctor=self.doctor, start_date=self.day, end_date=self.day)
        self.assertEqual(SlotEngine(self.doctor, self.day).available(self.day), [])

    def test_beyond_booking_window(self):
        far = self.day + dt.timedelta(days=70)
        DoctorAvailability.objects.create(doctor=self.doctor, weekday=far.weekday(), start_time=dt.time(9), end_time=dt.time(10))
        self.assertEqual(SlotEngine(self.doctor, far).available(far), [])

    def test_mode_restricted_window(self):
        DoctorAvailability.objects.all().update(mode='CLINIC')
        self.assertEqual(SlotEngine(self.doctor, self.day).available(self.day, 'VIDEO'), [])
        self.assertEqual(len(SlotEngine(self.doctor, self.day).available(self.day, 'CLINIC')), 4)


class PublicApiTests(Base):
    def test_listing_hides_pending_and_shows_next_available(self):
        Doctor.objects.create(full_name='Hidden', registration_number='X-2', phone='+919100000002', status='PENDING')
        res = self.client.get('/api/doctors/?specialization=general-physician&city=hyderabad')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['count'], 1)
        card = res.data['doctors'][0]
        self.assertEqual(card['name'], 'Dr. Anita Rao')
        self.assertEqual(card['next_available']['date'], self.day.isoformat())
        self.assertNotIn('registration_number', card)

    def test_search_strips_dr_prefix(self):
        self.assertEqual(self.client.get('/api/doctors/?search=Dr. anita').data['count'], 1)

    def test_slots_endpoint_picks_first_free_day(self):
        res = self.client.get(f'/api/doctors/{self.doctor.slug}/slots/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['date'], self.day.isoformat())
        self.assertEqual(res.data['count'], 4)
        self.assertEqual(len(res.data['slots_by_day_part']['MORNING']), 4)
        self.assertEqual(len(res.data['calendar']), 7)

    def test_specializations_with_counts(self):
        res = self.client.get('/api/doctors/specializations/')
        self.assertEqual(res.data['specializations'][0]['doctor_count'], 1)


class BookingTests(Base):
    def test_book_success_and_slot_disappears(self):
        res = self.book()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['appointment']['fee'], '300.00')
        self.assertTrue(res.data['appointment']['reference'].startswith('APT-'))
        slots = self.client.get(f'/api/doctors/{self.doctor.id}/slots/?date={self.day}').data['slots']
        self.assertNotIn('10:00', [s['start_time'] for s in slots])

    def test_health_card_is_shared_only_when_asked_and_only_your_own(self):
        res = self.book()
        self.assertFalse(res.data['appointment']['health_card_shared'])
        res = self.book(user=self.other_patient, start='10:30', share_health_card=True)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data['appointment']['health_card_shared'])
        from accounts.models import FamilyMember
        m = FamilyMember.objects.create(user=self.other_patient, name='Asha', relationship='CHILD', gender='FEMALE')
        res = self.book(user=self.other_patient, start='10:45', share_health_card=True, family_member_id=m.pk)
        self.assertEqual((res.status_code, res.data['code']), (400, 'health_card_not_shareable'))

    def test_double_booking_rejected(self):
        self.assertEqual(self.book().status_code, 201)
        res = self.book(user=self.other_patient)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'slot_taken')

    def test_db_constraint_backstop(self):
        """Even if the slot check is bypassed (race), the unique index refuses a second booking."""
        self.assertEqual(self.book().status_code, 201)
        with mock.patch('doctors.scheduling.SlotEngine.find', return_value={
            'start_time': dt.time(10), 'end_time': dt.time(10, 15), 'modes': ['VIDEO']}):
            res = self.book(user=self.other_patient)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(DoctorAppointment.objects.filter(status='BOOKED').count(), 1)

    def test_same_patient_same_doctor_same_day_rejected(self):
        self.book()
        res = self.book(start='10:30')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'duplicate')

    def test_invalid_start_time_and_mode(self):
        self.assertEqual(self.book(start='10:05').status_code, 409)
        self.doctor.offers_video = False
        self.doctor.save()
        self.assertEqual(self.book(mode='VIDEO').status_code, 400)

    def test_past_slot_not_bookable(self):
        today = business_today()
        DoctorAvailability.objects.create(doctor=self.doctor, weekday=today.weekday(), start_time=dt.time(0, 0), end_time=dt.time(0, 30))
        self.assertEqual(self.book(start='00:00', day=today).status_code, 409)

    def test_requires_login(self):
        res = APIClient().post('/api/doctor-appointments/', {}, format='json')
        self.assertEqual(res.status_code, 401)

    def test_cancel_frees_slot(self):
        appt_id = self.book().data['appointment']['id']
        res = self.client.post(f'/api/doctor-appointments/{appt_id}/cancel/', {'reason': 'busy'}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.book(user=self.other_patient).status_code, 201)

    def test_cancel_cutoff(self):
        appt_id = self.book().data['appointment']['id']
        DoctorAppointment.objects.filter(pk=appt_id).update(date=business_today(), start_time=(timezone.localtime() + dt.timedelta(minutes=10)).time())
        with self.settings(TIME_ZONE='Asia/Kolkata'):
            res = self.client.post(f'/api/doctor-appointments/{appt_id}/cancel/', format='json')
        self.assertEqual(res.status_code, 409)

    def test_reschedule_and_limit(self):
        appt_id = self.book().data['appointment']['id']
        url = f'/api/doctor-appointments/{appt_id}/reschedule/'
        self.assertEqual(self.client.post(url, {'date': self.day, 'start_time': '10:15'}, format='json').status_code, 200)
        self.assertEqual(self.client.post(url, {'date': self.day, 'start_time': '10:30'}, format='json').status_code, 200)
        res = self.client.post(url, {'date': self.day, 'start_time': '10:45'}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'limit')
        # 10:00 and 10:15 are free again
        self.assertEqual(self.book(user=self.other_patient, start='10:00').status_code, 201)

    def test_other_patient_cannot_see_or_cancel(self):
        appt_id = self.book().data['appointment']['id']
        self.client.force_authenticate(self.other_patient)
        self.assertEqual(self.client.get(f'/api/doctor-appointments/{appt_id}/').status_code, 404)
        self.assertEqual(self.client.post(f'/api/doctor-appointments/{appt_id}/cancel/').status_code, 404)


class AdminAndDoctorPortalTests(Base):
    def admin_create(self, **extra):
        self.client.force_authenticate(self.admin)
        body = {
            'full_name': 'Dr. Kiran Kumar', 'registration_number': 'apmc-77', 'phone': '9876543210',
            'specialization_ids': [self.spec.id], 'city': ' Bangalore ', 'video_fee': 400, 'clinic_fee': 600,
            'languages': 'english, telugu, English',
            'windows': [{'weekday': 'MON', 'start_time': '09:00', 'end_time': '12:00'}],
            **extra,
        }
        return self.client.post('/api/admin/doctors/', body, format='json')

    def test_admin_create_doctor_then_doctor_logs_in(self):
        res = self.admin_create()
        self.assertEqual(res.status_code, 201, res.data)
        d = res.data['doctor']
        self.assertEqual(d['full_name'], 'Kiran Kumar')
        self.assertEqual(d['registration_number'], 'APMC-77')
        self.assertEqual(d['languages'], ['English', 'Telugu'])
        self.assertTrue(d['stats']['has_schedule'])
        login = res.data['login']
        self.assertTrue(login['password'])

        c = APIClient()
        res = c.post('/api/doctor/login/', {'phone_number': '9876543210', 'password': login['password']}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")
        self.assertEqual(c.get('/api/doctor/dashboard/').status_code, 200)
        self.assertEqual(len(c.get('/api/doctor/schedule/').data['days'][0]['windows']), 1)

    def test_changing_doctor_phone_moves_their_login(self):
        res = self.admin_create()
        doc_id, pw = res.data['doctor']['id'], res.data['login']['password']
        res = self.client.patch(f'/api/admin/doctors/{doc_id}/', {'phone': '9876500000'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn('+919876500000', res.data['message'])
        self.assertEqual(res.data['doctor']['login']['phone_number'], '+919876500000')
        login = lambda ph: APIClient().post('/api/doctor/login/', {'phone_number': ph, 'password': pw}, format='json')
        self.assertEqual(login('9876500000').status_code, 200)
        self.assertNotEqual(login('9876543210').status_code, 200)

    def test_doctor_phone_cannot_take_another_accounts_login(self):
        res = self.admin_create()
        doc_id = res.data['doctor']['id']
        res = self.client.patch(f'/api/admin/doctors/{doc_id}/', {'phone': self.patient.phone_number}, format='json')
        self.assertEqual(res.status_code, 400, res.data)
        doctor = Doctor.objects.get(pk=doc_id)
        self.assertEqual(doctor.phone[-10:], '9876543210')
        self.assertEqual(doctor.user.phone_number, '+919876543210')

    def test_resaving_same_phone_fixes_out_of_sync_login(self):
        res = self.admin_create()
        doctor = Doctor.objects.get(pk=res.data['doctor']['id'])
        doctor.user.phone_number = '+919876543299'  # drifted before the sync existed
        doctor.user.save()
        res = self.client.patch(f'/api/admin/doctors/{doctor.id}/', {'phone': doctor.phone}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        doctor.user.refresh_from_db()
        self.assertEqual(doctor.user.phone_number, '+919876543210')

    def test_admin_endpoints_need_admin(self):
        self.client.force_authenticate(self.patient)
        self.assertEqual(self.client.get('/api/admin/doctors/').status_code, 403)
        self.assertEqual(self.admin_create().status_code, 201)  # admin_create re-auths as admin

    def test_duplicate_registration_number(self):
        self.admin_create()
        res = self.admin_create(phone='9876500000', registration_number='APMC-77')
        self.assertEqual(res.status_code, 400)

    def test_suspended_doctor_cannot_login_and_is_hidden(self):
        pw = self.admin_create().data['login']['password']
        doc = Doctor.objects.get(registration_number='APMC-77')
        self.client.patch(f'/api/admin/doctors/{doc.id}/', {'status': 'SUSPENDED'}, format='json')
        res = APIClient().post('/api/doctor/login/', {'phone_number': '+919876543210', 'password': pw}, format='json')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(APIClient().get(f'/api/doctors/{doc.id}/').status_code, 404)

    def test_doctor_on_existing_patient_account_stays_patient(self):
        # Admin adds a doctor whose mobile is already a patient's login.
        res = self.admin_create(phone=self.patient.phone_number, registration_number='APMC-88')
        self.assertEqual(res.status_code, 201, res.data)
        pw = res.data['login']['password']
        self.assertTrue(pw)  # the OTP-only patient had no password, so one is issued

        self.patient.refresh_from_db()
        self.assertEqual(self.patient.role, 'PATIENT')  # patient login keeps landing in the patient app

        # Same person can still open the doctor portal with the issued password ...
        res = APIClient().post('/api/doctor/login/', {'phone_number': self.patient.phone_number, 'password': pw},
                               format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['user']['is_doctor'])
        # ... and keeps using patient features.
        self.assertEqual(self.book().status_code, 201)

        # Deleting the doctor profile leaves the patient account untouched.
        self.client.force_authenticate(self.admin)
        doc = Doctor.objects.get(registration_number='APMC-88')
        self.assertEqual(self.client.delete(f'/api/admin/doctors/{doc.id}/').status_code, 200)
        self.patient.refresh_from_db()
        self.assertEqual(self.patient.role, 'PATIENT')

    def test_patient_cannot_use_doctor_portal(self):
        self.client.force_authenticate(self.patient)
        self.assertEqual(self.client.get('/api/doctor/me/').status_code, 403)

    def test_delete_with_history_refused(self):
        self.book()
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete(f'/api/admin/doctors/{self.doctor.id}/').status_code, 409)


class DoctorPortalTests(Base):
    def setUp(self):
        super().setUp()
        self.doc_user = User.objects.create_user(phone_number='+919100000001', password='docpass123', role='DOCTOR')
        self.doctor.user = self.doc_user
        self.doctor.save()

    def as_doctor(self):
        self.client.force_authenticate(self.doc_user)

    def test_schedule_overlap_rejected(self):
        self.as_doctor()
        res = self.client.put('/api/doctor/schedule/', {'windows': [
            {'weekday': 'MON', 'start_time': '09:00', 'end_time': '12:00'},
            {'weekday': 'MON', 'start_time': '11:00', 'end_time': '13:00'},
        ]}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('overlaps', res.data['message'])

    def test_schedule_change_warns_about_orphaned_appointments(self):
        self.book()
        self.as_doctor()
        res = self.client.put('/api/doctor/schedule/', {'windows': []}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.data['appointments_outside_schedule']), 1)
        self.assertEqual(DoctorAppointment.objects.get().status, 'BOOKED')

    def test_time_off_conflicts_then_cancel_conflicting(self):
        self.book()
        self.as_doctor()
        body = {'start_date': self.day.isoformat(), 'reason': 'Conference'}
        res = self.client.post('/api/doctor/time-off/', body, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(len(res.data['conflicts']), 1)
        res = self.client.post('/api/doctor/time-off/', {**body, 'cancel_conflicting': True}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        appt = DoctorAppointment.objects.get()
        self.assertEqual((appt.status, appt.cancelled_by), ('CANCELLED', 'DOCTOR'))
        self.assertTrue(self.patient.notifications.filter(notification_type='DOCTOR_APPOINTMENT', title='Appointment cancelled').exists())

    def test_day_view_shows_booked_and_blocked(self):
        self.book()
        DoctorTimeOff.objects.create(doctor=self.doctor, start_date=self.day, end_date=self.day,
                                     start_time=dt.time(10, 30), end_time=dt.time(11))
        self.as_doctor()
        res = self.client.get(f'/api/doctor/slots/?date={self.day}')
        statuses = [s['status'] for s in res.data['days'][0]['slots']]
        self.assertEqual(statuses, ['BOOKED', 'AVAILABLE', 'BLOCKED', 'BLOCKED'])
        self.assertEqual(res.data['days'][0]['slots'][0]['appointment']['patient_name'], 'Ravi')

    def test_cannot_complete_before_start_and_doctor_cancel_needs_reason(self):
        appt_id = self.book().data['appointment']['id']
        self.as_doctor()
        url = f'/api/doctor/appointments/{appt_id}/action/'
        self.assertEqual(self.client.post(url, {'action': 'complete'}, format='json').status_code, 409)
        self.assertEqual(self.client.post(url, {'action': 'cancel'}, format='json').status_code, 400)
        res = self.client.post(url, {'action': 'cancel', 'reason': 'Emergency'}, format='json')
        self.assertEqual(res.status_code, 200)

    def test_complete_after_start(self):
        appt_id = self.book().data['appointment']['id']
        DoctorAppointment.objects.filter(pk=appt_id).update(date=business_today() - dt.timedelta(days=1))
        self.as_doctor()
        res = self.client.post(f'/api/doctor/appointments/{appt_id}/action/',
                               {'action': 'complete', 'notes': 'Rest 3 days', 'payment_status': 'PAID'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['appointment']['status'], 'COMPLETED')
        dash = self.client.get('/api/doctor/dashboard/').data
        self.assertIn('this_month', dash)

    def test_doctor_cannot_edit_protected_fields(self):
        self.as_doctor()
        res = self.client.patch('/api/doctor/me/', {'status': 'ACTIVE', 'full_name': 'X', 'bio': 'Hello', 'is_featured': True}, format='json')
        self.assertEqual(res.status_code, 200)
        self.doctor.refresh_from_db()
        self.assertEqual((self.doctor.full_name, self.doctor.bio, self.doctor.is_featured), ('Anita Rao', 'Hello', False))

    def test_doctor_sees_only_own_appointments(self):
        appt_id = self.book().data['appointment']['id']
        other = Doctor.objects.create(full_name='Other', registration_number='O-1', phone='+919100000099', status='ACTIVE',
                                      user=User.objects.create_user(phone_number='+919100000099', password='x' * 10, role='DOCTOR'))
        self.client.force_authenticate(other.user)
        self.assertEqual(self.client.get(f'/api/doctor/appointments/{appt_id}/').status_code, 404)
