"""Site-wide notifications: push policy, portal links, admin alerts, preferences and upcoming reminders."""
import datetime as dt
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from bookings.models import Booking, Notification
from bookings.notifications import _deliver_push, link_for, notify, notify_admins
from bookings import tests as booking_tests   # module import: don't re-collect its TestCases
from doctors.models import Doctor, DoctorAppointment
from partners.models import business_tz

from . import upcoming
from .models import NotificationPreference, SentReminder

User = get_user_model()


def _user(phone, **kw):
    return User.objects.create_user(phone_number=phone, is_phone_verified=True, **kw)


class PolicyTests(TestCase):
    def setUp(self):
        self.u = _user('+919811100061', first_name='P')

    def test_every_type_pushes_by_default(self):
        n = notify(self.u, 'SAMPLE_COLLECTED', 'Sample collected', 'msg')
        self.assertEqual(n.push_status, 'PENDING')

    def test_in_app_only_types_and_explicit_opt_out(self):
        self.assertEqual(notify(self.u, 'REPORT_DOWNLOADED', 't', 'm').push_status, 'NOT_REQUESTED')
        self.assertEqual(notify(self.u, 'BOOKING_CANCELLED', 't', 'm', push=False).push_status, 'NOT_REQUESTED')

    def test_links_follow_the_recipients_portal(self):
        self.assertEqual(link_for('NEW_BOOKING', 'PARTNER', ref='BK1'), '/partner/bookings?q=BK1')
        self.assertEqual(link_for('DOCTOR_APPOINTMENT', 'DOCTOR', ref='2026-12-20'), '/doctor/appointments?date=2026-12-20')
        self.assertEqual(link_for('ADMIN_BOOKING', 'ADMIN', ref='BK1'), '/admin/bookings?q=BK1')
        self.assertEqual(link_for('DOCTOR_APPOINTMENT', 'PATIENT'), '/appointments')
        self.assertEqual(link_for('MEDICINE_REMINDER', 'PATIENT'), '/profile#medicines')

    def test_muted_category_skips_push_for_that_portal_only(self):
        NotificationPreference.objects.create(user=self.u, muted=['PARTNER:BOOKINGS'])
        backend = mock.Mock()
        backend.send.return_value = True
        with mock.patch('bookings.notifications._backend', return_value=backend):
            lab = notify(self.u, 'NEW_BOOKING', 'New booking', 'm', audience='PARTNER')
            mine = notify(self.u, 'PARTNER_CONFIRMATION', 'Confirmed', 'm')
            _deliver_push(lab.pk)
            _deliver_push(mine.pk)
        lab.refresh_from_db(), mine.refresh_from_db()
        self.assertEqual((lab.push_status, lab.push_error), ('SKIPPED', 'muted by user'))
        self.assertEqual(mine.push_status, 'SENT')
        self.assertEqual(backend.send.call_count, 1)

    def test_push_carries_link_and_tag(self):
        backend = mock.Mock()
        backend.send.return_value = True
        n = notify(self.u, 'DOCTOR_APPOINTMENT', 'New appointment', 'm', audience='DOCTOR', link='/doctor/appointments?date=2026-12-20')
        with mock.patch('bookings.notifications._backend', return_value=backend):
            _deliver_push(n.pk)
        data = backend.send.call_args[0][3]
        self.assertEqual(data['link'], '/doctor/appointments?date=2026-12-20')
        self.assertEqual(data['audience'], 'DOCTOR')
        self.assertEqual(data['tag'], f'n-{n.pk}')

    def test_admin_alerts_reach_every_active_admin(self):
        a1 = _user('+919811100062', role='ADMIN')
        _user('+919811100063', role='ADMIN', is_active=False)
        root = User.objects.create_superuser(phone_number='+919811100064', password='x-pass-123')
        out = notify_admins('SUPPORT_INQUIRY', 'New question', 'm')
        self.assertEqual({n.user_id for n in out}, {a1.pk, root.pk})
        self.assertTrue(all(n.audience == 'ADMIN' and n.link == '/admin' for n in out))


class ApiTests(TestCase):
    def setUp(self):
        self.u = _user('+919811100071', first_name='P')
        self.admin = _user('+919811100072', role='ADMIN')
        self.client = APIClient()

    def test_list_filters_by_audience_and_returns_link(self):
        notify(self.u, 'PARTNER_CONFIRMATION', 'mine', 'm')
        notify(self.u, 'NEW_BOOKING', 'lab', 'm', audience='PARTNER')
        self.client.force_authenticate(self.u)
        res = self.client.get('/api/notifications/?audience=PARTNER')
        self.assertEqual([n['title'] for n in res.data['notifications']], ['lab'])
        self.assertEqual(res.data['notifications'][0]['link'], '/partner/bookings')
        self.assertEqual(res.data['unread_count'], 1)
        self.client.post('/api/notifications/mark-all-read/', {'audience': 'PARTNER'}, format='json')
        self.assertEqual(Notification.objects.filter(user=self.u, is_read=False).count(), 1)   # patient one untouched

    def test_preferences_toggle_per_portal(self):
        self.client.force_authenticate(self.u)
        res = self.client.get('/api/push/preferences/?portal=PATIENT')
        self.assertEqual([c['key'] for c in res.data['categories']],
                         ['BOOKINGS', 'TEST_PROGRESS', 'APPOINTMENTS', 'MEDICINES', 'HEALTH'])
        res = self.client.post('/api/push/preferences/', {'portal': 'PATIENT', 'category': 'HEALTH', 'enabled': False}, format='json')
        self.assertFalse(next(c for c in res.data['categories'] if c['key'] == 'HEALTH')['enabled'])
        self.assertEqual(NotificationPreference.muted_for(self.u), {'PATIENT:HEALTH'})
        self.client.post('/api/push/preferences/', {'portal': 'PATIENT', 'category': 'HEALTH', 'enabled': True}, format='json')
        self.assertEqual(NotificationPreference.muted_for(self.u), set())

    def test_preferences_reject_other_portals_categories(self):
        self.client.force_authenticate(self.u)
        res = self.client.post('/api/push/preferences/', {'portal': 'PARTNER', 'category': 'MEDICINES', 'enabled': False}, format='json')
        self.assertEqual(res.status_code, 400)

    def test_admin_portal_only_for_admins(self):
        self.client.force_authenticate(self.u)
        self.assertEqual(self.client.get('/api/push/preferences/?portal=ADMIN').data['portal'], 'PATIENT')
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get('/api/push/preferences/?portal=ADMIN').data['categories'][0]['key'], 'ADMIN_ALERTS')

    def test_support_question_alerts_admins_and_receipts_the_patient(self):
        self.client.force_authenticate(self.u)
        res = self.client.post('/api/support/contact/', {'subject': 'Refund', 'message': 'Where is my refund?'}, format='json')
        self.assertEqual(res.status_code, 201)
        alert = Notification.objects.get(user=self.admin)
        self.assertEqual((alert.notification_type, alert.audience), ('SUPPORT_INQUIRY', 'ADMIN'))
        self.assertIn('Where is my refund?', alert.message)
        receipt = Notification.objects.get(user=self.u)
        self.assertEqual((receipt.notification_type, receipt.push_status), ('SUPPORT', 'NOT_REQUESTED'))


@booking_tests.override_settings(MEDIA_ROOT=booking_tests.TEST_MEDIA)
class BookingEventTests(TestCase):
    """Reuses the bookings test fixture (partner, slot, tests, patient)."""
    setUp = booking_tests.FullApplicationFlowTests.setUp
    pdf = staticmethod(booking_tests.FullApplicationFlowTests.pdf)
    run_lab_pipeline = booking_tests.FullApplicationFlowTests.run_lab_pipeline
    confirmed_booking = booking_tests.LabReportPipelineTests.confirmed_booking

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        booking_tests.shutil.rmtree(booking_tests.TEST_MEDIA, ignore_errors=True)

    def test_booking_alerts_partner_and_admins_with_their_links(self):
        admin = _user('+919811100081', role='ADMIN')
        b = self.confirmed_booking()
        lab = Notification.objects.get(user=self.partner_user, notification_type='NEW_BOOKING')
        self.assertEqual((lab.audience, lab.link), ('PARTNER', f'/partner/bookings?q={b.booking_id}'))
        ops = Notification.objects.get(user=admin, notification_type='ADMIN_BOOKING')
        self.assertEqual(ops.link, f'/admin/bookings?q={b.booking_id}')

    def test_lab_progress_now_pushes(self):
        b = self.run_lab_pipeline(self.confirmed_booking())
        rows = Notification.objects.filter(user=b.user, notification_type__in=('SAMPLE_COLLECTED', 'SAMPLE_RECEIVED', 'LAB_ANALYSIS'))
        self.assertEqual(rows.count(), 3)
        self.assertFalse(rows.filter(push_status='NOT_REQUESTED').exists())

    def test_patients_own_cancellation_is_in_app_only(self):
        from bookings.services import cancel_booking
        b = self.confirmed_booking()
        cancel_booking(Booking.objects.get(pk=b.pk), self.user, 'Travel')
        mine = Notification.objects.get(user=self.user, notification_type='BOOKING_CANCELLED')
        self.assertEqual(mine.push_status, 'NOT_REQUESTED')
        lab = Notification.objects.get(user=self.partner_user, notification_type='BOOKING_CANCELLED')
        self.assertEqual((lab.audience, lab.push_status), ('PARTNER', 'PENDING'))

    # ── upcoming reminders ──

    def _at(self, b, day, hh, mm=0):
        return dt.datetime.combine(day, dt.time(hh, mm), tzinfo=business_tz())

    def _schedule(self, b, day, t):
        Booking.objects.filter(pk=b.pk).update(booking_date=day, slot_start_time=t,
                                               confirmed_at=timezone.now() - dt.timedelta(days=2))

    def test_evening_before_with_fasting_then_soon_each_once(self):
        self.test1.fasting_required, self.test1.fasting_duration_hours = True, 10
        self.test1.save()
        b = self.confirmed_booking()
        visit = dt.date(2027, 1, 10)
        self._schedule(b, visit, dt.time(8, 0))
        evening = self._at(b, visit - dt.timedelta(days=1), 19, 0)
        with mock.patch('push.upcoming.timezone.now', return_value=evening):
            self.assertEqual(upcoming.send_lab_reminders(evening), 1)
            self.assertEqual(upcoming.send_lab_reminders(evening), 0)        # idempotent
        n = Notification.objects.get(user=self.user, notification_type='BOOKING_REMINDER')
        self.assertIn('Tomorrow at 8:00 AM', n.title)
        self.assertIn('no food after 10:00 PM tonight', n.message)
        soon = self._at(b, visit, 6, 30)
        self.assertEqual(upcoming.send_lab_reminders(soon), 1)
        self.assertEqual(upcoming.send_lab_reminders(soon + dt.timedelta(minutes=10)), 0)
        self.assertEqual(SentReminder.objects.count(), 2)

    def test_missed_windows_are_not_sent_late(self):
        b = self.confirmed_booking()
        visit = dt.date(2027, 1, 10)
        self._schedule(b, visit, dt.time(8, 0))
        self.assertEqual(upcoming.send_lab_reminders(self._at(b, visit - dt.timedelta(days=1), 23, 0)), 0)
        self.assertEqual(upcoming.send_lab_reminders(self._at(b, visit, 7, 30)), 0)   # inside the last hour

    def test_just_confirmed_booking_gets_no_redundant_reminder(self):
        b = self.confirmed_booking()
        visit = dt.date(2027, 1, 10)
        now = self._at(b, visit - dt.timedelta(days=1), 19, 0)
        Booking.objects.filter(pk=b.pk).update(booking_date=visit, slot_start_time=dt.time(8, 0),
                                               confirmed_at=now - dt.timedelta(minutes=10))
        self.assertEqual(upcoming.send_lab_reminders(now), 0)


class ConsultReminderTests(TestCase):
    def setUp(self):
        self.patient = _user('+919811100091', first_name='Ravi')
        self.doctor = Doctor.objects.create(full_name='Anita Rao', registration_number='TSMC-9001', phone='+919100000091',
                                            city='Hyderabad', video_fee=300, clinic_fee=500, status='ACTIVE')
        self.day = dt.date(2027, 1, 10)
        self.appt = DoctorAppointment.objects.create(doctor=self.doctor, patient=self.patient, patient_name='Ravi',
                                                     date=self.day, start_time=dt.time(17, 30), end_time=dt.time(17, 45),
                                                     mode='VIDEO')
        DoctorAppointment.objects.filter(pk=self.appt.pk).update(created_at=timezone.now() - dt.timedelta(days=3))

    def test_evening_and_soon(self):
        tz = business_tz()
        self.assertEqual(upcoming.send_consult_reminders(dt.datetime.combine(self.day - dt.timedelta(days=1), dt.time(20, 0), tzinfo=tz)), 1)
        self.assertEqual(upcoming.send_consult_reminders(dt.datetime.combine(self.day, dt.time(16, 40), tzinfo=tz)), 1)
        self.assertEqual(upcoming.send_consult_reminders(dt.datetime.combine(self.day, dt.time(16, 50), tzinfo=tz)), 0)
        titles = list(Notification.objects.filter(user=self.patient).order_by('pk').values_list('title', flat=True))
        self.assertEqual(titles, [f'Tomorrow at 5:30 PM: {self.doctor.display_name}', 'Video consult at 5:30 PM'])

    def test_cancelled_appointments_are_skipped(self):
        DoctorAppointment.objects.filter(pk=self.appt.pk).update(status='CANCELLED')
        tz = business_tz()
        self.assertEqual(upcoming.send_consult_reminders(dt.datetime.combine(self.day, dt.time(16, 40), tzinfo=tz)), 0)


class DoctorPortalLinkTests(TestCase):
    def test_doctor_side_notifications_open_the_doctor_portal(self):
        from doctors.services import _notify
        doc_user = _user('+919811100095', role='DOCTOR')
        appt = mock.Mock(date=dt.date(2027, 1, 10))
        _notify(doc_user, 'New appointment', 'm', appt=appt, to_doctor=True)
        n = Notification.objects.get(user=doc_user)
        self.assertEqual((n.audience, n.link), ('DOCTOR', '/doctor/appointments?date=2027-01-10'))
