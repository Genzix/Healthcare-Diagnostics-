import datetime as dt
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Medication, MedicationDose, format_dose

User = get_user_model()


class FormatDoseTests(TestCase):
    def test_indian_notation(self):
        cases = {None: '0', 0: '0', 1: '1', Decimal('0.5'): '½', Decimal('1.5'): '1½', Decimal('0.25'): '¼', 2: '2'}
        for v, want in cases.items():
            self.assertEqual(format_dose(v), want, v)


class MedicationApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(phone_number='+919811100031', first_name='Asha', gender='FEMALE',
                                             date_of_birth='1990-01-01', is_phone_verified=True)
        self.client.force_authenticate(self.user)
        from .models import local_today
        self.today = local_today()

    def add(self, **body):
        res = self.client.post('/api/medications/', {'name': 'Dolo 650', **body}, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()['medication']

    def test_add_list_and_today(self):
        m = self.add(dose_morning='1', dose_night='1', duration_days=5, timing='AFTER_FOOD')
        self.assertEqual((m['dose_pattern'], m['timing_label'], m['days_left']), ('1-0-1', 'After food', 5))
        self.assertEqual(m['end_date'], (self.today + dt.timedelta(days=4)).isoformat())
        self.add(name='Crocin', frequency='AS_NEEDED')
        today = self.client.get('/api/medications/today/').json()
        self.assertEqual([x['name'] for x in today['medications']], ['Dolo 650'])   # SOS isn't scheduled
        self.assertEqual(today['progress'], {'taken': 0, 'total': 2})
        self.assertEqual(len(self.client.get('/api/medications/').json()['medications']), 2)

    def test_tick_and_untick_dose(self):
        m = self.add(dose_morning='1', dose_night='1')
        url = f"/api/medications/{m['id']}/doses/"
        res = self.client.post(url, {'slot': 'morning'}, format='json')
        self.assertEqual([t['taken'] for t in res.json()['medication']['today']], [True, False])
        self.client.post(url, {'slot': 'MORNING'}, format='json')    # idempotent
        self.assertEqual(self.client.get('/api/medications/today/').json()['progress'], {'taken': 1, 'total': 2})
        res = self.client.post(url, {'slot': 'MORNING', 'taken': False}, format='json')
        self.assertFalse(res.json()['medication']['today'][0]['taken'])

    def test_dose_validation(self):
        m = self.add(dose_morning='1')
        url = f"/api/medications/{m['id']}/doses/"
        self.assertEqual(self.client.post(url, {'slot': 'NIGHT'}, format='json').json()['code'], 'invalid_slot')
        tomorrow = (self.today + dt.timedelta(days=1)).isoformat()
        self.assertEqual(self.client.post(url, {'slot': 'MORNING', 'date': tomorrow}, format='json').json()['code'], 'invalid_date')

    def test_no_dose_written_is_one_any_slot(self):
        m = self.add()
        self.assertEqual(m['today'], [{'slot': 'ANY', 'dose': None, 'taken': False}])

    def test_weekly_only_on_its_day(self):
        m = self.add(frequency='WEEKLY', start_date=(self.today - dt.timedelta(days=1)).isoformat())
        self.assertEqual(m['today'], [])
        m = self.add(name='Vit D', frequency='WEEKLY', start_date=(self.today - dt.timedelta(days=7)).isoformat())
        self.assertEqual(len(m['today']), 1)

    def test_validation(self):
        bad = [{'dose_morning': '0.3'}, {'dose_morning': '11'}, {'name': ''}, {'timing': 'NOON'},
               {'start_date': '2026-05-10', 'end_date': '2026-05-01'}]
        for body in bad:
            res = self.client.post('/api/medications/', {'name': 'X', **body}, format='json')
            self.assertEqual(res.status_code, 400, body)

    def test_stop_moves_to_past_and_edit(self):
        m = self.add(dose_morning='1')
        self.client.post(f"/api/medications/{m['id']}/stop/")
        self.assertEqual(self.client.get('/api/medications/').json()['medications'], [])
        past = self.client.get('/api/medications/?status=past').json()['medications']
        self.assertEqual([x['id'] for x in past], [m['id']])
        res = self.client.patch(f"/api/medications/{m['id']}/", {'dose_night': '1'}, format='json')
        self.assertEqual(res.json()['medication']['dose_pattern'], '1-0-1')

    def test_private(self):
        m = self.add()
        other = User.objects.create_user(phone_number='+919811100032', first_name='B', gender='MALE',
                                         date_of_birth='1990-01-01', is_phone_verified=True)
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(f"/api/medications/{m['id']}/").status_code, 404)
        self.assertEqual(self.client.get('/api/medications/').json()['medications'], [])
        self.assertEqual(self.client.delete(f"/api/medications/{m['id']}/").status_code, 404)
        self.assertTrue(Medication.objects.filter(pk=m['id']).exists())


class ReminderTests(TestCase):
    """medications/reminders.py: suggested times, grouping, idempotency, follow-up, refill."""

    def setUp(self):
        from bookings.models import Notification
        from partners.models import business_tz
        from .models import ReminderSettings, local_today
        self.Notification, self.tz = Notification, business_tz()
        self.user = User.objects.create_user(phone_number='+919811100041', first_name='Ravi', gender='MALE',
                                             date_of_birth='1985-01-01', is_phone_verified=True)
        self.cfg = ReminderSettings.objects.create(user=self.user)   # breakfast 08:30, dinner 20:30, bed 22:30
        self.today = local_today()

    def med(self, **kw):
        base = dict(user=self.user, name='Dolo 650', dose_morning=Decimal('1'), start_date=self.today - dt.timedelta(days=1))
        return Medication.objects.create(**{**base, **kw})

    def at(self, h, m=0, day=None):
        return dt.datetime.combine(day or self.today, dt.time(h, m), tzinfo=self.tz)

    def sent(self, kind='MEDICINE_REMINDER'):
        return list(self.Notification.objects.filter(user=self.user, notification_type=kind).order_by('id'))

    def test_suggested_times_follow_meals_and_timing(self):
        from . import reminders as r
        cases = {('MORNING', 'BEFORE_FOOD'): '08:00', ('MORNING', 'AFTER_FOOD'): '08:45', ('NIGHT', 'WITH_FOOD'): '20:30',
                 ('MORNING', 'EMPTY_STOMACH'): '07:45', ('NIGHT', 'BEDTIME'): '22:30', ('NIGHT', 'UNKNOWN'): '20:30'}
        for (slot, timing), want in cases.items():
            m = Medication(user=self.user, name='x', timing=timing, start_date=self.today)
            self.assertEqual(r.suggested_time(m, slot, self.cfg)[0].strftime('%H:%M'), want, (slot, timing))

    def test_custom_time_overrides_and_late_bedtime_rolls_over(self):
        from . import reminders as r
        m = self.med(dose_night=Decimal('1'), reminder_times={'NIGHT': '00:30'})
        t, custom = r.reminder_time(m, 'NIGHT', self.cfg)
        self.assertTrue(custom)
        self.assertEqual(r.due_at(self.today, 'NIGHT', t).date(), self.today + dt.timedelta(days=1))

    def test_groups_same_time_sends_once_and_skips_taken(self):
        from . import reminders as r
        a = self.med(timing='AFTER_FOOD')
        self.med(name='Pan 40', timing='AFTER_FOOD')
        taken = self.med(name='Shelcal', timing='AFTER_FOOD')
        MedicationDose.objects.create(medication=taken, date=self.today, slot='MORNING')
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(r.send_due(self.at(8, 50))['reminders'], 1)
            self.assertEqual(r.send_due(self.at(8, 55))['reminders'], 0)        # idempotent
        [n] = self.sent()
        self.assertIn('Dolo 650', n.message)
        self.assertIn('Pan 40', n.message)
        self.assertNotIn('Shelcal', n.message)
        self.assertTrue(r.MedicationReminder.objects.filter(medication=a).exists())

    def test_stale_reminders_are_not_sent_after_an_outage(self):
        from . import reminders as r
        self.med(timing='AFTER_FOOD')   # due 08:45
        self.assertEqual(r.send_due(self.at(9, 30))['reminders'], 0)

    def test_follow_up_once_unless_taken_or_turned_off(self):
        from . import reminders as r
        m = self.med(timing='AFTER_FOOD')
        r.send_due(self.at(8, 46))
        self.assertEqual(r.send_due(self.at(9, 50))['follow_ups'], 1)
        self.assertEqual(r.send_due(self.at(9, 55))['follow_ups'], 0)
        # Ticked in time: no follow-up.
        m2 = self.med(name='Pan 40', dose_morning=None, dose_night=Decimal('1'))   # due 20:30
        r.send_due(self.at(20, 31))
        MedicationDose.objects.create(medication=m2, date=self.today, slot='NIGHT')
        self.assertEqual(r.send_due(self.at(21, 35))['follow_ups'], 0)
        self.assertEqual(len(self.sent()), 3)

    def test_disabled_medicine_and_settings_are_silent(self):
        from . import reminders as r
        self.med(reminders_enabled=False)
        self.assertEqual(r.send_due(self.at(8, 31))['reminders'], 0)
        self.med(name='Pan 40')
        self.cfg.enabled = False
        self.cfg.save()
        self.assertEqual(r.send_due(self.at(8, 31))['reminders'], 0)

    def test_refill_alert_once_and_rearmed_by_new_quantity(self):
        from . import reminders as r
        m = self.med(dose_night=Decimal('1'), quantity=6)   # 2 a day
        MedicationDose.objects.create(medication=m, date=self.today - dt.timedelta(days=1), slot='MORNING')
        self.assertEqual(r.refill_status(m), {'units_left': 5.0, 'days_left': 2})
        self.assertEqual(r.send_refills(), 1)
        self.assertEqual(r.send_refills(), 0)
        self.assertEqual(len(self.sent('MEDICINE_REFILL')), 1)
        client = APIClient()
        client.force_authenticate(self.user)
        client.patch(f'/api/medications/{m.id}/', {'quantity': 30}, format='json')
        m.refresh_from_db()
        self.assertIsNone(m.refill_notified_at)

    def test_no_refill_when_course_ends_first(self):
        from . import reminders as r
        self.med(quantity=2, end_date=self.today)   # 1 a day, 2 left, ends today
        self.assertEqual(r.send_refills(), 0)

    def test_api_settings_and_medicine_overrides(self):
        client = APIClient()
        client.force_authenticate(self.user)
        res = client.patch('/api/medications/reminders/', {'breakfast_time': '07:30', 'follow_up': False}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()['settings']['breakfast_time'], '07:30')
        bad = client.patch('/api/medications/reminders/', {'lunch_time': '06:00'}, format='json')
        self.assertEqual(bad.status_code, 400)
        m = self.med(timing='BEFORE_FOOD')
        body = client.get(f'/api/medications/{m.id}/').json()['medication']['reminders']
        self.assertEqual(body['times'][0]['time'], '07:00')
        body = client.patch(f'/api/medications/{m.id}/', {'reminder_times': {'morning': '06:45'}}, format='json').json()
        self.assertEqual(body['medication']['reminders']['times'][0], {
            'slot': 'MORNING', 'time': '06:45', 'suggested': '07:00', 'reason': '30 min before breakfast', 'custom': True})
        body = client.patch(f'/api/medications/{m.id}/', {'reminder_times': {'MORNING': None}}, format='json').json()
        self.assertFalse(body['medication']['reminders']['times'][0]['custom'])
        self.assertEqual(client.patch(f'/api/medications/{m.id}/', {'reminder_times': {'MORNING': '25:00'}}, format='json').status_code, 400)


class CapturePush:
    sent = []

    def send(self, user, title, body, data=None):
        CapturePush.sent.append((title, body))
        return True


@override_settings(PUSH_NOTIFICATION_BACKEND='medications.tests.CapturePush')
class PrivateReminderTests(ReminderTests):
    """hide_medicine_names: lock-screen text is generic, the in-app notification keeps the names."""

    def setUp(self):
        super().setUp()
        CapturePush.sent = []

    def run_at(self, h, m):
        from . import reminders as r
        with self.captureOnCommitCallbacks(execute=True):
            r.send_due(self.at(h, m))

    def test_names_hidden_on_device_by_default(self):
        self.med(timing='AFTER_FOOD')
        self.med(name='Pan 40', timing='AFTER_FOOD')
        self.run_at(8, 46)
        [(title, body)] = CapturePush.sent
        self.assertEqual(title, 'Time for your morning medicines (2)')
        self.assertNotIn('Dolo', title + body)
        self.assertNotIn('Pan 40', title + body)
        [n] = self.sent()
        self.assertIn('Dolo 650', n.message)          # in-app keeps the details

    def test_names_shown_when_turned_off(self):
        self.cfg.hide_medicine_names = False
        self.cfg.save()
        self.med(timing='AFTER_FOOD')
        self.run_at(8, 46)
        self.assertIn('Dolo 650', CapturePush.sent[0][0])

    def test_refill_push_is_private(self):
        from . import reminders as r
        self.med(dose_night=Decimal('1'), quantity=2)
        with self.captureOnCommitCallbacks(execute=True):
            r.send_refills()
        self.assertEqual(CapturePush.sent[0][0], 'A medicine is running low')
        self.assertIn('Dolo 650', self.sent('MEDICINE_REFILL')[0].title)
