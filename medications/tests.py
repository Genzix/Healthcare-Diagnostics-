import datetime as dt
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Medication, format_dose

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
        self.today = timezone.localdate()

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
